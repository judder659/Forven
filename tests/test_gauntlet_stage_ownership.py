"""A queued workflow cannot reclaim a strategy after an operator or lifecycle handoff."""
from __future__ import annotations

from typing import Any

import pytest

from forven.db import get_db
from forven.gauntlet import engine, store, worker
from tests.test_gauntlet_queue_integrity import _workflow


def _stage(workflow: dict, stage: str, *, owner: str = "brain") -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE strategies SET stage=?, status=?, owner=? WHERE id=?",
            (stage, stage, owner, workflow["strategy_id"]),
        )


@pytest.mark.parametrize("stage,cleanup", [
    ("probation", "operator"), (" LIVE ", "operator"), ("live_graduated", "operator"),
    ("paper-trading", "operator"), ("paper_queued", "operator"), ("promoted", "operator"),
    ("research_only", "terminal"), ("research-only", "terminal"), ("backtest-failed", "terminal"),
    ("retired", "terminal"), ("rejected", "terminal"), ("manual", None), ("prebuilt", None), ("unknown", None),
])
def test_protected_work_never_takes_a_visit_or_claim(
    forven_db: object, stage: str, cleanup: str | None,
) -> None:
    protected, ready = _workflow(), _workflow()
    _stage(protected, stage)
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_workflows SET updated_at='2001-01-01' WHERE id=?", (protected["id"],))
        if stage == "live_graduated":
            conn.execute("INSERT INTO strategy_probation(strategy_id,state,size_pct) VALUES(?,'active',25)",
                         (protected["strategy_id"],))
    assert engine.list_active_workflow_ids(max_workflows=1) == [ready["id"]]
    assert engine.claim_next_step(protected["id"]) is None
    assert engine.cancel_param_locked_workflows() == (cleanup == "operator")
    assert engine.cancel_orphaned_terminal_workflows() == (cleanup == "terminal")
    assert engine.resume_workflow(protected["id"], runner=lambda *_: pytest.fail("protected"))["steps_run"] == 0
    detail = store.get_workflow_detail(protected["id"])
    assert detail["workflow"]["status"] == ("cancelled" if cleanup else "pending")
    assert not any(step["attempt_count"] for step in detail["steps"])


@pytest.mark.parametrize("stage", ["backtesting", " researching ", "developing"])
def test_legacy_candidate_still_runs(forven_db: object, stage: str) -> None:
    workflow = _workflow()
    _stage(workflow, stage)
    assert engine.list_active_workflow_ids() == [workflow["id"]]
    assert engine.claim_next_step(workflow["id"])["attempt_count"] == 1


@pytest.mark.parametrize("hold", ["approval", "operator", "system", "legacy_status", "conflicting_status"])
def test_maintenance_respects_operator_control(forven_db: object, hold: str) -> None:
    workflow = _workflow()
    sid, wid = workflow["strategy_id"], workflow["id"]
    with get_db() as conn:
        if hold == "approval":
            conn.execute("""INSERT INTO approvals(approval_type,target_id,created_at,updated_at)
                            VALUES('promotion',?,datetime('now'),datetime('now'))""", (sid,))
        elif hold == "operator":
            conn.execute("""UPDATE gauntlet_steps SET status='blocked_operator'
                            WHERE workflow_id=? AND step_key='paper_promotion_gate'""", (wid,))
        elif hold == "system":
            conn.execute("UPDATE strategies SET owner='system' WHERE id=?", (sid,))
        elif hold == "conflicting_status":
            conn.execute("UPDATE strategies SET stage='quick_screen', status='deployed' WHERE id=?", (sid,))
        else:
            conn.execute("UPDATE strategies SET stage='', status='manual' WHERE id=?", (sid,))
    before = store.get_workflow_detail(wid)
    assert not engine.list_active_workflow_ids()
    assert engine.claim_next_step(wid) is None
    with pytest.raises(ValueError, match="outstanding holds"):
        engine.restart_workflow_with_current_settings(sid, created_by="operator", reason="recheck")
    if hold in {"approval", "operator"}:
        _stage(workflow, "paper")
    assert engine.resume_workflow(wid, runner=lambda *_: pytest.fail("held"))["steps_run"] == 0
    assert engine.cancel_param_locked_workflows() == 0
    assert store.get_workflow_detail(wid) == before


@pytest.mark.parametrize("attempts", [1, 8])
def test_handoff_while_retry_or_drain_scans_wins(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, attempts: int,
) -> None:
    workflow = _workflow()
    step = engine.claim_next_step(workflow["id"])
    engine.block_step(step["id"], "blocked_runtime", message="temporary")
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_steps SET attempt_count=?, updated_at='2001-01-01' WHERE id=?",
                     (attempts, step["id"]))
    before = store.get_workflow_detail(workflow["id"])
    classify = engine._step_block_reason_code

    def move_during_scan(error: object) -> str:
        _stage(workflow, "probation")
        return classify(error)

    monkeypatch.setattr(engine, "_step_block_reason_code", move_during_scan)
    assert (engine.requeue_retryable_blocked_steps if attempts == 1 else engine.drain_exhausted_blocked_steps)() == 0
    with pytest.raises(ValueError, match="outstanding holds"):
        engine.retry_step(step["id"], actor="operator")
    assert store.get_workflow_detail(workflow["id"]) == before


