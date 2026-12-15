"""Shipped guidance follows the live work queue and real operator controls."""

import json
import re
from pathlib import Path

import pytest

from forven.assistant_guide import CONCEPTS, HOWTOS, PAGES, is_valid_app_route, lookup_guide

ROOT = Path(__file__).resolve().parents[1]


def test_navigation_covers_the_shipped_routes_and_declines_malformed_ids() -> None:
    from forven.agents.tools_assistant import _tool_open_app_page

    routes = ROOT / "frontend" / "src" / "routes"
    actual = {
        "/" + page.parent.relative_to(routes).as_posix().replace("[", "{").replace("]", "}")
        for page in routes.glob("**/+page.svelte") if page.parent != routes
    } | {"/"}
    known = {page["route"] for page in PAGES}
    assert known <= actual
    assert actual - known == {"/propr", "/approval", "/trading", "/settings/profile"}
    for route in actual - {"/propr"}:
        path = re.sub(r"{\w+}", "test", route) if route != "/brain/{kind}/{id}" else "/brain/decisions/125"
        assert is_valid_app_route(path), path
    for route in (
        "/brain/decisions/125", "/brain/tasks/1", "/brain/tasks/9007199254740991",
        "/settings#lab", "/settings#automation", "/agents?tab=tasks", "/approval?approval_id=7",
        "/data/series/BTC-USDT/1h?stream=oi", "/backtest/new?example=1",
        "/lab/strategy/S1?resultId=BT1&returnTo=%2Flab%2Fbacktests",
    ):
        assert json.loads(_tool_open_app_page(route))["route"] == route
    for route in (
        "/brain/other/1", "/brain/tasks/0", "/brain/tasks/01", "/brain/decisions/9007199254740992",
        "/brain/tasks/..%2Fsettings", "/brain/decisions/1/extra", "/brain/tasks/1a",
        "/propr", "/lab/strategy/.", "/lab/strategy/%2e%2e", "/lab/strategy/..%2Fsettings",
        "/lab/strategy/{id}", "/bot-factory/%5C", "/tasks/a%0Ab", "//other.invalid", "/bogus",
    ):
        assert not is_valid_app_route(route), route


def test_guidance_explains_current_presets_and_separate_live_controls() -> None:
    text = json.dumps([CONCEPTS, HOWTOS, PAGES], ensure_ascii=False)
    for stale in ("10% drawdown kill", "5% daily loss limit", "2% max risk per trade",
                  "BOTH the in-sample", "use the relaxed preset", "Settings › Lab", "every threshold editable"):
        assert stale not in text
    assert "PROBATION" in lookup_guide("go-live") and "GO LIVE" in lookup_guide("go-live")
    assert "Custom" in lookup_guide("gates") and "held-back" in lookup_guide("why-blocked")
    assert "offline example" in lookup_guide("run-backtest")
    assert "queue depth" in lookup_guide("/pipeline")
    assert "/brain/tasks/" in lookup_guide("/brain/{kind}/{id}")
    assert lookup_guide("/brain/decisions/12") == lookup_guide("brain_recall")


def test_read_only_and_action_enabled_assistant_instructions(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import context
    from forven.assistant_context import build_assistant_context

    monkeypatch.setattr(context, "_render_operator_profile", lambda: None)
    monkeypatch.setattr(context, "_format_portfolio_status", lambda: None)
    page = {"route": "/pipeline", "page_kind": "pipeline"}
    readonly = build_assistant_context(page, allow_actions=False)
    enabled = build_assistant_context(page, allow_actions=True)
    for text in (readonly, enabled):
        assert "get_gate_report" in text and "get_pipeline_status" in text
        assert "both windows pass" not in text
    assert "Actions are currently disabled" in readonly
    assert "assistant_enqueue_candidate" not in readonly
    assert "assistant_enqueue_candidate" in enabled and "never start competing" in enabled.lower()


@pytest.mark.parametrize("surface", ["worker", "research", "brain_cycle", "direct_chat"])
def test_shipped_pipeline_guidance_reaches_each_context(
    surface: str, forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import context, research_context
    from forven.agents.manager import _render_agents_md

    folder = ROOT / "templates" / "workspace"
    docs = {name: (folder / name).read_text(encoding="utf-8") for name in ("IDENTITY.md", "AGENTS.md")}
    docs["agents/quant-researcher/AGENTS.md"] = _render_agents_md("Researcher", "Review evidence")

    def read(path: str, **kwargs: object) -> str | None:
        return docs.get(path)

    for module in (context, research_context):
        monkeypatch.setattr(module, "read_workspace", read)
        monkeypatch.setattr(module, "render_strategy_diversity_guard", lambda **kwargs: "")
        monkeypatch.setattr(module, "render_failure_taxonomy", lambda: "")
    for key in ("_format_recent_trades", "_format_portfolio_status", "_format_market_regime",
                "_render_operator_profile", "_get_recent_task_context", "get_learned_skills_context"):
        monkeypatch.setattr(context, key, lambda *args, **kwargs: "")
    if surface == "worker":
        text = context.build_agent_context("quant-researcher", "Test role", "Review evidence")
    elif surface == "research":
        text = research_context.build_research_context(
            agent_id="quant-researcher", role_md="Test role", task_description="Review evidence",
            contract=research_context.coerce_research_contract({"memory_mode": {"inspiration_memory": "off"}}),
        )
    elif surface == "brain_cycle":
        text = context.build_brain_context()
    else:
        text = context.build_chat_context()
    assert "paper -> probation -> live_graduated" in text
    assert "untestable:<code>" in text and "queued or running workflow" in text
    assert "paper -> live_graduated" not in text
