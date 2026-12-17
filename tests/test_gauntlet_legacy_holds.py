"""The failed-gate sweep cannot turn an old review or pending job into a verdict."""

from __future__ import annotations

import json
from typing import Any

import pytest

from forven.db import get_db
from forven.gauntlet import engine
from forven.gauntlet.store import get_workflow_detail
from tests.test_gauntlet_queue_integrity import _workflow


def _legacy_gate(payload: dict[str, Any]) -> dict[str, Any]:
    workflow = _workflow()
    with get_db() as conn:
        conn.execute(
            "UPDATE strategies SET stage='gauntlet', status='gauntlet' WHERE id=?", (workflow["strategy_id"],),
        )
        conn.execute(
            "UPDATE gauntlet_steps SET status='passed' WHERE workflow_id=? AND step_key<>'paper_promotion_gate'",
            (workflow["id"],),
        )
    engine.resume_workflow(workflow["id"], runner=lambda *_: {"status": "failed_gate", **payload})
    assert get_workflow_detail(workflow["id"])["workflow"]["status"] == "failed_gate"
    return workflow


@pytest.mark.parametrize(("payload", "expected"), [
    ({"reason_code": "holdout_pending"}, "holdout_pending"),
    ({"reason_code": "holdout_pending", "merit": False, "exhausted": True}, "holdout_pending"),
    ({"reason_code": "verification_failure"}, "verification_failure"),
    ({"reason_code": "missing_evidence", "merit": False}, "missing_evidence"),
    ({"reason_code": "dsr_unavailable"}, "dsr_unavailable"),
    ({"reason_code": "operator_promotion_approval_required"}, "operator_promotion_approval_required"),
    ({"reason_code": "gate_failure", "message": "Gate failure: Held-back test pending"}, "holdout_pending"),
    ({"reason_code": "gate_reject", "transition": {"gate_reason_code": "validation_in_flight"}},
     "validation_in_flight"),
    ({"reason_code": "gate_failure", "transition": {"gate_reason_code": "holdout_review"}}, "holdout_review"),
])
def test_legacy_unmeasured_gate_needs_review_without_repeating(
    forven_db: object, payload: dict[str, Any], expected: str,
) -> None:
    workflow = _legacy_gate(payload)
    wid = workflow["id"]
    before = get_workflow_detail(wid)
    old_gate = next(s for s in before["steps"] if s["step_key"] == "paper_promotion_gate")
    assert engine.demote_failed_gate_strategies() == 0
    assert engine.demote_failed_gate_strategies() == 0
    assert wid not in engine.list_active_workflow_ids()
    after = get_workflow_detail(wid)
    assert after["workflow"]["status"] == "blocked_operator"
    for prior, step in zip(before["steps"], after["steps"], strict=True):
        if step["id"] != old_gate["id"]:
            assert prior == step
            continue
        assert step["status"] == "blocked_operator"
        assert step["attempt_count"] == prior["attempt_count"]
        hold = json.loads(step["error_json"])
        assert hold["reason_code"] == expected
        assert hold["merit"] is False and hold["retryable"] is False
    with get_db() as conn:
        sid = workflow["strategy_id"]
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "gauntlet"
        assert not conn.execute("SELECT 1 FROM strategy_events WHERE to_state='archived'").fetchone()
        [event] = conn.execute(
            "SELECT step_id,payload_json FROM gauntlet_events WHERE event_type='evidence_hold_recovered'"
        ).fetchall()
        assert event["step_id"] == old_gate["id"]
        assert json.loads(event["payload_json"])["previous_failure"] == json.loads(old_gate["error_json"])


@pytest.mark.parametrize(("payload", "untestable"), [
    ({"reason_code": "zero_trade", "merit": False, "message": "No signals"}, True),
    ({"reason_code": "holdout_reject", "message": "Held-back test failed"}, False),
    ({"reason_code": "gate_failure", "transition": {"gate_reason_code": "profit_factor_reject"},
      "message": "Profit factor 0.5 below floor"}, False),
])
def test_measured_and_explicit_untestable_failures_keep_their_disposition(
    forven_db: object, payload: dict[str, Any], untestable: bool,
) -> None:
    workflow = _legacy_gate(payload)
    assert engine.demote_failed_gate_strategies() == 1
    with get_db() as conn:
        row = conn.execute(
            "SELECT stage,status_reason FROM strategies WHERE id=?", (workflow["strategy_id"],),
        ).fetchone()
        assert row["stage"] == "archived"
        assert str(row["status_reason"] or "").startswith("untestable:") is untestable


def test_recovery_rechecks_the_reviewed_failure_before_writing(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _legacy_gate({"reason_code": "missing_evidence"})
    recover = engine._hold_legacy_gate_failure

    def restart(review: dict, payload: dict, code: str) -> None:
        engine.restart_workflow_with_current_settings(
            workflow["strategy_id"], created_by="operator", reason="fresh run",
        )
        recover(review, payload, code)

    monkeypatch.setattr(engine, "_hold_legacy_gate_failure", restart)
    assert engine.demote_failed_gate_strategies() == 0
    assert get_workflow_detail(workflow["id"])["workflow"]["status"] == "pending"
    with get_db() as conn:
        assert not conn.execute("SELECT 1 FROM gauntlet_events WHERE event_type='evidence_hold_recovered'").fetchone()
