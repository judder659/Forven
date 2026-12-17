"""Paper approval closes only the exact workflow gate that asked for it."""

from __future__ import annotations

import json

import pytest
from fastapi import HTTPException

from forven import brain, db
from forven.control_plane.approvals import post_approve_approval
from forven.control_plane.models import ApprovalDecisionBody
from forven.gauntlet import engine
from forven.gauntlet.store import get_workflow_detail
from tests.test_committed_backtest_sync import _measurements, _row
from tests.test_gauntlet_queue_integrity import _workflow


def _pending(monkeypatch: pytest.MonkeyPatch) -> tuple[dict, int]:
    w = _workflow()
    sid = w["strategy_id"]
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET stage='gauntlet',status='gauntlet',metrics=? WHERE id=?",
                     (json.dumps(_measurements()), sid))
        conn.execute("""UPDATE gauntlet_steps SET status='passed',attempt_count=1
                        WHERE workflow_id=? AND step_key!='paper_promotion_gate'""", (w["id"],))
        conn.execute("UPDATE gauntlet_steps SET result_id=? WHERE workflow_id=? AND step_key='confirmation_backtest'",
                     ("the-confirmation", w["id"]))
    monkeypatch.setattr(brain, "evaluate_promotion", lambda *a, **kw: (True, "evaluated"))
    monkeypatch.setattr("forven.gauntlet.status.get_strategy_gauntlet_status",
                        lambda *a, **kw: {"ok": True, "missing_required": []})
    monkeypatch.setattr("forven.strategies.execution_contract.capture_confirmation",
                        lambda *a: {"verified": True, "result_id": "the-confirmation"})
    transition = engine.resume_workflow(w["id"], max_steps=1)["last_outcome"]
    assert transition["status"] == "blocked_operator"
    assert transition["reason_code"] == "operator_promotion_approval_required"
    return w, int(transition["transition"]["approval_id"])


