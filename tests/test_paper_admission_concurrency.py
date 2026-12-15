"""Queue ordering is advisory until the exact paper allocation commits."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException

from forven import brain, db, evolution, paper_pool, policy
from forven.control_plane.approvals import post_approve_approval
from forven.control_plane.models import ApprovalDecisionBody
from forven.gauntlet.store import get_workflow_detail
from tests.test_gate_plan import _config, _insert_gauntlet_strategy, _insert_paper_strategy
from tests.test_gauntlet_approved_workflow import _pending


@pytest.mark.parametrize("cap", ["max_strategies", "max_per_market", "max_per_family"])
def test_competing_paper_entry_cannot_take_the_last_slot_twice(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, cap: str,
) -> None:
    workflow, aid = _pending(monkeypatch)
    sid = workflow["strategy_id"]
    cfg = _config(paper_pool={cap: 1})
    policy.save_pipeline_config(cfg)
    before = get_workflow_detail(workflow["id"])

    def compete(*args: object, **kwargs: object) -> tuple[bool, str]:
        # A separate, unrelated strategy can finish after this preflight.
        assert policy.paper_admission_reason(sid, cfg, record=False) is None
        with db.get_db() as conn:
            _insert_paper_strategy(conn, "COMPETITOR")
        return True, "all preflight checks completed"

    monkeypatch.setattr(brain, "evaluate_promotion", compete)
    with pytest.raises(HTTPException, match="waiting for a paper slot"):
        post_approve_approval(aid, ApprovalDecisionBody(actor="operator"))
    assert db.get_approval(aid)["status"] == "pending_approval"
    assert get_workflow_detail(workflow["id"])["steps"] == before["steps"]
    with db.get_db() as conn:
        assert [row["id"] for row in paper_pool.paper_rows(conn)] == ["COMPETITOR"]
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "gauntlet"
        details = conn.execute(
            "SELECT json_extract(details_json, '$.gate_reason_code') FROM strategy_events "
            "WHERE strategy_id=? ORDER BY rowid DESC LIMIT 1", (sid,),
        ).fetchone()
        assert details and details[0] == "paper_queue_full"
    assert [row["strategy_id"] for row in policy.paper_queue_snapshot()] == [sid]
    # A deliberate retry after the operator frees the slot can finish normally.
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET stage='archived' WHERE id='COMPETITOR'")
    monkeypatch.setattr(brain, "evaluate_promotion", lambda *a, **kw: (True, "rechecked"))
    assert post_approve_approval(aid, ApprovalDecisionBody(actor="operator"))["ok"]
    assert policy.paper_queue_snapshot() == []
    assert get_workflow_detail(workflow["id"])["workflow"]["status"] == "passed"


def _ranked_waiters() -> dict:
    cfg = _config(paper_pool={"max_strategies": 1})
    with db.get_db() as conn:
        _insert_paper_strategy(conn, "P")
        _insert_gauntlet_strategy(conn, "FIRST", deflated_sharpe=0.95)
        _insert_gauntlet_strategy(conn, "SECOND", deflated_sharpe=0.80)
    for sid in ("FIRST", "SECOND"):
        assert policy.paper_admission_reason(sid, cfg)
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET stage='archived' WHERE id='P'")
    assert [row["strategy_id"] for row in policy.paper_queue_snapshot()] == ["FIRST", "SECOND"]
    return cfg


@pytest.mark.parametrize("changed", [False, True])
def test_expired_evidence_never_reserves_a_slot_and_newer_rank_wins(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, changed: bool,
) -> None:
    cfg = _ranked_waiters()
    first = policy.paper_queue_snapshot()[0]

    def attempt(sid: str, *args: object, **kwargs: object) -> dict[str, Any]:
        if sid == "FIRST":
            if changed:
                with db.get_db() as conn:
                    paper_pool._record(conn, sid, "capacity", 0.99, "", "", "freshly verified")
            return {"to": "gauntlet", "reason_code": "gate_failure", "gate_reason_code": "stale_validation",
                    "blocked_reason": "Re-run validation with the current parameters."}
        reason = policy.paper_admission_reason(sid, cfg)
        if reason:
            return {"to": "gauntlet", "gate_reason_code": "paper_queue_full", "blocked_reason": reason}
        with db.get_db() as conn:
            conn.execute("UPDATE strategies SET stage='paper' WHERE id=?", (sid,))
        return {"to": "paper"}

    monkeypatch.setattr(evolution, "transition_stage", attempt)
    offered = evolution.paper_admit_from_queue(cfg)
    assert [entry["admitted"] for entry in offered] == [False, not changed]
    waiter = policy.paper_queue_snapshot()[0]
    assert waiter["strategy_id"] == "FIRST"
    assert waiter["queued_at"] == first["queued_at"]
    if changed:
        assert waiter["kind"] == "capacity" and waiter["reason"] == "freshly verified"
    else:
        assert waiter["kind"] == "recheck" and "validation" in waiter["reason"]
        # Passing again rejoins capacity ranking at the original queue age.
        assert policy.paper_admission_reason("FIRST", cfg)
        restored = policy.paper_queue_snapshot()[0]
        assert restored["kind"] == "capacity" and restored["queued_at"] == first["queued_at"]


def test_expired_waiter_never_blocks_a_preview_before_the_next_scheduled_prune(forven_db: object) -> None:
    cfg = _ranked_waiters()
    with db.get_db() as conn:
        conn.execute("UPDATE paper_queue SET updated_at='2000-01-01' WHERE strategy_id='FIRST'")
    assert policy.paper_admission_reason("SECOND", cfg, record=False) is None
    assert [row["strategy_id"] for row in policy.paper_queue_snapshot()] == ["SECOND"]
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM paper_queue").fetchone()[0] == 2


def test_admission_preserves_place_until_writer_and_never_scores_inside_it(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _ranked_waiters()
    policy.save_pipeline_config(cfg)
    monkeypatch.setattr(policy, "_evaluate_gauntlet_gate", lambda *a, **kw: (True, "evaluated"))
    assert policy.evaluate_promotion("FIRST", "gauntlet", "paper")[0]
    assert [row["strategy_id"] for row in policy.paper_queue_snapshot()] == ["FIRST", "SECOND"]
    assert "higher-ranked" in policy.paper_admission_reason("SECOND", cfg, record=False)
    with db.get_db() as conn:
        score = policy.prepare_paper_rank(conn, "FIRST")
        assert score is not None
        monkeypatch.setattr(policy, "_paper_evidence_score", lambda *_: pytest.fail("score inside writer"))
        monkeypatch.setattr(policy, "load_pipeline_config", lambda: pytest.fail("repair inside writer"))
        conn.execute("BEGIN IMMEDIATE")
        assert policy.recheck_paper_admission(conn, "FIRST", score) is None
        assert [row["strategy_id"] for row in paper_pool.queue_snapshot(conn)] == ["FIRST", "SECOND"]
        paper_pool.release_waiter(conn, "FIRST")
        assert [row["strategy_id"] for row in paper_pool.queue_snapshot(conn)] == ["SECOND"]


def test_new_cap_after_uncapped_preflight_requires_a_rank_without_writing_a_strike(forven_db: object) -> None:
    with db.get_db() as conn:
        _insert_gauntlet_strategy(conn, "UNRANKED")
        assert policy.prepare_paper_rank(conn, "UNRANKED") is None
    policy.save_pipeline_config(_config(paper_pool={"max_strategies": 1}))
    with db.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        blocked = policy.recheck_paper_admission(conn, "UNRANKED", None)
        assert blocked and blocked.reason_code == "stale_validation"
        assert not conn.execute("SELECT 1 FROM gate_rejections WHERE strategy_id='UNRANKED'").fetchone()


def test_duplicate_after_preflight_is_blocked_before_approval_consumption(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow, aid = _pending(monkeypatch)
    sid = workflow["strategy_id"]

    def competing_admission(*args: object, **kwargs: object) -> tuple[bool, str]:
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO strategies (id, name, type, timeframe, symbol, params, stage, status)
                   SELECT 'DOUBLE', 'other', type, timeframe, symbol, params, 'paper', 'paper'
                   FROM strategies WHERE id=?""", (sid,),
            )
        return True, "validated"

    monkeypatch.setattr(brain, "evaluate_promotion", competing_admission)
    with pytest.raises(HTTPException, match="double exposure"):
        post_approve_approval(aid, ApprovalDecisionBody(actor="operator"))
    assert db.get_approval(aid)["status"] == "pending_approval"
    assert get_workflow_detail(workflow["id"])["workflow"]["status"] == "blocked_operator"
    with db.get_db() as conn:
        assert [row["id"] for row in paper_pool.paper_rows(conn)] == ["DOUBLE"]


