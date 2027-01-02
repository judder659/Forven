"""Timeframe breadth is measured separately from author-declared winner selection."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from forven import api_core, db, policy
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.gauntlet import engine, tasks, worker
from forven.gauntlet.store import create_or_get_workflow
from forven.market_data import INTERVAL_TO_MS
from forven.strategies import backtest
from tests.test_gauntlet_queue_integrity import _strategy


def _run(sid: str, tf: str, *, kind: str = "backtest", metrics: dict | None = None, **config: object) -> str:
    rid = f"{tf}-{kind}"
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results
               (result_id, strategy_id, timeframe, result_type, symbol, config_json, metrics_json)
               VALUES (?, ?, ?, ?, 'ETH/USDT', ?, ?)""",
            (rid, sid, tf, kind, json.dumps({"engine_version": BACKTEST_ENGINE_VERSION, "params": {}, **config}),
             json.dumps(metrics if metrics is not None else {"total_trades": 30, "total_return_pct": .05, "sharpe": 1.5})),
        )
    return rid


@pytest.mark.parametrize("case", [
    "failed", "running", "cancelled", "what_if", "offline_example", "hidden", "trash", "empty",
    "wrong_engine", "wrong_params", "wrong_market", "nonfinite", "unknown_interval", "unverified_probe",
    "missing_trade_count", "missing_params",
])
def test_no_fabricated_breadth_or_merit_strike_for_missing_coverage(forven_db: object, case: str) -> None:
    sid = _strategy()
    _run(sid, "1h")
    _run(sid, "4h")
    options = {
        "failed": {"status": "failed"}, "running": {"status": "running"}, "cancelled": {"status": "cancelled"},
        "what_if": {"what_if": True}, "offline_example": {"offline_example": True},
        "wrong_params": {"params": {"period": 41}}, "wrong_engine": {"engine_version": BACKTEST_ENGINE_VERSION - 1},
        "empty": {"metrics": {}}, "nonfinite": {"metrics": {"total_trades": 40, "total_return_pct": "NaN"}},
        "unverified_probe": {"kind": "timeframe_coverage"},
        "missing_trade_count": {"metrics": {"total_return_pct": .12, "sharpe": 1.8}},
        "missing_params": {"params": None},
    }
    rid = _run(sid, "bogus" if case == "unknown_interval" else "15m", **options.get(case, {}))
    with db.get_db() as conn:
        if case == "hidden":
            conn.execute("UPDATE backtest_results SET deleted_at=datetime('now') WHERE result_id=?", (rid,))
        elif case == "trash":
            conn.execute("INSERT INTO backtest_result_trash VALUES (?, datetime('now'))", (rid,))
        elif case == "wrong_market":
            conn.execute("UPDATE backtest_results SET symbol='SOL/USDT' WHERE result_id=?", (rid,))
    ok, reason, tfs = policy._check_multi_tf_backtests(sid, 3)
    assert not ok and sorted(tfs) == ["1h", "4h"]
    assert reason.reason_code == "missing_evidence"
    assert reason.validation_steps == ("timeframe_sweep",)
    assert "2/3" in reason


