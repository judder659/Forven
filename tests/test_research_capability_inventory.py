"""Source coverage and parity checks. No backend startup, tools, providers or MCP transport."""

from __future__ import annotations

import ast
import asyncio
from importlib import import_module
import json
from pathlib import Path

from fastapi import APIRouter
import pytest

from scripts import research_capabilities as catalog


def test_all_workflows_reconciled() -> None:
    manifest = json.loads(catalog.MAP.read_text(encoding="utf-8"))
    signatures, _, errors = catalog.inventory(catalog.ROOT, manifest["workflows"])
    errors.extend(catalog.check(manifest["reviewed"], signatures))
    assert not errors, "\n".join(errors)
    guide = catalog.MAP.with_suffix(".md").read_text(encoding="utf-8")
    for name in manifest["workflows"]:
        assert f"| `{name}` |" in guide, f"Explain {name} in the operator inventory"


def test_router_declarations_match_loaded_endpoints(forven_db: Path) -> None:
    # Read the unmounted router objects. This covers optional and internal routes
    # regardless of this test process's build flags, without starting a lifespan.
    for name, records in catalog.endpoints(catalog.ROOT).items():
        if name == "api":
            assert records == ["POST /api/shutdown app.shutdown [see-handler]"]
            continue
        module = import_module(f"forven.routers.{name}")
        observed = sorted(
            f"{method} {route.path} {key}.{route.endpoint.__name__}"
            for key, router in vars(module).items() if isinstance(router, APIRouter)
            for route in router.routes for method in getattr(route, "methods", {"WEBSOCKET"})
        )
        assert observed == sorted(record.split(" [", 1)[0] for record in records), name


def test_grants_and_stdio_tools_match_loaded_registries(forven_db: Path) -> None:
    from forven import roster
    from forven.agents import tool_definitions, tool_registry
    from forven.mcp_server.server import build_server

    tool_definitions._ensure_tools_imported()
    static, _ = catalog.tools(catalog.ROOT)
    loaded = {name: tool for name, tool in tool_registry._REGISTRY.items() if not name.startswith("mcp_")}
    assert set(static) == set(loaded)
    for name, tool in loaded.items():
        grants = ",".join(sorted(map(str, tool.permissions)))
        assert static[name].endswith(f" {tool.category} [{grants}]"), name
    assert tool_registry.get_tools_for_agent(roster.SKEPTIC_ID, context=roster.REVIEW_TASK_TYPE) == []
    assert tool_registry.get_tools_for_agent("brain", context=roster.REVIEW_TASK_TYPE) == []
    # A sentinel with no transport methods fails if listing ever attempts a request.
    server = build_server(client=object())
    assert catalog.stdio_tools(catalog.ROOT) == {t.name for t in asyncio.run(server.list_tools())}


def test_new_actions_missing_screens_and_permission_changes_require_review(monkeypatch: pytest.MonkeyPatch) -> None:
    parse = catalog._tree

    def changed(path: Path) -> ast.Module:
        tree = parse(path)
        if path.name == "research_missions.py":
            tree.body.extend(ast.parse('@router.post("/new-action")\ndef added(): pass').body)
        elif path.name == "tools_assistant.py":
            for node in ast.walk(tree):
                if isinstance(node, ast.keyword) and node.arg == "permissions":
                    node.value = ast.Set(elts=[ast.Constant("changed")])
        return tree

    monkeypatch.setattr(catalog, "_tree", changed)
    manifest = json.loads(catalog.MAP.read_text(encoding="utf-8"))
    del manifest["workflows"]["propr"]
    manifest["workflows"]["reviews"]["clients"].append("researchReviews.unknown")
    current, _, errors = catalog.inventory(catalog.ROOT, manifest["workflows"])
    assert "Unmapped screens entry /propr" in errors
    assert "Missing API client researchReviews.unknown for reviews" in errors
    changes = catalog.check(manifest["reviewed"], current)
    assert any("api/research_missions" in line for line in changes)
    assert any("tools/settings" in line for line in changes)