@pytest.mark.parametrize("held", ["cancelled", "failed_gate", "blocked_operator", "pending_approval"])
def test_paper_pool_does_not_take_an_operator_or_workflow_decision(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, held: str,
) -> None:
    workflow, aid = _pending(monkeypatch)
    sid = workflow["strategy_id"]
    if held != "pending_approval":
        with db.get_db() as conn:
            conn.execute("UPDATE approvals SET status='rejected' WHERE id=?", (aid,))
            conn.execute("UPDATE gauntlet_workflows SET status='passed' WHERE id=?", (workflow["id"],))

    def decision_lands(*args: object, **kwargs: object) -> tuple[bool, str]:
        assert held != "pending_approval", "Do not run the gate when approval is already pending"
        with db.get_db() as conn:
            conn.execute("UPDATE gauntlet_workflows SET status=? WHERE id=?", (held, workflow["id"]))
        return True, "validated"

    monkeypatch.setattr(brain, "evaluate_promotion", decision_lands)
    result = brain.transition_stage(sid, "paper", actor=paper_pool.ADMISSION_ACTOR)
    assert result["to"] == "gauntlet"
    if held == "pending_approval":
        assert result["approval_id"] == str(aid)
    else:
        assert result["reason_code"] == "workflow_owns_transition"
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM approvals WHERE target_id=?", (sid,)).fetchone()[0] == 1


