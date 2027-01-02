"""Operator projection for external MCP servers and lossless edits of private fields."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException

from forven.db import get_db
from forven.redact import redact


def _origin(value: str | None) -> str | None:
    """Only the scheme and host are suitable for display. Paths can carry tokens."""
    if value:
        try:
            parts = urlsplit(value)
            if parts.scheme in {"http", "https"} and parts.hostname:
                host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
                return f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port else "")
        except ValueError:
            pass
    return None


def connection_hint(transport: str) -> str:
    if transport == "stdio":
        return "Could not reach the local server. Check its command, arguments and environment, then test again."
    return "Could not reach the remote server. Check its address, authentication headers and connection, then test again."


def safe_last_error(row: sqlite3.Row) -> str | None:
    if not row["last_error"]:
        return None
    # Historic subprocess errors can include their entire command line. Even
    # their first characters are unsafe to show in a diagnostic excerpt.
    if row["url"] or any(row[key] not in (None, "", "[]", "{}") for key in ("env_json", "headers_json", "args_json")):
        return connection_hint(row["transport"])
    return redact(row["last_error"])[0]


def public_server(row: sqlite3.Row) -> dict[str, Any]:
    """Private values are write-only. Null fields mean keep the stored value on PUT."""
    return {
        "name": row["name"],
        "transport": row["transport"],
        "command": row["command"],
        "args": [None for _ in json.loads(row["args_json"] or "[]")],
        "env": dict.fromkeys(json.loads(row["env_json"] or "{}")),
        "url": None,
        "url_origin": _origin(row["url"]),
        "url_configured": bool(row["url"]),
        "headers": dict.fromkeys(json.loads(row["headers_json"] or "{}")),
        "enabled": bool(row["enabled"]),
        "tools_include": json.loads(row["tools_include_json"]) if row["tools_include_json"] else None,
        "tools_exclude": json.loads(row["tools_exclude_json"] or "[]"),
        "last_status": row["last_status"],
        "last_status_at": row["last_status_at"],
        "last_error": safe_last_error(row),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def validate_destination(transport: str, command: str | None, url: str | None) -> None:
    if transport not in {"stdio", "http"}:
        raise HTTPException(400, "Choose the stdio or http transport.")
    if transport == "stdio" and not (command or "").strip():
        raise HTTPException(400, "The stdio transport requires a command.")
    if transport == "http":
        if not _origin(url):
            raise HTTPException(400, "The http transport requires a valid HTTP or HTTPS URL.")
        parsed = urlsplit(url or "")
        if parsed.username is not None or parsed.password is not None:
            raise HTTPException(400, "Put credentials in authentication headers instead of the server URL.")


def _claim(conn: sqlite3.Connection, name: str, expected: str | None) -> sqlite3.Row:
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute("SELECT * FROM mcp_servers WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise HTTPException(404, "Server not found. Refresh the server list.")
    if expected is not None and expected != row["updated_at"]:
        raise HTTPException(409, "Server settings changed. Reload the configuration before retrying.")
    return row


def delete_server_row(name: str, expected: str | None) -> None:
    with get_db() as conn:
        _claim(conn, name, expected)
        conn.execute("DELETE FROM mcp_servers WHERE name = ?", (name,))


def _resolve_private(name: str, supplied: Any, stored_json: str) -> str:
    original = json.loads(stored_json)
    try:
        if name == "args":
            resolved = [original[i] if value is None else value for i, value in enumerate(supplied)]
        else:
            resolved = {key: original[key] if value is None else value for key, value in supplied.items()}
    except (IndexError, KeyError, TypeError):
        raise HTTPException(409, "A saved field is unavailable. Reload settings and enter a replacement.") from None
    return json.dumps(resolved)


def update_server_row(name: str, changes: dict[str, Any]) -> tuple[sqlite3.Row, bool, bool]:
    """Check the revision and resolve masked values under the same writer lock."""
    with get_db() as conn:
        row = _claim(conn, name, changes.get("expected_updated_at"))
        values: dict[str, Any] = {}
        for field in ("transport", "command", "url", "enabled"):
            if changes.get(field) is not None:
                values[field] = changes[field]
        if any(key in values for key in ("transport", "command", "url")):
            validate_destination(
                values.get("transport", row["transport"]), values.get("command", row["command"]),
                values.get("url", row["url"]),
            )
        for field in ("args", "env", "headers"):
            if changes.get(field) is not None:
                column = f"{field}_json"
                values[column] = _resolve_private(field, changes[field], row[column])
        if "tools_include" in changes:
            values["tools_include_json"] = json.dumps(changes["tools_include"]) if changes["tools_include"] else None
        if changes.get("tools_exclude") is not None:
            values["tools_exclude_json"] = json.dumps(changes["tools_exclude"])
        if values:
            values["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            values.update(last_status=None, last_status_at=None, last_error=None)
            assignments = ", ".join(f"{key} = ?" for key in values)
            conn.execute(f"UPDATE mcp_servers SET {assignments} WHERE name = ?", (*values.values(), name))
        updated = conn.execute("SELECT * FROM mcp_servers WHERE name = ?", (name,)).fetchone()
        return updated, bool(row["enabled"]), bool(updated["enabled"])
