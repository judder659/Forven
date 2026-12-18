"""Prove the first look at confirmation data happens after every selection decision."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from forven import api_core
from forven.db import get_db
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.gauntlet import tasks
from forven.gauntlet.history import ResearchCalendar, optimization_history_requirements, plan_research_calendar
from forven.gauntlet.store import get_workflow_detail, update_step_status
from forven.transition_evidence import evidence_timestamp
from tests.test_pipeline_outcome_integrity import _workflow

CREATED = "2026-12-16T07:23:45+00:00"
SEAL = "2026-07-01T00:00:00+00:00"
SETTINGS = {
    "quick_screen": {"min_trades": 20},
    "gauntlet": {"min_trades": 30},
    "walk_forward": {"n_folds": 5, "in_sample_pct": 0.7},
    "robustness_thresholds": {"wfa_min_fold_trades": 5},
}


def _plan(tf: str = "4h", first: str = "2019-01-01") -> ResearchCalendar:
    return plan_research_calendar(
        created_at=CREATED, cutoff=SEAL, first_bar=first, timeframe=tf, settings=SETTINGS,
        screen_days=365, optimization_days=730, sweep_days=730,
    )


def _optimizer_config(calendar: ResearchCalendar) -> dict:
    start = calendar.validation_not_before
    bar = timedelta(hours=4)

    def dates(offset: int, bars: int) -> dict:
        return {
            "start": (start + bar * offset).isoformat(),
            "end": (start + bar * (offset + bars - 1)).isoformat(),
            "bars": bars,
        }

    return {
        "holdout_applied": True,
        "validation_not_before": start.isoformat(),
        "selection_window": dates(-3000, 3000),
        "grid_window": dates(-3000, 2100),
        "optimizer_validation_window": {**dates(-900, 900), "n_splits": 3},
        "validation_window": dates(0, 2000), "minimum_validation_bars": 2000,
    }


def seed_selection_history(workflow: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """A completed 4h screen and search for tests of the following workflow steps."""
    plan = _plan()
    monkeypatch.setattr("forven.research_contract.research_read_cutoff", lambda: SEAL)
    steps = {s["step_key"]: s for s in get_workflow_detail(workflow["id"])["steps"]}
    update_step_status(steps["quick_screen"]["id"], "passed", output={"research_calendar": plan.as_dict()})
    with get_db() as conn:
        conn.execute("UPDATE strategies SET timeframe='4h' WHERE id=?", (workflow["strategy_id"],))
        conn.execute(
            """INSERT INTO backtest_results
               (result_id, strategy_id, result_type, symbol, timeframe, metrics_json, config_json, created_at)
               SELECT 'OPT-1', id, 'optimization', symbol, timeframe, '{"status":"succeeded"}', ?, ?
               FROM strategies WHERE id=?""",
            (json.dumps(_optimizer_config(plan)), CREATED, workflow["strategy_id"]),
        )
    update_step_status(
        steps["validation_optimization"]["id"], "passed", result_id="OPT-1",
        output={"result_id": "OPT-1", "timeframe": "4h", "best_params": {"rsi_period": 21, "rsi_entry": 35}},
    )


@pytest.mark.parametrize("timeframe, hours", [("15m", .25), ("1h", 1), ("4h", 4), ("1d", 24)])
def test_slow_screen_never_expands_confirmation_over_the_last_screen_bar(
    monkeypatch: pytest.MonkeyPatch, timeframe: str, hours: float,
) -> None:
    calendar = _plan(timeframe)
    assert ResearchCalendar.from_dict(calendar.as_dict()) == calendar
    assert calendar.end_exclusive == evidence_timestamp(SEAL)
    bar = timedelta(hours=hours)
    # The cadence must come from the actual workflow winner.
    monkeypatch.setattr("forven.wfa_window.measured_trade_rate", lambda *_: pytest.fail("uses future data"))
    budget = optimization_history_requirements(
        "test", timeframe, 365, SETTINGS, calendar=calendar,
        screen_metrics={"total_trades": 25, "backtest_months": 8 if hours < 1 else 25 if hours == 1 else 45},
    )
    dates = calendar.optimizer_window(budget)
    assert budget["trade_rate_source"] == "workflow_screen"
    assert budget["minimum_validation_bars"] >= budget["structural_minimum_bars"]
    assert evidence_timestamp(dates["end"]) + bar == calendar.end_exclusive
    assert evidence_timestamp(dates["start"]) + bar * (budget["selection_bars"] + budget["selection_purge_bars"]) >= calendar.validation_not_before
    for days in (365, 730, 1460):
        window = calendar.screen_window(timeframe, days)
        assert evidence_timestamp(window["end"]) + bar == calendar.validation_not_before
        assert calendar.contains_screen(timeframe, window["end"])
        assert not calendar.contains_screen(timeframe, evidence_timestamp(window["end"]) + bar / 2)


def test_short_history_protects_structural_minimum_and_reports_infeasible_interval() -> None:
    calendar = _plan("4h", "2025-01-01")
    budget = optimization_history_requirements("test", "4h", 730, SETTINGS, calendar=calendar)
    assert budget["reserved_bars"] >= budget["structural_minimum_bars"] >= 420
    daily = optimization_history_requirements("test", "1d", 730, SETTINGS, calendar=calendar)
    assert daily["insufficient_reserve"] is True
    assert daily["minimum_validation_bars"] >= daily["structural_minimum_bars"]
    with pytest.raises(ValueError, match="Insufficient independent"):
        calendar.optimizer_window(daily)


def test_earlier_creation_or_tighter_seal_never_unseals_data() -> None:
    calendar = plan_research_calendar(
        created_at="2025-10-02T00:35:00+02:00", cutoff=SEAL, first_bar=None,
        timeframe="4h", settings=SETTINGS, screen_days=365, optimization_days=730, sweep_days=365,
    )
    assert calendar.end_exclusive == datetime(2025, 10, 1, tzinfo=timezone.utc)
    config = _optimizer_config(calendar)
    assert calendar.permits_confirmation(config, "4h", SEAL)
    assert not calendar.permits_confirmation(config, "4h", calendar.validation_not_before)
    assert not calendar.permits_confirmation({**config, "grid_window": None}, "4h", SEAL)
    assert not calendar.permits_confirmation({**config, "validation_not_before": None}, "4h", SEAL)
    assert not calendar.permits_confirmation({**config, "validation_window": config["selection_window"]}, "4h", SEAL)


def test_real_workflow_freezes_screen_widening_sweep_and_optimizer_dates(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _workflow()
    sid = workflow["strategy_id"]
    steps = {step["step_key"]: step for step in get_workflow_detail(workflow["id"])["steps"]}
    monkeypatch.setattr("forven.dataeng.coverage.ensure_coverage", lambda *a, **k: {"status": "ready"})
    monkeypatch.setattr("forven.dataeng.coverage.coverage_days", lambda *_: 5000)
    monkeypatch.setattr(tasks, "_data_quality_block", lambda *args, **kw: None)
    monkeypatch.setattr(api_core, "stage_backtest_duration_days", lambda key: 365 if key == "quick_screen" else 730)
    seen = []

    def submit(body: api_core.BacktestSubmitBody, **kwargs: object) -> dict:
        seen.append(body)
        return {
            "result_id": f"test-{len(seen)}",
            "metrics": {"total_trades": 12 if len(seen) == 1 else 55, "backtest_months": 24,
                        "end_date": body.end, "start_date": body.start},
        }

    monkeypatch.setattr(tasks, "_submit_backtest", submit)
    screen = tasks.run_quick_screen(workflow, steps["quick_screen"])
    assert screen["status"] == "passed", screen
    assert [body.duration_days for body in seen] == [365, 730]
    calendar = ResearchCalendar.from_dict(screen["research_calendar"])
    update_step_status(steps["quick_screen"]["id"], "passed", result_id=screen["result_id"], output=screen)
    sweep = tasks.run_timeframe_sweep(workflow, steps["timeframe_sweep"])
    assert sweep["status"] == "passed"
    assert set(sweep["result_ids"]) == set(sweep["submitted"])
    assert len(seen) > 2
    assert all(calendar.contains_screen(body.timeframe, body.end) for body in seen)
    assert all(calendar.screen_window(body.timeframe, body.duration_days)["start"] == body.start for body in seen)
    # Even a matching, more recent and better-looking run is ineligible when
    # its last candle closes on the wrong side of the partition.
    with get_db() as conn:
        row = conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone()
        params = json.loads(row["params"])
        for tf, end, sharpe in [
            ("1h", seen[0].end, 0.75),
            ("4h", calendar.validation_not_before.isoformat(), 9),
            ("15m", None, 8),
        ]:
            config = {"params": params, "as_of": tasks._workflow_as_of(workflow),
                      "engine_version": BACKTEST_ENGINE_VERSION, "end": end}
            conn.execute(
                """INSERT INTO backtest_results
                   (result_id, strategy_id, result_type, symbol, timeframe, metrics_json, config_json, created_at)
                   VALUES (?, ?, 'backtest', 'ETH/USDT', ?, ?, ?, ?)""",
                (tf, sid, tf, json.dumps({"total_trades": 100, "sharpe": sharpe}), json.dumps(config),
                 workflow["created_at"]),
            )
    assert tasks._best_sweep_result(sid, "1h", params=params, calendar=calendar)[:2] == ("1h", "1h")
    update_step_status(steps["quick_screen_gate"]["id"], "passed", output={
        "selection_timeframe": "1h", "metrics": screen["metrics"],
    })
    monkeypatch.setattr(tasks, "_best_sweep_timeframe", lambda *a, **k: pytest.fail("picked a second winner"))
    captured = []
    monkeypatch.setattr(tasks, "_submit_optimization", lambda body: captured.append(body) or {"result_id": "opt"})
    outcome = tasks.run_validation_optimization(workflow, steps["validation_optimization"])
    assert outcome["status"] == "running", outcome
    body = captured[0]
    assert body.timeframe == "1h"
    assert evidence_timestamp(body.validation_not_before) == calendar.validation_not_before
    assert evidence_timestamp(body.end) + timedelta(hours=1) == calendar.end_exclusive
    assert calendar.end_exclusive - timedelta(hours=body.minimum_validation_bars) >= calendar.validation_not_before


@pytest.mark.parametrize("case", ["unpriced", "wrong_market", "manual_zero_cost", "manual_short", "thin", "valid"])
def test_only_measured_workflow_alternatives_can_replace_the_screen(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from forven import brain
    from forven.quick_screen_rule import window_risk

    workflow = _workflow()
    sid = workflow["strategy_id"]
    calendar = _plan()
    steps = {step["step_key"]: step for step in get_workflow_detail(workflow["id"])["steps"]}
    with get_db() as conn:
        params = json.loads(conn.execute("SELECT params FROM strategies WHERE id=?", (sid,)).fetchone()[0])
        for tf in ("1h", "4h"):
            alternate = tf == "4h"
            market = "SOL/USDT" if alternate and case == "wrong_market" else "ETH/USDT"
            window = calendar.screen_window(tf, 7 if alternate and case == "manual_short" else 365)
            leg = {
                "total_trades": 6 if alternate and case == "thin" else 100,
                "sharpe": 4. if alternate else 1., "max_drawdown_pct": .10, "total_return_pct": .08,
                "profit_factor": 1.4, "win_rate": .5, "gross_profit": .28, "gross_loss": .20,
                "funding_applied": True, "funding_complete": not (alternate and case == "unpriced"),
            }
            metrics = {**leg, "in_sample": leg, "out_of_sample": leg, "window_risk": window_risk(leg, leg, leg)}
            config = {
                "params": params, "as_of": tasks._workflow_as_of(workflow), "engine_version": BACKTEST_ENGINE_VERSION,
                "fee_bps": 0 if alternate and case == "manual_zero_cost" else 6, **window,
            }
            conn.execute(
                """INSERT INTO backtest_results
                   (result_id,strategy_id,result_type,symbol,timeframe,metrics_json,config_json,created_at)
                   VALUES (?,?,'backtest',?,?,?,?,?)""",
                (tf, sid, market, tf, json.dumps(metrics), json.dumps(config), workflow["created_at"]),
            )
            if not alternate:
                original = metrics
    update_step_status(steps["quick_screen"]["id"], "passed", result_id="1h", output={
        "result_id": "1h", "metrics": original, "research_calendar": calendar.as_dict(),
    })
    update_step_status(steps["timeframe_sweep"]["id"], "passed", output={
        "result_ids": {} if case.startswith("manual") else {"4h": "4h"},
    })
    monkeypatch.setattr(brain, "transition_stage", lambda **kwargs: {"to": "gauntlet"})
    gate = tasks.run_quick_screen_gate(workflow, steps["quick_screen_gate"])
    expected = "4h" if case == "valid" else "1h"
    assert gate["status"] == "passed" and gate["selection_timeframe"] == expected
    assert tasks._strategy_row(sid)["timeframe"] == expected


@pytest.mark.parametrize("defect", [
    "wrong_owner", "wrong_market", "wrong_quote", "overlap", "lost_calendar", "missing_nested", "shifted", "none",
])
def test_confirmation_requires_actual_independent_window_before_any_profile_write(
    monkeypatch: pytest.MonkeyPatch, defect: str,
) -> None:
    plan = _plan()
    config = _optimizer_config(plan)
    if defect == "overlap":
        config["selection_window"]["end"] = config["validation_window"]["start"]
    if defect == "missing_nested":
        config.pop("optimizer_validation_window")
    if defect == "wrong_quote":
        config["symbol"] = "ETH/USDC"
    workflow = {"strategy_id": "a", "id": "w", "created_at": CREATED}
    screen = {} if defect == "lost_calendar" else {"research_calendar": plan.as_dict()}
    monkeypatch.setattr(tasks, "_strategy_row", lambda sid: {
        "id": sid, "symbol": "ETH/USDT", "timeframe": "4h", "metrics": '{"total_trades":22}',
    })
    monkeypatch.setattr(tasks, "_latest_step_output", lambda wid, step:
                        screen if step == "quick_screen" else {"result_id": "opt"})
    monkeypatch.setattr(tasks, "_load_result_payload", lambda rid: {
        "config": config, "result_type": "optimization", "strategy_id": "b" if defect == "wrong_owner" else "a",
        "symbol": "BTC" if defect == "wrong_market" else "ETH", "timeframe": "4h", "metrics": {"status": "succeeded"},
    })
    monkeypatch.setattr("forven.research_contract.research_read_cutoff", lambda: SEAL)
    calls = []
    monkeypatch.setattr(tasks, "_select_and_persist_execution_profile", lambda *a: calls.append("select") or {})
    monkeypatch.setattr(tasks, "_submit_backtest", lambda body, **kwargs: calls.append("confirm") or {
        "result_id": "confirm", "metrics": {"scored_window": "whole",
                                           "start_date": "2020-01-01" if defect == "shifted" else body.start,
                                           "end_date": body.end, "total_trades": 35},
    })
    outcome = tasks.run_confirmation_backtest(workflow, {})
    assert calls == (["select", "confirm"] if defect in ("none", "shifted") else [])
    if defect == "none":
        assert outcome["status"] == "passed", outcome
    else:
        assert outcome["status"] == "blocked_operator" and outcome["reason_code"] == "missing_evidence"
        assert outcome["merit"] is False


@pytest.mark.parametrize("tf", ["1h", "4h", "1d"])
def test_extra_cadence_reserve_does_not_consume_decades_of_research(tf: str) -> None:
    defaults = {**SETTINGS, "gauntlet": {"min_trades": 20, "wfa_min_folds": 2}}
    plan = plan_research_calendar(
        created_at=CREATED, cutoff=SEAL, first_bar="2017-01-01", timeframe=tf, settings=defaults,
        screen_days=730, optimization_days=730, sweep_days=730,
    )
    assert plan.end_exclusive - plan.validation_not_before == timedelta(days=730)
    # A higher admission floor still expands the reserve. No gate is changed.
    larger = plan_research_calendar(
        created_at=CREATED, cutoff=SEAL, first_bar="2017-01-01", timeframe=tf, settings=SETTINGS,
        screen_days=730, optimization_days=730, sweep_days=730,
    )
    assert larger.end_exclusive - larger.validation_not_before == timedelta(days=1095)


def test_exact_minimum_dated_fold_counts_both_bar_openings() -> None:
    start = datetime(2022, 1, 1, tzinfo=timezone.utc)
    assert tasks._window_supports_wfa_folds(start.isoformat(), (start + timedelta(days=419)).isoformat(), "1d")
    assert not tasks._window_supports_wfa_folds(start.isoformat(), (start + timedelta(days=418)).isoformat(), "1d")