def test_exact_duplicate_is_an_operator_hold_not_a_failed_strategy(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_gauntlet_gate_hygiene import _paper_gate
    from tests.test_pipeline_outcome_integrity import _workflow

    outcome = _paper_gate(monkeypatch, _workflow(), {
        "to": "gauntlet", "reason_code": "duplicate_trading_strategy",
        "blocked_reason": "An identical strategy already trades this market.",
    })
    assert outcome["status"] == "blocked_operator"
    assert outcome["reason_code"] == "duplicate_trading_strategy"
    assert outcome["merit"] is False and outcome["retryable"] is False


@pytest.mark.parametrize("code", ["paper_queue_full", "missing_evidence"])
def test_automatic_slot_offer_only_revisits_a_workflow_waiting_on_capacity(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, code: str,
) -> None:
    import json

    workflow, aid = _pending(monkeypatch)
    with db.get_db() as conn:
        conn.execute("DELETE FROM approvals WHERE id=?", (aid,))
        conn.execute("UPDATE gauntlet_workflows SET status='blocked_runtime' WHERE id=?", (workflow["id"],))
        conn.execute(
            """UPDATE gauntlet_steps SET status='blocked_runtime',error_json=?
               WHERE workflow_id=? AND step_key='paper_promotion_gate'""",
            (json.dumps({"reason_code": code}), workflow["id"]),
        )
    result = brain.transition_stage(workflow["strategy_id"], "paper", actor=paper_pool.ADMISSION_ACTOR)
    assert result["to"] == "gauntlet"
    if code == "paper_queue_full":
        assert result["reason_code"] == "operator_promotion_approval_required"
        assert db.get_approval(int(result["approval_id"]))["status"] == "pending_approval"
    else:
        assert result["reason_code"] == "workflow_owns_transition"
        assert "approval_id" not in result
