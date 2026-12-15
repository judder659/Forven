"""An optimization poll must preserve evidence identity and never submit twice."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from forven.db import get_db
from forven.gauntlet import engine, tasks
from tests.test_pipeline_outcome_integrity import _workflow


def _optimization(status: str = "succeeded", *, result_id: str = "opt-old") -> tuple[dict, dict]:
    workflow = _workflow()
    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results
               (result_id, strategy_id, result_type, symbol, timeframe, metrics_json, config_json, created_at)
               VALUES (?, ?, 'optimization', 'ETH', '4h', ?, ?, ?)""",
            (result_id, workflow["strategy_id"],
             json.dumps({"status": status, "best_params": {"period": 20}}) if status == "succeeded" else "{}",
             json.dumps({"status": status}), now),
        )
        conn.execute(
            "UPDATE gauntlet_steps SET status='passed' WHERE workflow_id=? AND step_key IN "
            "('quick_screen', 'timeframe_sweep', 'quick_screen_gate')", (workflow["id"],),
        )
    step = engine.claim_next_step(workflow["id"])
    assert step and step["step_key"] == "validation_optimization"
    engine._preserve_running_step(step, {"status": "running", "result_id": result_id, "timeframe": "4h"})
    return workflow, step


def _forbid_resubmit(*_: Any) -> None:
    pytest.fail("missing or invalid evidence must not immediately dispatch another optimization")


