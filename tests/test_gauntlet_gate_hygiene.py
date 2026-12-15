"""A gate without a measurement cannot issue a merit verdict."""

from __future__ import annotations

import json
from typing import Any

import pytest

from forven import policy
from forven.db import get_db
from forven.gauntlet import engine, status, tasks
from tests.test_pipeline_outcome_integrity import _workflow


def _paper_gate(
    monkeypatch: pytest.MonkeyPatch, workflow: dict, transition: dict, *, missing: dict | None = None,
) -> dict:
    monkeypatch.setattr(status, "get_strategy_gauntlet_status", lambda *a, **kw: {
        "ok": True, "missing_required": list(missing or {}), "tests": missing or {},
    })
    monkeypatch.setattr(tasks, "_transition_to_paper", lambda **kw: transition)
    return tasks.run_paper_promotion_gate(workflow, {})


@pytest.mark.parametrize("code", [
    "canonical_backtest_required", "duplicate_gate_unavailable", "verification_failure",
    "runtime_unloadable", "lifecycle_conflict", "no_metrics_error", "no_symbol_evidence",
    "wip_cap_exceeded", "dethrone_cooldown_active", "dethrone_soak_active",
])
def test_infrastructure_and_capacity_never_read_as_bad_performance(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, code: str,
) -> None:
    result = _paper_gate(monkeypatch, _workflow(), {
        "to": "gauntlet", "reason_code": code, "blocked_reason": "Worded differently",
    })
    assert result["status"] == "blocked_runtime"
    assert result["merit"] is False and result["retryable"] is True
    assert result["reason_code"] in engine.RETRYABLE_BLOCK_REASON_CODES


@pytest.mark.parametrize("key, code", [
    ("walk_forward", "wfa_window_insufficient"), ("cost_stress", "stale_validation"),
    ("parameter_jitter", "missing_evidence"),
])
def test_targeted_rerun_uses_structured_code_and_clears_obsolete_handles(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, key: str, code: str,
) -> None:
    workflow = _workflow()
    with get_db() as conn:
        conn.execute(
            """UPDATE gauntlet_steps SET status='passed', result_id='old', started_at='2000-01-01',
               output_json=?, attempt_count=1 WHERE workflow_id=? AND step_key=?""",
            (json.dumps({"background_job_id": "obsolete"}), workflow["id"], key),
        )
    transition = {"to": "gauntlet", "reason_code": "gate_failure", "gate_reason_code": code,
                  "validation_steps": [] if key == "walk_forward" else [key], "reason": "New prose"}
    result = _paper_gate(monkeypatch, workflow, transition)
    assert result["status"] == "blocked_runtime" and result["reason_code"] == code
    with get_db() as conn:
        row = conn.execute(
            "SELECT status,attempt_count,result_id,output_json,started_at FROM gauntlet_steps WHERE workflow_id=? AND step_key=?",
            (workflow["id"], key),
        ).fetchone()
    assert tuple(row) == ("queued", 1, None, "{}", None)


def test_exhausted_window_rerun_stops_with_repair_instructions(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _workflow()
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_steps SET status='passed', attempt_count=max_attempts "
                     "WHERE workflow_id=? AND step_key='walk_forward'", (workflow["id"],))
    result = _paper_gate(monkeypatch, workflow, {
        "to": "gauntlet", "reason_code": "gate_failure", "gate_reason_code": "wfa_window_insufficient",
    })
    assert result["status"] == "blocked_runtime" and result["merit"] is False
    assert result["retryable"] is False
    assert "walk_forward" in result["message"] and "retry" in result["message"].lower()


@pytest.mark.parametrize("state", ["error", "failed", "timed_out", "cancelled"])
def test_incomplete_validation_cannot_turn_a_stale_fail_string_into_merit(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    monkeypatch.setattr(policy, "load_pipeline_config", lambda: {"paper_door": {"mode": "strict"}})
    result = _paper_gate(monkeypatch, _workflow(), {}, missing={
        "walk_forward": {"status": state, "verdict": "FAIL", "error": "worker interrupted"},
    })
    assert result["status"] == "blocked_runtime" and result["merit"] is False


@pytest.mark.parametrize("condition", ["backfill_error", "unfillable"])
def test_bad_coverage_does_not_reach_scoring_or_merit(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, condition: str,
) -> None:
    coverage: dict[str, Any] = {"status": "partial", "backfill_error": "temporarily offline"}
    if condition == "unfillable":
        coverage = {"status": "unfillable"}
    monkeypatch.setattr("forven.dataeng.coverage.ensure_coverage", lambda *a, **kw: coverage)
    monkeypatch.setattr(tasks, "_data_quality_block", lambda *a: pytest.fail("no scoreable data"))
    result = tasks.run_quick_screen(_workflow(), {})
    assert result["merit"] is False
    assert result["reason_code"] == ("dead_market" if condition == "unfillable" else "awaiting_data_backfill")
    assert result["retryable"] is (condition != "unfillable")


def test_persistence_fallback_preserves_non_merit_and_reason(forven_db: object) -> None:
    workflow = _workflow()
    engine.resume_workflow(workflow["id"], runner=lambda *_: {
        "status": "failed_gate", "merit": False, "reason_code": "zero_trade",
        "details": {"not sortable": "x", 2: "y"},
    })
    with get_db() as conn:
        error = json.loads(conn.execute(
            "SELECT error_json FROM gauntlet_steps WHERE workflow_id=? AND step_key='quick_screen'", (workflow["id"],),
        ).fetchone()[0])
    assert error["merit"] is False and error["reason_code"] == "zero_trade"


def test_requested_target_does_not_override_an_operator_hold(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _paper_gate(monkeypatch, _workflow(), {
        "target_stage": "paper", "blocked_reason": "Approval required", "approval_id": "a-1",
    })
    assert result["status"] == "blocked_operator"
    assert result["retryable"] is False and result["merit"] is False


def test_step_output_before_setup_reports_missing_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    monkeypatch.setattr("forven.db.get_db", lambda: sqlite3.connect(":memory:"))
    with pytest.raises(ValueError, match="not found"):
        tasks._latest_step_output("absent", "walk_forward")
