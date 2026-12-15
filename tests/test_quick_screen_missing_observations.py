"""Missing observations cannot satisfy evidence requirements or count as losing trades."""

from __future__ import annotations

import json
from typing import Any

import pytest

from forven import brain, pipeline_comparisons, policy
from forven.db import get_db
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.gauntlet import engine
from tests.test_quick_screen_fair_sample import _insert_strategy, _screen, _slice
from tests.test_quick_screen_unjudged_evidence import _gate_payload, _runner, _step, _workflow


def _config(rule: str, *, testing: bool = False) -> dict:
    policy.save_pipeline_config({
        "pipeline_preset": "custom", "testing_mode": testing,
        "quick_screen": {"rule": rule, "min_trades": 20, "min_sharpe": 0.2, "min_total_return_pct": 1},
    })
    return policy.load_pipeline_config()


@pytest.mark.parametrize("rule", ["fair_sample", "strict"])
@pytest.mark.parametrize("field,comparison", [
    ("sharpe", "sharpe"), ("max_drawdown_pct", "drawdown_pct"), ("total_return_pct", "return_pct"),
])
@pytest.mark.parametrize("missing", [None, "NaN", True])
def test_absent_metrics_hold_the_gate_even_in_research_mode(
    forven_db: object, rule: str, field: str, comparison: str, missing: Any,
) -> None:
    cfg = _config(rule, testing=True)
    metrics = _slice(trades=80, sharpe=1.4)
    if missing is None:
        del metrics[field]
    else:
        metrics[field] = missing
    _insert_strategy("S-GAP", metrics)
    with pipeline_comparisons.capture() as observations:
        ok, message = policy.evaluate_promotion("S-GAP", "quick_screen", "gauntlet", dry_run=True)
    assert not ok and isinstance(message, policy.GateRejection)
    assert policy.classify_rejection_reason(message) == ("no_metrics_error", "evidence")
    assert "rerun" in message.lower()
    key = "is_sharpe" if field == "sharpe" and rule == "strict" else comparison
    item, = (row for row in observations if row["metric"] == key)
    assert item["passed"] is None and item["current"] is None
    assert policy._evaluate_quick_screen_gate("S-GAP", cfg)[1] == message
    result = brain.transition_stage("S-GAP", "gauntlet", actor="gauntlet_workflow")
    assert result["to"] == "quick_screen"
    assert result["gate_reason_code"] == "no_metrics_error"


@pytest.mark.parametrize("rule,field", [("fair_sample", "sharpe"), ("strict", "max_drawdown_pct")])
def test_six_missing_measurements_log_evidence_without_archival_strikes(
    forven_db: object, rule: str, field: str,
) -> None:
    _config(rule)
    metrics = _slice(trades=80, sharpe=1.4)
    del metrics[field]
    _insert_strategy("S-EVIDENCE", metrics)
    for _ in range(6):
        ok, message = policy.evaluate_promotion("S-EVIDENCE", "quick_screen", "gauntlet")
        assert not ok
    with get_db() as conn:
        rows = conn.execute("SELECT reason_code FROM gate_rejections WHERE strategy_id='S-EVIDENCE'").fetchall()
        assert [row[0] for row in rows] == ["no_metrics_error"] * 6
        assert conn.execute("SELECT stage FROM strategies WHERE id='S-EVIDENCE'").fetchone()[0] == "quick_screen"
        assert not conn.execute("SELECT 1 FROM strategy_events WHERE actor='auto_archive'").fetchone()


@pytest.mark.parametrize("rule", ["fair_sample", "strict"])
@pytest.mark.parametrize("field,metric", [("sharpe", 0.0), ("max_drawdown_pct", 0.31), ("total_return_pct", 0.0)])
def test_real_measurements_still_fail_the_same_thresholds(
    forven_db: object, rule: str, field: str, metric: float,
) -> None:
    cfg = _config(rule)
    metrics = _slice(trades=80, sharpe=1.4)
    metrics[field] = metric
    _insert_strategy("S-OBSERVED", metrics)
    ok, message = policy._evaluate_quick_screen_gate("S-OBSERVED", cfg)
    assert not ok and policy.classify_rejection_reason(message)[1] == "merit"


@pytest.mark.parametrize("rule", ["fair_sample", "strict"])
def test_real_zero_drawdown_and_legacy_metric_aliases_are_recognized(forven_db: object, rule: str) -> None:
    cfg = _config(rule)
    metrics = _slice(trades=80, sharpe=1.4)
    metrics["sharpe_ratio"] = metrics.pop("sharpe")
    del metrics["max_drawdown_pct"]
    metrics["max_drawdown"] = 0
    _insert_strategy("S-ALIASES", metrics)
    ok, message = policy._evaluate_quick_screen_gate("S-ALIASES", cfg)
    assert ok, message