def test_paper_approval_and_gate_completion_share_a_commit(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    w, aid = _pending(monkeypatch)
    result = post_approve_approval(aid, ApprovalDecisionBody(actor="operator"))
    assert result["ok"] and _row(w["strategy_id"])["stage"] == "paper"
    detail = get_workflow_detail(w["id"])
    assert detail["workflow"]["status"] == "passed"
    assert all(s["status"] == "passed" and s["attempt_count"] == 1 for s in detail["steps"])
    step = next(s for s in detail["steps"] if s["step_key"] == "paper_promotion_gate")
    assert json.loads(step["output_json"])["approval_id"] == aid
    assert step["error_json"] is None
    with db.get_db() as conn:
        assert conn.execute("SELECT 1 FROM gauntlet_events WHERE workflow_id=? AND event_type='paper_approved'",
                            (w["id"],)).fetchone()


@pytest.mark.parametrize("change", ["cancel", "new_params", "other_approval", "recheck", "new_confirmation"])
def test_a_stale_or_mismatched_approval_cannot_clear_other_work(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    w, aid = _pending(monkeypatch)
    sid = w["strategy_id"]
    if change == "cancel":
        engine.cancel_workflow(w["id"])
    else:
        with db.get_db() as conn:
            if change == "new_params":
                conn.execute("UPDATE strategies SET params=? WHERE id=?", (json.dumps({"period": 29}), sid))
            elif change == "other_approval":
                conn.execute("""UPDATE gauntlet_steps
                                SET error_json=json_set(error_json, '$.transition.approval_id', '999')
                                WHERE workflow_id=? AND step_key='paper_promotion_gate'""", (w["id"],))
            elif change == "new_confirmation":
                conn.execute("""UPDATE gauntlet_steps SET result_id='next'
                                WHERE workflow_id=? AND step_key='confirmation_backtest'""", (w["id"],))
            elif change == "recheck":
                conn.execute("""UPDATE gauntlet_steps SET status='queued'
                                WHERE workflow_id=? AND step_key='cost_stress'""", (w["id"],))
    before = get_workflow_detail(w["id"])
    with pytest.raises(HTTPException) as blocked:
        post_approve_approval(aid, ApprovalDecisionBody(actor="operator"))
    assert blocked.value.status_code == 400
    assert _row(sid)["stage"] == "gauntlet"
    assert get_workflow_detail(w["id"])["steps"] == before["steps"]


@pytest.mark.parametrize("replacement", ["id", "payload", "claim", "identity"])
def test_paper_review_is_rechecked_inside_the_writer(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, replacement: str,
) -> None:
    w, aid = _pending(monkeypatch)
    sid = w["strategy_id"]
    payload = db.get_approval(aid)["payload"]
    if replacement in {"id", "claim"}:
        result = brain.transition_stage(
            sid, "paper", actor="ui", skip_approval_gate=True,
            evidence={"promotion_approval": {"id": aid + (replacement == "id"), "payload": payload}},
        )
        assert result["to"] == "gauntlet" and result["reason_code"] == "stale_validation"
    else:
        def changed(*_args, **_kwargs):
            with db.get_db() as conn:
                if replacement == "identity":
                    conn.execute("UPDATE strategies SET pinned_backtest_id='new-review' WHERE id=?", (sid,))
                else:
                    conn.execute("UPDATE approvals SET payload=? WHERE id=?",
                                 (json.dumps({**payload, "trigger_actor": "api"}), aid))
            return True, "valid"

        monkeypatch.setattr(brain, "evaluate_promotion", changed)
        with pytest.raises(HTTPException, match="reviewed strategy"):
            post_approve_approval(aid, ApprovalDecisionBody(actor="operator"))
    assert _row(sid)["stage"] == "gauntlet"
    assert db.get_approval(aid)["status"] == "pending_approval"
    assert get_workflow_detail(w["id"])["workflow"]["status"] == "blocked_operator"


def _end_review(monkeypatch: pytest.MonkeyPatch, decision: str) -> tuple[dict, int, dict]:
    from forven.control_plane.approvals import expire_overdue_approvals, post_deny_approval

    workflow, aid = _pending(monkeypatch)
    if decision == "denied":
        post_deny_approval(aid, ApprovalDecisionBody(actor="operator"))
    else:
        with db.get_db() as conn:
            conn.execute("UPDATE approvals SET expires_at='2000-01-01' WHERE id=?", (aid,))
        assert expire_overdue_approvals(aid) == 1
    gate = next(step for step in get_workflow_detail(workflow["id"])["steps"]
                if step["step_key"] == "paper_promotion_gate")
    return workflow, aid, gate


@pytest.mark.parametrize("decision", ["denied", "expired"])
def test_only_explicit_retry_of_an_ended_decision_can_request_a_fresh_review(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, decision: str,
) -> None:
    from forven import policy
    from forven.gauntlet.status import get_strategy_gauntlet_status

    w, aid, gate = _end_review(monkeypatch, decision)
    sid = w["strategy_id"]
    monkeypatch.setattr(policy, "evaluate_promotion", lambda *a, **kw: (True, "verified"))
    status = get_strategy_gauntlet_status(sid)
    assert not status["ready_for_paper"] and status["pending_paper_approval_id"] is None
    assert status["paper_review_retry"]["decision"] == decision
    assert status["paper_review_retry"]["step_id"] == gate["id"]
    assert policy._promotion_gate_step(sid, "gauntlet")["status"] == "failed"
    assert engine.resume_workflow(w["id"], max_steps=1)["steps_run"] == 0
    assert w["id"] not in engine.list_active_workflow_ids()
    with pytest.raises(ValueError):
        engine.retry_step(gate["id"])
    # A second manual promotion cannot orphan the operator hold or change the book.
    direct = brain.transition_stage(sid, "paper", actor="ui")
    assert direct["to"] == "gauntlet" and not direct.get("approval_id")
    assert db.get_approval(aid)["status"] == decision

    before = get_workflow_detail(w["id"])
    assert engine.retry_step(gate["id"], actor="api")["status"] == "queued"
    monkeypatch.setattr(brain, "_auto_approve_promotions_enabled", lambda *a: True)
    result = engine.resume_workflow(w["id"], max_steps=1)["last_outcome"]
    assert result["status"] == "blocked_operator"
    new_id = int(result["transition"]["approval_id"])
    assert new_id != aid and _row(sid)["stage"] == "gauntlet"
    assert db.get_approval(aid)["status"] == decision
    assert post_approve_approval(new_id, ApprovalDecisionBody(actor="operator"))["ok"]
    assert _row(sid)["stage"] == "paper"
    after = get_workflow_detail(w["id"])
    assert after["workflow"]["status"] == "passed"
    assert [s for s in after["steps"] if s["id"] != gate["id"]] == [
        s for s in before["steps"] if s["id"] != gate["id"]
    ]


@pytest.mark.parametrize("change", ["new_params", "new_confirmation", "incorrect_attempt", "other_request"])
def test_a_new_decision_cannot_use_a_stale_or_unrelated_review(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    w, aid, gate = _end_review(monkeypatch, "denied")
    sid = w["strategy_id"]
    with db.get_db() as conn:
        if change == "new_params":
            conn.execute("UPDATE strategies SET params=? WHERE id=?", ('{"period":999}', sid))
        elif change == "new_confirmation":
            conn.execute("UPDATE gauntlet_steps SET result_id='new' WHERE step_key='confirmation_backtest' AND workflow_id=?",
                         (w["id"],))
        elif change == "incorrect_attempt":
            conn.execute("UPDATE gauntlet_steps SET attempt_count=attempt_count+1 WHERE id=?", (gate["id"],))
        else:
            conn.execute("UPDATE approvals SET target_id='another' WHERE id=?", (aid,))
        assert not engine.ended_paper_review(conn, sid)
    with pytest.raises(ValueError):
        engine.retry_step(gate["id"], actor="operator")
    assert get_workflow_detail(w["id"])["workflow"]["status"] == "blocked_operator"
    assert _row(sid)["stage"] == "gauntlet"