def test_coverage_only_never_changes_declared_winner_or_double_runs(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = _strategy()
    params = {"_timeframe": "4h"}
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET timeframe='4h', params=? WHERE id=?", (json.dumps(params), sid))
    baseline = _run(sid, "4h", params=params)
    w = create_or_get_workflow(strategy_id=sid, created_by="pytest")
    step = engine.claim_next_step(w["id"])
    assert step
    calls = []

    def simulate(**kwargs: object) -> dict:
        assert kwargs["sync_strategy_state"] is False
        assert kwargs["whole_window"] is True
        assert kwargs["start_date"] == "2025-03-01"
        stop = datetime.fromisoformat(kwargs["end_date"]) + timedelta(milliseconds=INTERVAL_TO_MS[kwargs["timeframe"]])
        assert stop == datetime(2026, 3, 1, 4, tzinfo=timezone.utc)
        calls.append(kwargs["timeframe"])
        return {
            "metrics": {
                "total_trades": 40, "sharpe": 4.0, "total_return_pct": .45,
                "scored_input_sha256": "a" * 64,
            },
            "trades": [],
        }

    monkeypatch.setattr(backtest, "backtest_strategy", simulate)
    monkeypatch.setattr(api_core, "_write_backtest_result_artifacts", lambda *a, **kw: None)
    monkeypatch.setattr(api_core, "_build_backtest_chart_context_payload", lambda **kw: None)
    monkeypatch.setattr("forven.quant_skills_extractor.record_backtest_for_learning",
                        lambda **kw: pytest.fail("probe promoted as learning evidence"))
    monkeypatch.setattr(tasks, "_data_quality_block", lambda *args, **kwargs: None)
    window = {"start": "2025-03-01", "end": "2026-03-01"}
    with worker.validation_attempt(step):
        for _ in range(2):
            result = tasks._complete_timeframe_coverage(w, tasks._strategy_row(sid), window)
            assert result["status"] == "passed"
    assert len(set(calls)) == len(calls) == 2 and "4h" not in calls
    assert policy._check_multi_tf_backtests(sid)[0]
    assert tasks._latest_backtest_result(sid)["result_id"] == baseline
    assert tasks._best_sweep_result(sid, "4h", params=params)[0] == "4h"
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM backtest_results WHERE result_type='timeframe_coverage'").fetchone()[0] == 2
        conn.execute("UPDATE strategies SET params='{}' WHERE id=?", (sid,))
    assert not policy._check_multi_tf_backtests(sid)[0]


def test_coverage_uses_the_same_complete_confirmation_period_for_each_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The final 4h candle contains fifteen subsequent 15m opens and three 1h opens."""
    row = {"id": "sid", "symbol": "BTC/USDT", "timeframe": "4h"}
    start = "2025-11-21T12:00:00+00:00"
    window = {"start": start, "end": "2026-06-30T20:00:00+00:00"}
    checks, submits = {}, {}
    monkeypatch.setattr(policy, "_load_pipeline_settings", lambda: {
        "gate_sweep_timeframes": ["15m", "1h", "4h", "1d"], "gate_multi_tf_min_timeframes": 4,
    })
    monkeypatch.setattr(policy, "_check_multi_tf_backtests",
                        lambda sid, n: (len(submits) + 1 >= n, "need coverage", ["4h", *submits]))
    monkeypatch.setattr(api_core, "stage_backtest_duration_days", lambda stage: 365)

    def quality(symbol: str, tf: str, duration: int, **kwargs: str) -> None:
        checks[tf] = kwargs

    def submit(body: api_core.BacktestSubmitBody, **kwargs: object) -> None:
        assert body.whole_window and kwargs["timeframe_coverage"]
        submits[body.timeframe] = {"start": body.start, "end": body.end}

    monkeypatch.setattr(tasks, "_data_quality_block", quality)
    monkeypatch.setattr(api_core, "post_backtest_submit", submit)
    outcome = tasks._complete_timeframe_coverage({}, row, window)
    assert outcome["status"] == "passed"
    assert submits == checks == {
        "15m": {"start": start, "end": "2026-06-30T23:45:00+00:00"},
        "1h": {"start": start, "end": "2026-06-30T23:00:00+00:00"},
        "1d": {"start": start, "end": "2026-06-30T00:00:00+00:00"},
    }
    # The engine swaps reversed bounds. A short source must never authorize
    # a daily bar closing outside the independently scored interval.
    del submits["1d"]
    checks.clear()
    outcome = tasks._complete_timeframe_coverage({}, row, {"start": start, "end": "2025-11-21T16:00:00+00:00"})
    assert outcome["status"] == "blocked_operator" and not outcome["merit"]
    assert not checks and "1d" not in submits


def _prior_rejection(sid: str, *, confirmed: bool = True) -> dict:
    w = create_or_get_workflow(strategy_id=sid, created_by="pytest")
    message = "Gate failure: Multi-TF sweep incomplete: 1/3 timeframes tested (4h)"
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET stage='gauntlet',status='gauntlet' WHERE id=?", (sid,))
        conn.execute("UPDATE gauntlet_workflows SET status='failed_gate' WHERE id=?", (w["id"],))
        conn.execute("UPDATE gauntlet_steps SET status='passed',attempt_count=1 WHERE workflow_id=?", (w["id"],))
        if confirmed:
            conn.execute(
                """UPDATE gauntlet_steps SET output_json='{"result_id":"confirmed"}'
                   WHERE workflow_id=? AND step_key='confirmation_backtest'""", (w["id"],),
            )
        conn.execute(
            """UPDATE gauntlet_steps SET status='failed_gate',error_json=?
               WHERE workflow_id=? AND step_key='paper_promotion_gate'""",
            (json.dumps({"reason_code": "gate_failure", "message": message}), w["id"]),
        )
    return w


@pytest.mark.parametrize("confirmed", [True, False])
def test_upgrade_preserves_completed_validations_and_repairs_only_missing_coverage(
    forven_db: object, confirmed: bool,
) -> None:
    from forven.gauntlet.store import get_workflow_detail

    sid = _strategy()
    w = _prior_rejection(sid, confirmed=confirmed)
    assert engine.demote_failed_gate_strategies() == 0
    assert engine.demote_failed_gate_strategies() == 0
    detail = get_workflow_detail(w["id"])
    states = {s["step_key"]: s["status"] for s in detail["steps"]}
    assert states.pop("paper_promotion_gate") == ("pending" if confirmed else "blocked_operator")
    assert states.pop("timeframe_sweep") == ("queued" if confirmed else "passed")
    assert set(states.values()) == {"passed"}
    with db.get_db() as conn:
        events = conn.execute(
            "SELECT payload_json FROM gauntlet_events WHERE event_type='interval_coverage_repair'"
        ).fetchall()
        assert len(events) == 1 and "Multi-TF sweep incomplete" in events[0][0]
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "gauntlet"


def test_historical_generic_interval_denials_do_not_add_to_a_merit_strike(forven_db: object) -> None:
    from tests.test_policy_evidence_absence import _insert_rejections, _stage

    sid = _strategy()
    prior = "Multi-TF sweep incomplete: 1/3 timeframes tested (4h)"
    _insert_rejections(sid, "gate_reject", prior, 5)
    _insert_rejections(sid, "gate_reject", "An actual failed mandatory check", 1)
    policy._check_repeated_failure_auto_archive(sid, "gauntlet", "gate_reject", "An actual failed mandatory check")
    assert _stage(sid) == "quick_screen"
    assert policy._resolve_reason_code(prior) == "missing_evidence"


@pytest.mark.parametrize("settings", [
    {"gate_sweep_timeframes": ["1h", "4h"]},
    {"gate_sweep_timeframes": ["1h", "4h", "4h", "unsupported"]},
])
def test_unattainable_settings_wait_for_correction_instead_of_fabricating_intervals(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, settings: dict,
) -> None:
    sid = _strategy()
    _run(sid, "1h")
    monkeypatch.setattr(policy, "_load_pipeline_settings", lambda: settings)
    result = tasks._complete_timeframe_coverage({}, tasks._strategy_row(sid), {})
    assert result["status"] == "blocked_operator" and result["merit"] is False
    assert "3 supported timeframes" in result["message"]


@pytest.mark.parametrize("case, expected", [
    ("missing", "blocked_operator"), ("hidden", "blocked_operator"), ("zero_trades", "blocked_operator"),
    ("disabled_backfill", "blocked_operator"), ("missing_bars", "blocked_data"),
    ("incompatible", "failed_gate"), ("transient", "blocked_runtime"),
])
def test_coverage_distinguishes_unavailable_data_from_an_incompatible_strategy(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, case: str, expected: str,
) -> None:
    from forven.backtest_publication import strategy_snapshot
    from forven.dataeng import coverage

    sid = _strategy()
    _run(sid, "1h")
    _run(sid, "4h")
    with db.get_db() as conn:
        row = dict(conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone())
    monkeypatch.setattr(policy, "_load_pipeline_settings", lambda: {"gate_sweep_timeframes": ["1h", "4h", "1d"]})
    requests = []

    def ensure(symbol: str, tf: str, days: int, **kw: object) -> dict:
        requests.append((symbol, tf, days))
        assert kw.get("require_request_evidence") is True
        return ({"status": "backfilling"} if case == "missing_bars"
                else {"status": "ready", "autobackfill_disabled": True})

    def submit(*args: object, **kwargs: object) -> dict:
        if case == "incompatible":
            raise ValueError("generate_signals must return a frame")
        if case == "transient":
            raise TimeoutError("worker timed out")
        if case == "missing":
            return {"status": "succeeded"}
        rid = _run(sid, "1d", kind="timeframe_coverage", coverage_snapshot=strategy_snapshot(row),
                   metrics={"total_trades": 0 if case == "zero_trades" else 10, "total_return_pct": 0.0})
        if case == "hidden":
            with db.get_db() as conn:
                conn.execute("UPDATE backtest_results SET deleted_at='2025-01-01' WHERE result_id=?", (rid,))
        return {"status": "succeeded", "result_id": rid}

    monkeypatch.setattr(coverage, "ensure_coverage", ensure)
    monkeypatch.setattr(tasks, "_data_quality_block", lambda *args, **kwargs: (
        {"message": "not enough bars"} if case in {"disabled_backfill", "missing_bars"} else None
    ))
    monkeypatch.setattr(api_core, "post_backtest_submit", submit)
    outcome = tasks._complete_timeframe_coverage(
        {}, row, {"start": "2025-01-01", "end": "2026-01-01"},
    )
    assert outcome["merit"] is False and outcome["status"] == expected
    assert outcome["retryable"] == (expected in {"blocked_data", "blocked_runtime"})
    if case in {"disabled_backfill", "missing_bars"}:
        assert len(requests) == 1 and requests[0][:2] == ("ETH/USDT", "1d") and requests[0][2] >= 365
    else:
        assert not requests
    if case == "incompatible":
        assert outcome["reason_code"] == "insufficient_interval_evidence"
    elif case == "missing_bars":
        assert outcome["reason_code"] == "awaiting_data_backfill"
    else:
        assert outcome["reason_code"] == "missing_evidence"
    assert not policy._check_multi_tf_backtests(sid)[0]


def test_recovered_sweep_with_reset_attempt_counter_still_uses_the_frozen_window(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = _strategy()
    w = create_or_get_workflow(strategy_id=sid, created_by="pytest")
    with db.get_db() as conn:
        conn.execute("""UPDATE gauntlet_steps SET status='passed', output_json='{"result_id":"validated"}'
                        WHERE workflow_id=? AND step_key='confirmation_backtest'""", (w["id"],))
    window = {"start": "2025-01-01", "end": "2026-01-01"}
    monkeypatch.setattr(tasks, "_workflow_optimization_windows", lambda wf: ({}, window))
    monkeypatch.setattr(tasks, "_complete_timeframe_coverage",
                        lambda wf, row, dates: {"status": "passed", "window": dates})
    monkeypatch.setattr(tasks, "_submit_backtest",
                        lambda *a, **kw: pytest.fail("reopened candidate selection"))
    outcome = tasks.run_timeframe_sweep(w, {"attempt_count": 1})
    assert outcome["window"] == window


@pytest.mark.parametrize("blocked", ["blocked_data", "blocked_operator", "blocked_runtime"])
def test_pending_interval_work_retries_only_coverage_and_preserves_confirmation(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, blocked: str,
) -> None:
    from forven.gauntlet.store import get_workflow_detail
    from tests.test_gauntlet_research_calendar import seed_selection_history

    sid = _strategy()
    w = create_or_get_workflow(strategy_id=sid, created_by="pytest")
    with db.get_db() as conn:
        conn.execute("""UPDATE gauntlet_steps SET status='passed',attempt_count=1
                        WHERE workflow_id=? AND order_index < (SELECT order_index FROM gauntlet_steps
                        WHERE workflow_id=? AND step_key='confirmation_backtest')""", (w["id"], w["id"]))
    calls = []
    seed_selection_history(w, monkeypatch)
    _, window = tasks._workflow_optimization_windows(w)
    monkeypatch.setattr(tasks, "_submit_backtest", lambda *a, **kw: calls.append("confirm") or {
        "result_id": "confirmation", "metrics": {
            "total_trades": 50, "total_return_pct": .5,
            "scored_window": "whole", "start_date": window["start"], "end_date": window["end"],
        },
    })
    monkeypatch.setattr(tasks, "_complete_timeframe_coverage", lambda *a: {
        "status": blocked, "message": "Check the 1d series", "merit": False,
        "reason_code": "missing_evidence", "retryable": blocked != "blocked_operator",
    })
    outcome = engine.resume_workflow(w["id"], max_steps=1)
    assert outcome["last_outcome"]["status"] == blocked
    detail = get_workflow_detail(w["id"])
    steps = {step["step_key"]: step for step in detail["steps"]}
    assert steps["confirmation_backtest"]["status"] == "passed"
    assert steps["confirmation_backtest"]["result_id"] == "confirmation"
    assert steps["timeframe_sweep"]["status"] == blocked
    assert engine.claim_next_step(w["id"]) is None, "no validation should outrun its interval evidence"
    if blocked == "blocked_operator":
        with pytest.raises(ValueError):
            engine.retry_step(steps["timeframe_sweep"]["id"], actor="system")
    engine.retry_step(steps["timeframe_sweep"]["id"], actor="api")
    monkeypatch.setattr(tasks, "_complete_timeframe_coverage", lambda *a: {"status": "passed"})
    fixed = engine.resume_workflow(w["id"], max_steps=1)
    assert fixed["last_outcome"]["status"] == "passed"
    assert calls == ["confirm"]
    assert engine.claim_next_step(w["id"])["step_key"] == "walk_forward"
