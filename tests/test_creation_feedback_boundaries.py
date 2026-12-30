"""Independent confirmations must never become future training examples."""

from __future__ import annotations

import json

import pytest

from forven import api_core, context, db, policy, quant_skills_extractor
from forven.agents import tools_backtesting
from forven.agents.context import reset_tool_context, set_tool_context
from forven.agents.tools_core import _tool_read_file
from forven.gauntlet import worker
from forven.gauntlet.store import create_or_get_workflow
from forven.strategies import backtest
from tests.test_forven_run_backtest_overrides import CATALOG, _insert_strategy
from tests.test_gauntlet_queue_integrity import _strategy


def _simulate(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    extracted: list[dict] = []
    # Exercise the context-propagating handoff without starting a worker or
    # calling the provider. Count the payloads that actually reach extraction.
    monkeypatch.setattr(quant_skills_extractor, "_extract_and_store", extracted.append)
    monkeypatch.setattr(quant_skills_extractor._executor, "submit", lambda fn, *args: fn(*args))

    def run(**options: object) -> dict:
        return {
            "start_date": options["start_date"], "end_date": options["end_date"], "trades": [],
            "metrics": {"total_trades": 40, "sharpe": 1.9, "total_return_pct": .2,
                        "win_rate": .6, "max_drawdown_pct": .04, "profit_factor": 2.3},
        }

    monkeypatch.setattr(backtest, "backtest_strategy", run)
    monkeypatch.setattr(api_core, "_write_backtest_result_artifacts", lambda *a, **kw: None)
    monkeypatch.setattr(api_core, "_build_backtest_chart_context_payload", lambda **kw: None)
    return extracted


@pytest.mark.parametrize(("step_key", "whole"), [
    ("quick_screen", False), ("confirmation_backtest", True), ("confirmation_backtest", False),
])
def test_confirmation_is_not_a_quant_skill_training_example(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, step_key: str, whole: bool,
) -> None:
    extracted = _simulate(monkeypatch)
    sid = _strategy()
    workflow = create_or_get_workflow(strategy_id=sid, created_by="pytest")
    with db.get_db() as conn:
        params = (workflow["id"], step_key)
        conn.execute("UPDATE gauntlet_workflows SET status='running' WHERE id=?", (workflow["id"],))
        conn.execute(
            "UPDATE gauntlet_steps SET status='running',attempt_count=1,started_at=updated_at "
            "WHERE workflow_id=? AND step_key=?", params,
        )
        step = dict(conn.execute(
            "SELECT * FROM gauntlet_steps WHERE workflow_id=? AND step_key=?", params,
        ).fetchone())
    with worker.validation_attempt(step):
        result = api_core.post_backtest_submit(api_core.BacktestSubmitBody(
            strategy_id=sid, symbol="ETH/USDT", timeframe="1h", whole_window=whole,
            start="2024-01-01", end="2025-01-01",
        ), skip_auto_trash=True)
    with db.get_db() as conn:
        stored = conn.execute("SELECT metrics_json FROM backtest_results WHERE result_id=?",
                              (result["result_id"],)).fetchone()
    assert json.loads(stored["metrics_json"])["sharpe"] == 1.9
    assert len(extracted) == int(step_key == "quick_screen")


def test_saved_generation_preview_cannot_reassign_a_confirmed_strategy(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert_strategy({"rsi_period": 14})
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET stage='paper', status='paper' WHERE id='S20597'")
        conn.execute(
            "INSERT INTO agent_tasks(type,display_id,status,created_at) "
            "VALUES ('generate_strategies','T750','running','2026-09-01')"
        )
    _simulate(monkeypatch)
    monkeypatch.setattr("forven.api_domains.data.get_datasets_stub", lambda: CATALOG)
    monkeypatch.setattr("forven.data.coverage_entry", lambda path: {"from": "2018-01-01"})
    response = api_core.post_backtesting_run({
        "strategy_id": "S20597", "dataset_id": CATALOG[0]["id"], "timeframe": "1h",
        "request_source": "agent_tool", "origin_task_id": "T750",
    })
    assert response.get("result_id"), response
    with db.get_db() as conn:
        strategy = conn.execute("SELECT symbol,timeframe FROM strategies WHERE id='S20597'").fetchone()
        result = conn.execute("SELECT config_json FROM backtest_results WHERE result_id=?",
                              (response["result_id"],)).fetchone()
    assert tuple(strategy) == ("NEAR/USDT", "4h")
    assert json.loads(result["config_json"])["what_if"] is True
    assert policy.resolve_best_symbol_timeframe("S20597")[:2] == (None, None)


def test_local_development_preview_does_not_publish_a_new_baseline(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert_strategy({"rsi_period": 14})
    _simulate(monkeypatch)
    monkeypatch.setattr("forven.data.coverage_entry", lambda path: {"from": "2018-01-01"})
    tokens = set_tool_context("strategy-developer", "T750", strategy_id="S20597", tools_context="develop")
    try:
        output = json.loads(tools_backtesting._tool_run_backtest({
            "asset": "NEAR", "timeframe": "1h", "strategy_type": "rsi_momentum", "params": {"rsi_period": 14},
        }))
    finally:
        reset_tool_context(tokens)
    assert output["persisted"] and output["result_id"]
    assert policy.resolve_best_symbol_timeframe("S20597")[:2] == (None, None)


def test_creator_prompt_retains_forward_outcomes_without_unverified_scores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(context, "read_workspace", lambda path, **kw: (
        "Earlier idea" if path.endswith("MEMORY.md") else "Daily report" if "/memory/" in path else None
    ))
    monkeypatch.setattr(context, "render_strategy_diversity_guard", lambda **kw: "Matched paper closes")
    monkeypatch.setattr(context, "_get_recent_task_context", lambda _: "Post-mortem Sharpe +3.7")
    monkeypatch.setattr(context, "get_learned_skills_context", lambda: "Generated observation +88%")
    monkeypatch.setattr(context, "render_failure_taxonomy", lambda: "wfa_degradation")
    tokens = set_tool_context("strategy-developer", "T750", tools_context="develop")
    try:
        creator = context.build_agent_context("strategy-developer", "Write one strategy", include_daily_memory=True)
    finally:
        reset_tool_context(tokens)
    diagnostic = context.build_agent_context("strategy-developer", "Review an experiment", include_daily_memory=True)
    assert "Matched paper closes" in creator and "Write one strategy" in creator and "Earlier idea" in creator
    for protected in ("Sharpe +3.7", "+88%", "wfa_degradation", "Daily report"):
        assert protected not in creator
        assert protected in diagnostic


def test_creator_cannot_read_automatic_post_mortems_as_training_notes(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("forven.agents.tools_core.read_workspace", lambda *a, **kw: "sample content")
    paths = ("post_mortems/candidate.md", "memory/2026-09-01.md", "agents/brain/memory/2026-09-01.md")
    tokens = set_tool_context("strategy-developer", "T750", tools_context="develop")
    try:
        for path in paths:
            assert "independent results" in _tool_read_file(path)
        for path in ("LESSONS.md", "DATA_SCHEMA.md", "agents/strategy-developer/memory/MEMORY.md"):
            assert _tool_read_file(path) == "sample content"
    finally:
        reset_tool_context(tokens)
    assert all(_tool_read_file(path) == "sample content" for path in paths)