@pytest.mark.parametrize("field", ["sharpe", "max_drawdown_pct", "total_return_pct"])
def test_fair_combination_needs_both_traded_slices(forven_db: object, field: str) -> None:
    cfg = _config("fair_sample")
    left, right = _slice(trades=32, sharpe=1.1), _slice(trades=24, sharpe=0.8)
    del left[field]
    _insert_strategy("S-SPLIT", {"is": {"metrics": left}, "oos": right})
    ok, message = policy._evaluate_quick_screen_gate("S-SPLIT", cfg)
    assert not ok and policy.classify_rejection_reason(message) == ("no_metrics_error", "evidence")


@pytest.mark.parametrize("rule", ["fair_sample", "strict"])
def test_an_incomplete_screen_is_never_demoted_or_allowed_through_optimization(
    forven_db: object, rule: str,
) -> None:
    _config(rule)
    workflow = _workflow("S-DAMAGED", rule=rule, min_trades=20, min_sharpe=0.2)
    metrics = _slice(trades=40, sharpe=1.2)
    del metrics["sharpe"]
    config = {"engine_version": BACKTEST_ENGINE_VERSION, "params": {"_timeframe": "1h"}, "as_of": workflow["created_at"]}
    with get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results
               (result_id,strategy_id,result_type,symbol,timeframe,metrics_json,config_json,created_at)
               VALUES ('qs-result','S-DAMAGED','backtest','SOL/USDT','1h',?,?,?)""",
            (json.dumps(metrics), json.dumps(config), workflow["created_at"]),
        )
    engine.resume_workflow(workflow["id"], max_steps=3, runner=_runner(metrics))
    error = _gate_payload(workflow["id"])
    assert error["status"] == "blocked_runtime"
    assert error["reason_code"] == "no_metrics_error" and error["merit"] is False
    assert error["retryable"] is True
    assert "Sharpe" in error["message"]
    assert _step(workflow["id"], "quick_screen")["status"] == "queued"
    assert _step(workflow["id"], "validation_optimization")["attempt_count"] == 0
    assert engine.drain_exhausted_blocked_steps() == engine.demote_failed_gate_strategies() == 0


def _awaiting_gate() -> tuple[dict, dict]:
    _config("fair_sample")
    workflow = _workflow("S-REPAIR", min_trades=20)
    metrics = _screen(_slice(trades=40, sharpe=2.5), _slice(trades=32, sharpe=2.4))
    del metrics["in_sample"]["max_drawdown_pct"]
    config = {"engine_version": BACKTEST_ENGINE_VERSION, "params": {"_timeframe": "1h"}, "as_of": workflow["created_at"]}
    with get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results
               (result_id,strategy_id,result_type,symbol,timeframe,metrics_json,config_json,created_at)
               VALUES ('qs-result','S-REPAIR','backtest','SOL/USDT','1h',?,?,?)""",
            (json.dumps(metrics), json.dumps(config), workflow["created_at"]),
        )
    engine.resume_workflow(workflow["id"], max_steps=2, runner=_runner(metrics))
    gate = engine.claim_next_step(workflow["id"])
    assert gate["step_key"] == "quick_screen_gate"
    return workflow, gate


@pytest.mark.parametrize("change", [
    "trashed", "cancelled", "another_market", "what_if", "exhausted", "new_attempt", "new_owner", "pending",
])
def test_repair_never_reopens_cancelled_foreign_or_exhausted_work(forven_db: object, change: str) -> None:
    from forven.gauntlet.tasks import run_quick_screen_gate

    workflow, gate = _awaiting_gate()
    mutations = {
        "trashed": "UPDATE backtest_results SET deleted_at=datetime('now')",
        "cancelled": "UPDATE backtest_results SET config_json=json_set(config_json, '$.status', 'cancelled')",
        "another_market": "UPDATE backtest_results SET symbol='XRP/USDT'",
        "what_if": "UPDATE backtest_results SET config_json=json_set(config_json, '$.what_if', 1)",
        "exhausted": "UPDATE gauntlet_steps SET attempt_count=max_attempts WHERE step_key='quick_screen'",
        "new_attempt": "UPDATE gauntlet_steps SET attempt_count=attempt_count+1 WHERE step_key='quick_screen_gate'",
        "new_owner": "UPDATE strategies SET stage='paper', status='paper'",
        "pending": """INSERT INTO approvals (approval_type,target_type,target_id,status,created_at,updated_at)
                      VALUES('strategy_promotion_approval','strategy','S-REPAIR','pending_approval',datetime('now'),datetime('now'))""",
    }
    with get_db() as conn:
        conn.execute(mutations[change])
    outcome = run_quick_screen_gate(workflow, gate)
    assert outcome["reason_code"] == "no_metrics_error" and not outcome["merit"]
    assert outcome["retryable"] is False
    assert _step(workflow["id"], "quick_screen")["status"] == "passed"
    with get_db() as conn:
        assert conn.execute("SELECT metrics FROM strategies WHERE id='S-REPAIR'").fetchone()[0] is None
        assert conn.execute("SELECT COUNT(*) FROM backtest_results").fetchone()[0] == 1