def test_successful_and_running_polls_preserve_selected_timeframe(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow, _ = _optimization("running")
    monkeypatch.setattr(tasks, "_submit_optimization", _forbid_resubmit)
    running = engine.resume_workflow(workflow["id"])["last_outcome"]
    assert running["status"] == "running" and running["timeframe"] == "4h"
    with get_db() as conn:
        conn.execute(
            "UPDATE backtest_results SET metrics_json=?, config_json=? WHERE result_id='opt-old'",
            (json.dumps({"best_params": {"period": 14}}), json.dumps({"status": "succeeded"})),
        )
    result = engine.resume_workflow(workflow["id"])["last_outcome"]
    assert result["status"] == "passed" and result["timeframe"] == "4h"
    assert result["best_params"] == {"period": 14}


@pytest.mark.parametrize("damage", ["foreign", "wrong_kind", "trashed", "missing", "no_params", "wrong_interval", "cancelled"])
def test_invalid_result_never_passes_or_immediately_resubmits(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    workflow, _ = _optimization()
    monkeypatch.setattr(tasks, "_submit_optimization", _forbid_resubmit)
    foreign_id = _workflow()["strategy_id"]
    with get_db() as conn:
        if damage == "foreign":
            conn.execute("UPDATE backtest_results SET strategy_id=? WHERE result_id='opt-old'", (foreign_id,))
        elif damage == "missing":
            conn.execute("DELETE FROM backtest_results WHERE result_id='opt-old'")
        else:
            assignment = {
                "no_params": "metrics_json='{}'",
                "wrong_kind": "result_type='backtest'",
                "trashed": "deleted_at=datetime('now')",
                "wrong_interval": "timeframe='15m'",
                "cancelled": "config_json=json_set(config_json, '$.status', 'cancelled')",
            }[damage]
            conn.execute(f"UPDATE backtest_results SET {assignment} WHERE result_id='opt-old'")
    result = engine.resume_workflow(workflow["id"])["last_outcome"]
    assert result["status"] in {"blocked_runtime", "blocked_operator"}
    assert result["merit"] is False and not result.get("best_params")
    if damage == "cancelled":
        assert result["status"] == "blocked_operator" and result["retryable"] is False


@pytest.mark.parametrize("timestamp", ["bad clock", "2999-01-01T00:00:00Z"])
def test_unusable_pending_timestamps_cannot_heartbeat_forever(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, timestamp: str,
) -> None:
    workflow, _ = _optimization("pending")
    monkeypatch.setattr(tasks, "_submit_optimization", _forbid_resubmit)
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET created_at=? WHERE result_id='opt-old'", (timestamp,))
    result = engine.resume_workflow(workflow["id"])["last_outcome"]
    assert result["status"] == "blocked_runtime" and result["merit"] is False


def test_missing_submit_handle_is_immediately_actionable(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    workflow = _workflow()
    monkeypatch.setattr(tasks, "_submit_optimization", lambda body: {"status": "running"})
    monkeypatch.setattr("forven.dataeng.coverage.ensure_coverage", lambda *a, **kw: {"status": "ready"})
    result = tasks.run_validation_optimization(workflow, {})
    assert result["status"] == "blocked_runtime" and result["merit"] is False
    assert "result" in result["message"].lower()


def test_only_one_driver_can_replace_an_interrupted_optimization(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow, _ = _optimization("failed")
    with get_db() as conn:
        conn.execute(
            "UPDATE backtest_results SET config_json=json_set(config_json, '$.error', ?) WHERE result_id='opt-old'",
            ("Server restarted while job was running",),
        )
    submissions = []
    competing_visits = []

    def submit(body: object) -> dict:
        submissions.append(body)
        if len(submissions) == 1:
            competing_visits.append(engine.resume_workflow(workflow["id"]))
        return {"status": "running", "result_id": "replacement"}

    monkeypatch.setattr(tasks, "_submit_optimization", submit)
    monkeypatch.setattr("forven.dataeng.coverage.ensure_coverage", lambda *a, **kw: {"status": "ready"})
    result = engine.resume_workflow(workflow["id"])
    assert len(submissions) == 1 and competing_visits[0]["steps_run"] == 0
    assert result["last_outcome"]["result_id"] == "replacement"
    pending = engine._running_step(workflow["id"])
    assert pending and pending["attempt_count"] == 1 and pending["result_id"] == "replacement"


@pytest.mark.parametrize("status", ["running", "polling"])
def test_restart_recovers_a_durable_optimization_without_a_second_attempt(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, status: str,
) -> None:
    workflow, step = _optimization()
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    with get_db() as conn:
        conn.execute(
            "UPDATE gauntlet_steps SET started_at=?, output_json=json_set(output_json, '$.status', ?) WHERE id=?",
            (old, status, step["id"]),
        )
    monkeypatch.setattr(tasks, "_submit_optimization", _forbid_resubmit)
    recovered = engine.recover_stale_running_steps(stale_after_minutes=1, refund_restart_attempt=True)
    assert recovered["blocked_runtime"] == 0
    assert engine.resume_workflow(workflow["id"])["last_outcome"]["status"] == "passed"
    with get_db() as conn:
        current = conn.execute("SELECT attempt_count, result_id FROM gauntlet_steps WHERE id=?", (step["id"],)).fetchone()
    assert tuple(current) == (1, "opt-old")


def test_cancelled_run_stays_parked_until_operator_requests_a_new_attempt(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow, step = _optimization("cancelled")
    monkeypatch.setattr(tasks, "_submit_optimization", _forbid_resubmit)
    assert engine.resume_workflow(workflow["id"])["last_outcome"]["status"] == "blocked_operator"
    assert engine.requeue_retryable_blocked_steps() == 0
    assert engine.drain_exhausted_blocked_steps() == 0
    with pytest.raises(ValueError, match="not retryable"):
        engine.retry_step(step["id"])
    restarted = engine.retry_step(step["id"], actor="api")
    assert restarted["status"] == "queued" and restarted["result_id"] is None


def test_expired_job_is_closed_before_replacement(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    workflow, _ = _optimization("running")
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET created_at='2000-01-01' WHERE result_id='opt-old'")
    statuses = []

    def submit(body: object) -> dict:
        statuses.append(tasks._load_result_payload("opt-old")["config"]["status"])
        return {"status": "running", "result_id": "fresh"}

    monkeypatch.setattr(tasks, "_submit_optimization", submit)
    monkeypatch.setattr("forven.dataeng.coverage.ensure_coverage", lambda *a, **kw: {"status": "ready"})
    result = engine.resume_workflow(workflow["id"])["last_outcome"]
    assert result["result_id"] == "fresh"
    assert statuses == ["failed"]
    assert tasks._load_result_payload("opt-old")["config"]["reason_code"] == "optimization_expired"


def test_completion_between_scan_and_timeout_wins(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    workflow, _ = _optimization("running")
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET created_at='2000-01-01' WHERE result_id='opt-old'")

    def finish() -> float:
        with get_db() as conn:
            conn.execute(
                "UPDATE backtest_results SET metrics_json=?, config_json=? WHERE result_id='opt-old'",
                (json.dumps({"best_params": {"period": 14}}), json.dumps({"status": "succeeded"})),
            )
        return 60.0

    monkeypatch.setattr(tasks, "_async_result_max_age_minutes", finish)
    monkeypatch.setattr(tasks, "_submit_optimization", _forbid_resubmit)
    assert engine.resume_workflow(workflow["id"])["last_outcome"]["status"] == "running"
    assert engine.resume_workflow(workflow["id"])["last_outcome"]["status"] == "passed"


def test_operator_cancel_during_replacement_preflight_prevents_dispatch(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow, _ = _optimization("failed")
    with get_db() as conn:
        conn.execute(
            "UPDATE backtest_results SET config_json=json_set(config_json, '$.error', ?) WHERE result_id='opt-old'",
            ("Server restarted while job was running",),
        )

    def cancel(*args: Any, **kwargs: Any) -> dict:
        engine.cancel_workflow(workflow["id"], actor="operator")
        return {"status": "ready"}

    monkeypatch.setattr("forven.dataeng.coverage.ensure_coverage", cancel)
    monkeypatch.setattr(tasks, "_submit_optimization", _forbid_resubmit)
    result = engine.resume_workflow(workflow["id"])["last_outcome"]
    assert result["status"] == "blocked_operator"
    assert engine.resume_workflow(workflow["id"])["last_outcome"]["status"] == "cancelled"
