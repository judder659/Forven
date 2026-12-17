"""A resumed selection must never turn old training data into a fresh confirmation."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from forven import paper_replay
from forven.api_core import BacktestSubmitBody
from forven.db import get_db
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.gauntlet import tasks
from forven.gauntlet.preview import generation_calendar, unsupported_quote_reason
from forven.gauntlet.store import create_or_get_workflow, get_workflow_detail, update_step_status
from forven.strategies import registry
from tests.test_gauntlet_research_calendar import CREATED, SEAL, SETTINGS, _optimizer_config, _plan
from tests.test_promotion_execution_contract import _contract


def _seed(config: dict, *, timeframe: str = "4h", symbol: str = "ETH") -> dict:
    with get_db() as conn:
        conn.execute(
            """INSERT INTO strategies(id,name,type,runtime_type,symbol,timeframe,params,metrics,stage,status)
               VALUES ('sid','probe','rsi_momentum','rsi_momentum','ETH/USDT','4h','{}',
                       '{"total_trades":35}','gauntlet','gauntlet')"""
        )
        conn.execute(
            """INSERT INTO backtest_results
               (result_id,strategy_id,result_type,symbol,timeframe,metrics_json,config_json,created_at)
               VALUES ('opt','sid','optimization',?,?,'{"status":"succeeded"}',?,?)""",
            (symbol, timeframe, json.dumps({"symbol": symbol, "timeframe": timeframe, **config}), CREATED),
        )
        return dict(conn.execute("SELECT * FROM strategies WHERE id='sid'").fetchone())


@pytest.mark.parametrize("symbol", [
    "BTC", "btc-usdt", "BTCUSDT", "BTC/USDT", "BTC/USDT:USDT", "BTC-PERP",
    "AAPL", "BRK.B", "I:SPX", "SPY", "EURUSD", "EUR/USD", "GBP/JPY", "C:EURUSD",
])
def test_market_guard_preserves_aliases_and_non_crypto(symbol: str) -> None:
    assert unsupported_quote_reason(symbol) is None


@pytest.mark.parametrize("symbol", [
    "BTC/USDC", "BTC-USDC", "BTCUSDC", "BTC/USDC:USDC", "BTC/USD", "BTC/BUSD", "ETH/BTC",
])
def test_explicit_crypto_quote_cannot_silently_score_another_market(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, symbol: str,
) -> None:
    _seed(_optimizer_config(_plan()))
    with get_db() as conn:
        conn.execute("UPDATE strategies SET symbol=? WHERE id='sid'", (symbol,))
    workflow = create_or_get_workflow(strategy_id="sid", settings_snapshot=SETTINGS, created_by="pytest")
    monkeypatch.setattr("forven.dataeng.coverage.ensure_coverage", lambda *a, **k: pytest.fail("touched data"))
    monkeypatch.setattr(tasks, "_submit_backtest", lambda *a, **k: pytest.fail("scored the wrong market"))
    monkeypatch.setattr(tasks, "_submit_optimization", lambda *a, **k: pytest.fail("optimized the wrong market"))
    with pytest.raises(ValueError, match="quote currency"):
        generation_calendar(symbol, "4h")
    for step in get_workflow_detail(workflow["id"])["steps"]:
        result = tasks._run_step_inline(workflow, step)
        assert result["status"] == "blocked_operator", (step["step_key"], result)
        assert result["reason_code"] == "unsupported_market", (step["step_key"], result)
        assert result["merit"] is False and result["retryable"] is False


@pytest.mark.parametrize("defect", [
    "legacy", "legacy_without_optimizer", "actor_label", "changed_market", "two_bars",
    "deleted_after_confirmation", "none",
])
def test_resumed_selection_preserves_original_dates(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, defect: str,
) -> None:
    calendar = _plan()
    config = _optimizer_config(calendar)
    screen = {"research_calendar": calendar.as_dict()}
    if defect in {"legacy", "legacy_without_optimizer", "actor_label"}:
        # Legacy screen crossed the optimizer's validation start on 2023-12-31.
        screen = {"metrics": {"start_date": "2023-10-01", "end_date": "2024-10-01"}}
        for key in ("validation_not_before", "grid_window", "optimizer_validation_window"):
            config.pop(key)
    if defect == "two_bars":
        # A 2,000-bar label cannot turn eight hours of history into 2,000 bars.
        config["validation_window"]["end"] = (calendar.validation_not_before + timedelta(hours=4)).isoformat()
    _seed(config, symbol="BTC" if defect == "changed_market" else "ETH")
    workflow = create_or_get_workflow(
        strategy_id="sid", settings_snapshot=SETTINGS,
        created_by="paper_engine_revalidation" if defect == "actor_label" else "pytest",
    )
    steps = {s["step_key"]: s for s in get_workflow_detail(workflow["id"])["steps"]}
    update_step_status(steps["quick_screen"]["id"], "passed", output=screen)
    for key in ("validation_optimization", "apply_optimized_defaults"):
        update_step_status(steps[key]["id"], "passed", result_id="opt", output={"result_id": "opt"})
    monkeypatch.setattr("forven.research_contract.research_read_cutoff", lambda: SEAL)
    calls = []
    monkeypatch.setattr(tasks, "_select_and_persist_execution_profile", lambda *a: calls.append("select") or {})
    monkeypatch.setattr(tasks, "_run_walk_forward", lambda body: calls.append("walk_forward") or {})

    def confirm(body: BacktestSubmitBody, **kwargs: object) -> dict:
        calls.append(("confirm", body.start, body.end, body.whole_window))
        return {"result_id": "check", "metrics": {
            "total_trades": 35, "scored_window": "whole", "start_date": body.start, "end_date": body.end,
        }}

    monkeypatch.setattr(tasks, "_submit_backtest", confirm)
    if defect in {"deleted_after_confirmation", "none"}:
        result = tasks.run_confirmation_backtest(workflow, steps["confirmation_backtest"])
        assert result["status"] == "passed", result
        window = config["validation_window"]
        assert calls == ["select", ("confirm", window["start"], window["end"], True)]
        if defect == "none":
            return
        update_step_status(steps["confirmation_backtest"]["id"], "passed", result_id="check", output=result)
        calls.clear()
    if defect in {"legacy_without_optimizer", "deleted_after_confirmation"}:
        with get_db() as conn:
            conn.execute("UPDATE backtest_results SET deleted_at=? WHERE result_id='opt'", (CREATED,))
    key = "walk_forward" if defect == "deleted_after_confirmation" else "confirmation_backtest"
    outcome = getattr(tasks, f"run_{key}")(workflow, steps[key])
    assert not calls
    assert outcome["status"] == "blocked_operator" and outcome["reason_code"] == "missing_evidence"
    assert outcome["merit"] is False


def test_private_replay_can_only_repeat_the_pinned_window(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pre-verified scratch replay may have a finer legacy optimizer and no screen."""
    registry.discover(include_custom=False)
    selection = {"start": "2024-06-01T00", "end": "2025-11-21T08"}
    validation = {"start": "2025-11-21T09", "end": "2026-06-30T23"}
    row = _seed({"selection_window": selection, "validation_window": validation}, timeframe="1h")
    start, end = "2025-11-21T12", "2026-06-30T20"
    contract = _contract(timeframe="4h")
    inputs = dict(contract=contract, start=start, end=end, whole_window=True, as_of=CREATED,
                  is_start=None, is_end=None, oos_start=start, oos_end=end)
    paper_replay._scored_window(inputs, validation)
    monkeypatch.setattr(tasks, "_workflow_as_of", lambda _: CREATED)
    monkeypatch.setattr(tasks, "_data_quality_block", lambda *a, **kw: None)
    coverage = []
    monkeypatch.setattr("forven.policy._load_pipeline_settings", lambda: {
        "gate_sweep_timeframes": ["1h", "4h"], "gate_multi_tf_min_timeframes": 2,
    })
    monkeypatch.setattr("forven.policy._check_multi_tf_backtests",
                        lambda *a: (bool(coverage), "", ["4h", *[b.timeframe for b in coverage]]))
    monkeypatch.setattr("forven.api_core.post_backtest_submit", lambda body, **kw: coverage.append(body))
    monkeypatch.setattr(tasks, "_select_and_persist_execution_profile", lambda *a: pytest.fail("reselected"))
    monkeypatch.setattr("forven.research_contract.research_read_cutoff", lambda: SEAL)

    def confirm(body: BacktestSubmitBody, **kwargs: object) -> dict:
        assert body.whole_window and body.as_of == CREATED
        assert (body.start, body.end) == (validation["start"], validation["end"])
        metrics = {"total_trades": 50, "scored_window": "whole", "start_date": start, "end_date": end}
        cfg = dict(whole_window=True, as_of=CREATED, execution_contract=contract, engine_version=BACKTEST_ENGINE_VERSION)
        with get_db() as conn:
            conn.execute(
                """INSERT INTO backtest_results
                   (result_id,strategy_id,result_type,symbol,timeframe,start_date,end_date,metrics_json,config_json)
                   VALUES ('check','sid','backtest','ETH/USDT','4h',?,?,?,?)""",
                (start, end, json.dumps(metrics), json.dumps(cfg)),
            )
        return {"result_id": "check", "metrics": metrics}

    monkeypatch.setattr(tasks, "_submit_backtest", confirm)
    from forven.gauntlet.deflated_sharpe import execution_profile_trials

    workflow, rid, confirmed_contract, metrics = paper_replay._confirmation(inputs, row, "opt", profile_trials=16)
    assert rid == "check"
    assert confirmed_contract == contract
    assert metrics == {"total_trades": 50, "scored_window": "whole", "start_date": start, "end_date": end}
    with get_db() as conn:
        assert execution_profile_trials(conn, "sid", rid) == 16
        assert execution_profile_trials(conn, "sid", "unrelated") == 0
    # Start only at the strategy's first scored open. Treating the optimizer's
    # final 23:00 open as a 4h bar would score three hours beyond the seal.
    assert [(b.timeframe, b.start, b.end) for b in coverage] == [("1h", start, "2026-06-30T23:00:00+00:00")]
    calls = []
    monkeypatch.setattr(tasks, "_run_walk_forward", lambda body: calls.append(body) or {})
    tasks.run_walk_forward(workflow, {})
    assert len(calls) == 1
    assert (calls[0].start_date, calls[0].oos_start, calls[0].end_date) == (
        selection["start"], validation["start"], validation["end"],
    )