def test_repaired_current_screen_supersedes_a_higher_but_incomplete_score(forven_db: object) -> None:
    from forven.gauntlet.tasks import run_quick_screen_gate

    workflow, gate = _awaiting_gate()
    outcome = run_quick_screen_gate(workflow, gate)
    assert outcome["validation_reruns"] == {"quick_screen": "scheduled"}
    engine.block_step(gate["id"], outcome["status"], message=outcome["message"], payload=outcome)
    rerun = engine.claim_next_step(workflow["id"])
    assert rerun["step_key"] == "quick_screen" and rerun["attempt_count"] == 2
    repaired = _screen(_slice(trades=40, sharpe=1.4), _slice(trades=32, sharpe=1.3))
    with get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results
               (result_id,strategy_id,result_type,symbol,timeframe,metrics_json,config_json,created_at)
               SELECT 'repaired',strategy_id,result_type,symbol,timeframe,?,config_json,
                      strftime('%Y-%m-%dT%H:%M:%f+00:00',created_at,'+1 minute')
                 FROM backtest_results WHERE result_id='qs-result'""",
            (json.dumps(repaired),),
        )
    engine.complete_step(rerun["id"], {"status": "passed", "result_id": "repaired", "metrics": repaired})
    engine.retry_step(gate["id"], actor="operator")
    result = engine.resume_workflow(workflow["id"], max_steps=1)
    assert result["last_outcome"]["status"] == "passed"
    with get_db() as conn:
        row = conn.execute("SELECT stage, metrics FROM strategies WHERE id='S-REPAIR'").fetchone()
        assert row["stage"] == "gauntlet"
        assert json.loads(row["metrics"])["sharpe"] == pytest.approx(1.3)
        assert conn.execute("SELECT COUNT(*) FROM backtest_results").fetchone()[0] == 2


def test_agent_preview_requests_a_measurement_without_inventing_a_losing_score(forven_db: object) -> None:
    from forven.strategies.candidate_checks import quick_screen_preview

    metrics = _screen(_slice(trades=28, sharpe=1.1), _slice(trades=25, sharpe=1.2))
    del metrics["in_sample"]["sharpe"]
    summary, failures = quick_screen_preview(metrics)
    assert "cannot measure Sharpe" in summary
    assert "Sharpe 0.00" not in summary
    assert "Rerun the screen backtest" in summary
    assert not failures


@pytest.mark.parametrize("other", ["symbol", "timeframe", "interval", "older", "partial"])
def test_only_a_fresh_complete_measurement_of_the_same_screen_can_repair_it(
    forven_db: object, other: str,
) -> None:
    from forven.gauntlet.tasks import _best_sweep_result

    workflow, _ = _awaiting_gate()
    measured = _screen(_slice(trades=40, sharpe=1.2), _slice(trades=32, sharpe=1.1))
    if other == "partial":
        del measured["in_sample"]["total_return_pct"]
    with get_db() as conn:
        if other == "older":
            conn.execute("UPDATE backtest_results SET created_at = strftime('%Y-%m-%dT%H:%M:%f+00:00',created_at,'+2 minutes')")
        conn.execute(
            """INSERT INTO backtest_results
               (result_id,strategy_id,result_type,symbol,timeframe,metrics_json,config_json,created_at)
               SELECT 'unrelated',strategy_id,result_type,?, ?, ?,
                      CASE WHEN ?='interval' THEN json_set(config_json,'$.duration_days',365) ELSE config_json END,
                      strftime('%Y-%m-%dT%H:%M:%f+00:00',?,'+1 minute')
                 FROM backtest_results WHERE result_id='qs-result'""",
            ("BTC/USDT" if other == "symbol" else "SOL/USDT", "4h" if other == "timeframe" else "1h",
             json.dumps(measured), other, workflow["created_at"]),
        )
    assert _best_sweep_result(
        "S-REPAIR", "1h", params={"_timeframe": "1h"}, since=workflow["created_at"],
        as_of=workflow["created_at"], fair_sample=True,
    )[1] == "qs-result"


def test_restored_gate_with_only_an_incomplete_strategy_row_needs_review(forven_db: object) -> None:
    from forven.gauntlet import store, tasks

    _config("fair_sample")
    _insert_strategy("S-LEGACY", {"total_trades": 40, "sharpe": 1.1})
    workflow = store.create_or_get_workflow(strategy_id="S-LEGACY", created_by="pytest")
    outcome = tasks.run_quick_screen_gate(workflow, {})
    assert outcome["status"] == "blocked_runtime"
    assert outcome["transition"]["gate_reason_code"] == "no_metrics_error"
    assert outcome["retryable"] is False and outcome["merit"] is False
    assert "Rerun" in outcome["message"]