def test_reentry_during_ownership_sweep_is_not_cancelled(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _workflow()
    _stage(workflow, "paper")
    cancel = engine.cancel_workflow

    def moved(workflow_id: str, **kwargs: Any) -> dict:
        _stage(workflow, "gauntlet")
        return cancel(workflow_id, **kwargs)

    monkeypatch.setattr(engine, "cancel_workflow", moved)
    assert engine.cancel_param_locked_workflows() == 0
    assert engine.claim_next_step(workflow["id"])["step_key"] == "quick_screen"


@pytest.mark.parametrize("handoff", ["waiting", "running"])
def test_worker_rechecks_ownership_both_before_and_after_work(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, handoff: str,
) -> None:
    workflow = _workflow()
    wid, sid = workflow["id"], workflow["strategy_id"]
    monkeypatch.setattr(worker, "_active", set())
    monkeypatch.setattr(worker._pool, "submit", lambda *_: None)
    monkeypatch.setattr("forven.cpu_priority.lower_thread_priority", lambda *_: None)
    outcome = engine.resume_workflow(wid, background_steps=True)["last_outcome"]
    step = engine._running_step(wid)
    job = outcome["background_job_id"]
    ran = []
    if handoff == "waiting":
        _stage(workflow, "live")

    def adapter(*_: Any) -> dict:
        ran.append(True)
        _stage(workflow, "probation")
        return {"status": "passed"}

    worker._execute(job, workflow, step, adapter)
    assert ran == ([] if handoff == "waiting" else [True])
    with get_db() as conn, worker.validation_attempt(step, job):
        assert not worker.attempt_is_current(conn, worker.current_attempt(), sid)
        assert not conn.execute("SELECT 1 FROM gauntlet_artifacts WHERE artifact_key=?", (job,)).fetchone()
        conn.execute("UPDATE gauntlet_steps SET started_at='2001-01-01', output_json='{}' WHERE id=?", (step["id"],))
    assert engine.recover_stale_running_steps(refund_restart_attempt=True) == {"blocked_runtime": 0}
    assert engine.resume_workflow(wid, runner=lambda *_: pytest.fail("late worker"))["steps_run"] == 0
    assert store.get_workflow_detail(wid)["workflow"]["status"] == "cancelled"


def test_mid_visit_stage_handoff_does_not_claim_the_next_step(forven_db: object) -> None:
    workflow = _workflow()

    def runner(*_: Any) -> dict:
        _stage(workflow, "manual")
        return {"status": "passed"}

    assert engine.resume_workflow(workflow["id"], runner=runner, max_steps=12)["steps_run"] == 1
    assert not store.get_workflow_detail(workflow["id"])["steps"][1]["attempt_count"]


@pytest.mark.parametrize("status", ["active", "ready", "inflight"])
def test_non_lifecycle_status_does_not_block_research(forven_db: object, status: str) -> None:
    workflow = _workflow()
    with get_db() as conn:
        conn.execute("UPDATE strategies SET status=? WHERE id=?", (status, workflow["strategy_id"]))
    assert engine.list_active_workflow_ids() == [workflow["id"]]
    assert engine.claim_next_step(workflow["id"])["step_key"] == "quick_screen"


@pytest.mark.parametrize("protection", ["approval", "conflicting_status", "template"])
@pytest.mark.parametrize("reason", ["insufficient_evidence", "awaiting_data_backfill"])
def test_data_recovery_skips_protected_work_before_inspecting_or_archiving(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, protection: str, reason: str,
) -> None:
    from forven.dataeng import dead_markets
    from forven.gauntlet import recovery

    workflow = _workflow()
    sid, wid = workflow["strategy_id"], workflow["id"]
    engine.resume_workflow(wid, runner=lambda *_: {
        "status": "blocked_data", "retryable": False, "reason_code": reason,
    })
    with get_db() as conn:
        if protection == "approval":
            conn.execute("""INSERT INTO approvals(approval_type,target_id,created_at,updated_at)
                            VALUES('promotion',?,datetime('now'),datetime('now'))""", (sid,))
        elif protection == "conflicting_status":
            conn.execute("UPDATE strategies SET status='live_graduated' WHERE id=?", (sid,))
        else:
            conn.execute("UPDATE strategies SET owner='system' WHERE id=?", (sid,))
    before = store.get_workflow_detail(wid)
    monkeypatch.setattr("forven.brain.archive_untestable", lambda *_a, **_kw: pytest.fail("archived"))
    monkeypatch.setattr(dead_markets, "dead_market_index", lambda: pytest.fail("looked up stale market"))
    assert recovery.resolve_evidence_blocks() == {"history_requeued": 0, "archived_untestable": 0}
    assert recovery.resolve_dead_market_blocks() == {"archived_dead_market": 0}
    assert store.get_workflow_detail(wid) == before
