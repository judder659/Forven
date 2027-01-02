"""Phase 4 / P4-T07 — MCP servers + grants HTTP API.

Endpoints:
    GET    /api/mcp/servers              — list all + status
    POST   /api/mcp/servers              — create (re-registers tools if enabled)
    GET    /api/mcp/servers/{name}       — detail + tool count
    PUT    /api/mcp/servers/{name}       — update (re-registers on enable change)
    DELETE /api/mcp/servers/{name}       — unregister + cascade grants
    POST   /api/mcp/servers/{name}/test  — handshake probe
    GET    /api/mcp/servers/{name}/tools — live discovered list (no register)

    GET    /api/mcp/agents/{agent_id}/grants
    POST   /api/mcp/agents/{agent_id}/grants
    DELETE /api/mcp/agents/{agent_id}/grants/{server_name}

All endpoints require operator auth (same dependency the agents router
uses). Per-route try/except wraps DB and MCP calls so a malformed
request becomes 4xx rather than a 500 stack trace through to the
operator UI.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from forven.agents import mcp_client
from forven.agents.mcp_client import (
    close as mcp_close,
    connect as mcp_connect,
    list_tools as mcp_list_tools,
    register_server_tools,
    unregister_server_tools,
)
from forven.agents.tool_registry import _REGISTRY
from forven.api_domains.mcp_servers import (
    connection_hint,
    delete_server_row,
    public_server,
    update_server_row,
    validate_destination,
)
from forven.api_security import require_operator_access
from forven.db import get_db
from forven.roster import is_experiment_review

log = logging.getLogger("forven.routers.mcp")

router = APIRouter(tags=["mcp"], dependencies=[Depends(require_operator_access)])


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class MCPServerCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    transport: str  # 'stdio' | 'http'
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    tools_include: list[str] | None = None
    tools_exclude: list[str] = Field(default_factory=list)


class MCPServerUpdate(BaseModel):
    expected_updated_at: str | None = None
    transport: str | None = None
    command: str | None = None
    args: list[str | None] | None = None
    env: dict[str, str | None] | None = None
    url: str | None = None
    headers: dict[str, str | None] | None = None
    enabled: bool | None = None
    tools_include: list[str] | None = None
    tools_exclude: list[str] | None = None


class GrantBody(BaseModel):
    server_name: str = Field(..., min_length=1, max_length=64)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _registered_tool_count(server: str) -> int:
    prefix = f"mcp_{server}_"
    return sum(1 for k in _REGISTRY.keys() if k.startswith(prefix))


def _validate_create(body: MCPServerCreate) -> None:
    if not body.name.strip() or body.name in {".", ".."} or any(c in body.name for c in "/\\?#"):
        raise HTTPException(400, "Choose a name without path separators, query or fragment characters.")
    validate_destination(body.transport, body.command, body.url)


# ---------------------------------------------------------------------------
# Server CRUD
# ---------------------------------------------------------------------------

@router.get("/api/mcp/servers")
def list_servers() -> dict:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM mcp_servers ORDER BY name"
        ).fetchall()
    out = []
    for row in rows:
        d = public_server(row)
        d["registered_tool_count"] = _registered_tool_count(d["name"])
        out.append(d)
    return {"servers": out}


@router.post("/api/mcp/servers", status_code=201)
async def create_server(body: MCPServerCreate) -> dict:
    _validate_create(body)

    def _insert_sync() -> Any:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT name FROM mcp_servers WHERE name = ?", (body.name,)
            ).fetchone()
            if existing:
                raise HTTPException(409, f"server {body.name!r} already exists")
            conn.execute(
                "INSERT INTO mcp_servers (name, transport, command, args_json, "
                "env_json, url, headers_json, enabled, tools_include_json, "
                "tools_exclude_json, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    body.name,
                    body.transport,
                    body.command,
                    json.dumps(body.args),
                    json.dumps(body.env),
                    body.url,
                    json.dumps(body.headers),
                    1 if body.enabled else 0,
                    json.dumps(body.tools_include) if body.tools_include is not None else None,
                    json.dumps(body.tools_exclude),
                    datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                ),
            )
            conn.commit()
            return conn.execute(
                "SELECT * FROM mcp_servers WHERE name = ?", (body.name,)
            ).fetchone()

    # Off-loop: a SQLite write can wait up to the 60s busy timeout under
    # contention — that must never stall the request loop (drops the live WS).
    row = await asyncio.to_thread(_insert_sync)

    if body.enabled:
        try:
            await register_server_tools(body.name)
        except Exception as exc:
            log.warning("create_server: tool registration for %r failed (%s)", body.name, type(exc).__name__)

    return public_server(row)


@router.get("/api/mcp/servers/{name}")
def get_server(name: str) -> dict:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM mcp_servers WHERE name = ?", (name,)
        ).fetchone()
    if row is None:
        raise HTTPException(404, f"server {name!r} not found")
    d = public_server(row)
    d["registered_tool_count"] = _registered_tool_count(name)
    return d


@router.put("/api/mcp/servers/{name}")
async def update_server(name: str, body: MCPServerUpdate) -> dict:
    row, was_enabled, is_enabled = await asyncio.to_thread(
        update_server_row, name, body.model_dump(exclude_unset=True)
    )

    # Re-register on enable transitions or whenever an enabled server's
    # config changed (cheap to do — closes and re-lists).
    try:
        if was_enabled or is_enabled:
            unregister_server_tools(name)
        if is_enabled:
            await register_server_tools(name)
    except Exception as exc:
        log.warning("update_server: re-registration for %r failed (%s)", name, type(exc).__name__)

    return public_server(row)


@router.delete("/api/mcp/servers/{name}", status_code=204)
def delete_server(name: str, expected_updated_at: str | None = None) -> None:
    delete_server_row(name, expected_updated_at)
    unregister_server_tools(name)


# ---------------------------------------------------------------------------
# Server probes
# ---------------------------------------------------------------------------

def _probe_config(name: str, expected_updated_at: str | None) -> mcp_client.MCPServerConfig:
    config = mcp_client.load_server_config(name)
    if config is None:
        raise HTTPException(404, f"server {name!r} not found")
    if expected_updated_at is not None and expected_updated_at != (config.updated_at or ""):
        raise HTTPException(409, "This server changed. Review its current settings before connecting.")
    return config


@router.post("/api/mcp/servers/{name}/test")
async def test_server(name: str, expected_updated_at: str | None = None) -> dict:
    config = await asyncio.to_thread(_probe_config, name, expected_updated_at)
    try:
        session = await mcp_connect(config)
    except Exception:
        return {"ok": False, "error": connection_hint(config.transport)}
    try:
        return {
            "ok": True,
            "protocol_version": session.server_protocol_version,
            "server_info": session.server_info,
        }
    finally:
        await mcp_close(session)


@router.get("/api/mcp/servers/{name}/tools")
async def list_server_tools(name: str, expected_updated_at: str | None = None) -> dict:
    config = await asyncio.to_thread(_probe_config, name, expected_updated_at)
    try:
        session = await mcp_connect(config)
    except Exception as exc:
        raise HTTPException(502, connection_hint(config.transport)) from exc
    try:
        tools = await mcp_list_tools(session)
        return {"tools": tools}
    except Exception as exc:
        raise HTTPException(502, "Server did not return a tool list. Test the connection and retry.") from exc
    finally:
        await mcp_close(session)


# ---------------------------------------------------------------------------
# Agent grants
# ---------------------------------------------------------------------------

@router.get("/api/mcp/agents/{agent_id}/grants")
def list_agent_grants(agent_id: str) -> dict:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT server_name, granted_at, granted_by FROM agent_mcp_grants "
            "WHERE agent_id = ? ORDER BY server_name",
            (agent_id,),
        ).fetchall()
    return {
        "agent_id": agent_id,
        "grants": [
            {
                "server_name": row["server_name"],
                "granted_at": row["granted_at"],
                "granted_by": row["granted_by"],
            }
            for row in rows
        ],
    }


@router.post("/api/mcp/agents/{agent_id}/grants", status_code=201)
def create_grant(agent_id: str, body: GrantBody) -> dict:
    if is_experiment_review(agent_id):
        raise HTTPException(403, "The Skeptic cannot receive MCP grants.")
    with get_db() as conn:
        server_row = conn.execute(
            "SELECT name FROM mcp_servers WHERE name = ?", (body.server_name,)
        ).fetchone()
        if server_row is None:
            raise HTTPException(404, f"server {body.server_name!r} not found")
        agent_row = conn.execute(
            "SELECT id FROM agents WHERE id = ?", (agent_id,)
        ).fetchone()
        if agent_row is None:
            raise HTTPException(404, f"agent {agent_id!r} not found")
        conn.execute(
            "INSERT OR IGNORE INTO agent_mcp_grants (agent_id, server_name) "
            "VALUES (?, ?)",
            (agent_id, body.server_name),
        )
        conn.commit()
    return {"agent_id": agent_id, "server_name": body.server_name, "ok": True}


@router.delete("/api/mcp/agents/{agent_id}/grants/{server_name}", status_code=204)
def delete_grant(agent_id: str, server_name: str) -> None:
    with get_db() as conn:
        cur = conn.execute(
            "DELETE FROM agent_mcp_grants WHERE agent_id = ? AND server_name = ?",
            (agent_id, server_name),
        )
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "grant not found")
