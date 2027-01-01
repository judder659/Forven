"""Approval and checkpoint controls do not restore historical execution."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path

from fastapi import HTTPException
import pytest

from forven import brain, db
from forven.agents import execution_state, manager
from forven.control_plane import approvals
from forven.control_plane.models import ApprovalDecisionBody
from tests.test_retired_agent_history import _insert_agent, _records
from tests.test_worker_recovery_identity import _old_task


@pytest.mark.parametrize("action", ["approve", "user_complete"])
@pytest.mark.parametrize("role", ["executor", "strategy-developer"])
def test_stale_execution_approval_cannot_queue_or_overwrite_historical_work(
    forven_db: Path, action: str, role: str,
) -> None:
    agent = "execution-trader"
    _insert_agent(agent, role=role, enabled=int(role == "strategy-developer"))
    task = _old_task(agent, "execution", status="blocked")
    # The linked database task is authoritative, not a missing or stale role in the request.
    request = db.insert_approval("task_approval", payload={"task_id": task, "agent_id": "researcher"})
    original = db.get_approval(request)
    row = _records(agent)[1][task]
    with pytest.raises(HTTPException) as caught:
        getattr(approvals, f"post_{action}_approval")(request, ApprovalDecisionBody())
    assert caught.value.status_code == 409 and "retired" in caught.value.detail.lower()
    assert db.get_approval(request) == original
    assert _records(agent)[1][task] == row


def test_historical_custom_research_approval_still_queues(forven_db: Path) -> None:
    agent = "execution-trader"
    _insert_agent(agent, role="strategy-developer")
    task = _old_task(agent, "research", status="blocked")
    request = db.insert_approval("task_approval", payload={"task_id": task})
    assert approvals.post_approve_approval(request, ApprovalDecisionBody())["ok"]
    assert [row["id"] for row in db.claim_pending_agent_tasks(agent)] == [task]


@pytest.mark.parametrize("status,ref", [
    ("pending_approval", "display"), ("pending", "numeric"), ("in_progress", "payload"),
])
@pytest.mark.parametrize("action", ["approve", "deny"])
def test_restart_preserves_unstarted_legacy_task_until_an_explicit_decision(
    forven_db: Path, status: str, ref: str, action: str,
) -> None:
    from forven import scheduler
    from forven.control_plane import status as control_status

    _insert_agent("developer", role="strategy-developer")
    task = _old_task("developer", "research", status="pending")
    with db.get_db() as conn:
        conn.execute("UPDATE agent_tasks SET started_at=NULL WHERE id=?", (task,))
    display = _records("developer")[1][task]["display_id"]
    request = db.insert_approval(
        "task_approval", target_type="task", status=status,
        target_id={"display": display, "numeric": str(task)}.get(ref),
        payload={"task_id": task} if ref == "payload" else {},
    )
    db.insert_approval("stage", target_type="strategy", status="pending")
    assert db.recover_dangling_runtime_tasks()["agent_blocked"] == 1
    assert not any(db.recover_dangling_runtime_tasks().values())
    scheduler._expire_old_pending_tasks()
    assert not db.claim_pending_agent_tasks("developer")
    assert _records("developer")[1][task]["status"] == "blocked"
    assert db.get_approval(request)["status"] == status
    with db.get_db() as conn:
        assert control_status._pending_approval_badge(conn)["count"] == 1
    item, = approvals.get_approvals_list(status="pending_approval")
    assert item["id"] == request and item["status"] == "pending_approval"
    assert item["linked_task"]["id"] == task
    decide = getattr(approvals, f"post_{action}_approval")
    assert decide(request, ApprovalDecisionBody())["ok"]
    with pytest.raises(HTTPException) as repeated:
        decide(request, ApprovalDecisionBody())
    assert repeated.value.status_code == 409
    scheduler._expire_old_pending_tasks()
    assert control_status.health_check()["details"]["queues"]["agent_stale_pending"] == 0
    if action == "approve":
        assert [row["id"] for row in db.claim_pending_agent_tasks("developer")] == [task]
    else:
        assert _records("developer")[1][task]["status"] == "failed"
    assert not db.claim_pending_agent_tasks("developer")


def test_recovery_does_not_convert_expired_or_already_started_attempts_to_fresh_reviews(forven_db: Path) -> None:
    _insert_agent("developer", role="strategy-developer")
    expired = _old_task("developer", "research", status="pending")
    prior = _old_task("developer", "research", status="pending")
    with db.get_db() as conn:
        conn.execute("UPDATE agent_tasks SET started_at=NULL WHERE id=?", (expired,))
    db.insert_approval("task_approval", payload={"task_id": expired}, expires_at="2000-01-01")
    db.insert_approval("task_approval", payload={"task_id": prior})
    before = _records("developer")
    db.recover_dangling_runtime_tasks()
    assert before == _records("developer")
    assert not db.claim_pending_agent_tasks("developer")


def test_denying_an_obsolete_request_preserves_both_conflicting_targets(forven_db: Path) -> None:
    _insert_agent("developer", role="strategy-developer")
    first, second = [_old_task("developer", "research", status="blocked") for _ in range(2)]
    before = _records("developer")
    request = db.insert_approval(
        "task_approval", target_type="task", target_id=before[1][first]["display_id"],
        payload={"task_id": second},
    )
    result = approvals.post_deny_approval(request, ApprovalDecisionBody())
    assert result["status"] == "denied"
    assert _records("developer") == before


def test_recovery_leaves_conflicting_approval_links_unchanged(forven_db: Path) -> None:
    _insert_agent("developer", role="strategy-developer")
    first, second = [_old_task("developer", "research", status="pending") for _ in range(2)]
    with db.get_db() as conn:
        conn.execute("UPDATE agent_tasks SET started_at=NULL WHERE id IN (?,?)", (first, second))
    before = _records("developer")
    request = db.insert_approval(
        "task_approval", target_type="task", target_id=before[1][first]["display_id"],
        payload={"task_id": second},
    )
    db.recover_dangling_runtime_tasks()
    assert _records("developer") == before
    assert not db.claim_pending_agent_tasks("developer")
    item, = approvals.get_approvals_list(status="pending_approval")
    assert item["linked_task"] is None
    with pytest.raises(HTTPException) as caught:
        approvals.post_approve_approval(request, ApprovalDecisionBody())
    assert caught.value.status_code == 409
    assert approvals.post_deny_approval(request, ApprovalDecisionBody())["status"] == "denied"
    assert _records("developer") == before


@pytest.mark.parametrize("bad_id", [2**63, "9" * 200, True, [1], 1.5])
def test_malformed_task_link_cannot_hide_other_decisions_or_act_on_a_task(
    review: tuple[int, int], bad_id: object,
) -> None:
    task, valid = review
    before = _records("developer")
    broken = db.insert_approval("task_approval", payload={"task_id": bad_id})
    decisions = {r["id"]: r for r in approvals.get_approvals_list(status="pending_approval")}
    assert decisions[valid]["linked_task"]["id"] == task
    assert decisions[broken]["linked_task"] is None
    with pytest.raises(HTTPException) as caught:
        approvals.post_approve_approval(broken, ApprovalDecisionBody())
    assert caught.value.status_code == 409
    assert approvals.post_deny_approval(broken, ApprovalDecisionBody())["status"] == "denied"
    assert _records("developer") == before


def test_failed_denial_write_preserves_the_open_request(
    review: tuple[int, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, request = review
    before = _records("developer")
    original = db.get_approval(request)

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("interrupted receipt")

    monkeypatch.setattr(approvals, "log_activity", fail)
    with pytest.raises(RuntimeError, match="interrupted receipt"):
        approvals.post_deny_approval(request, ApprovalDecisionBody())
    assert db.get_approval(request) == original and _records("developer") == before


@pytest.mark.parametrize("approval", ["retired", "ordinary"])
def test_checkpoint_cannot_substitute_for_an_approval_decision(forven_db: Path, approval: str) -> None:
    retired = approval == "retired"
    agent = "execution-trader" if retired else "developer"
    _insert_agent(agent, role="strategy-developer")
    task = _old_task(agent, "execution" if retired else "research", status="blocked")
    saved = execution_state.load_execution(task, agent)
    saved.save(messages=[{"role": "user", "content": "Pending decision"}])
    request = db.insert_approval("task_approval", payload={"task_id": task}) if not retired else None
    original = _records(agent)[1][task]
    with pytest.raises(HTTPException) as caught:
        execution_state.resume_checkpoint(task)
    assert caught.value.status_code == 409
    assert _records(agent)[1][task] == original
    assert execution_state.load_execution(task, agent).checkpoint == saved.checkpoint
    if request:
        assert db.get_approval(request)["status"] == "pending_approval"


@pytest.mark.parametrize("status", ["pending_approval", "denied", "expired", "approved"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_recovery_observes_approval_linked_by_display_id(
    forven_db: Path, interrupted: bool, status: str,
) -> None:
    from forven import task_progress

    agent = "developer"
    _insert_agent(agent, role="strategy-developer")
    initial = "interrupted" if interrupted else "blocked"
    task = _old_task(agent, "research", status=initial)
    original = _records(agent)[1][task]
    request = db.insert_approval("task_approval", target_type="task", target_id=original["display_id"], status=status)
    execution_state.load_execution(task, agent).save(messages=[{"role": "user", "content": "Review"}])
    if interrupted:
        assert task_progress.resume_task(task) is (status == "approved")
    elif status == "approved":
        assert execution_state.resume_checkpoint(task)["status"] == "pending"
    else:
        with pytest.raises(HTTPException) as caught:
            execution_state.resume_checkpoint(task)
        assert caught.value.status_code == 409 and "approval" in caught.value.detail.lower()
    if status == "approved":
        assert _records(agent)[1][task]["status"] == "pending"
    else:
        assert _records(agent)[1][task] == original
    assert db.get_approval(request)["status"] == status


def test_checkpoint_rechecks_tool_outcome_at_the_write_boundary(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = "developer"
    _insert_agent(agent, role="strategy-developer")
    task = _old_task(agent, "research", status="blocked")
    load = execution_state.load_execution
    load(task, agent).save(messages=[{"role": "user", "content": "Review"}])
    original = _records(agent)[1][task]

    def changed(task_id: int, agent_id: str) -> execution_state.ExecutionState:
        saved = load(task_id, agent_id)
        if not saved.checkpoint.get("inflight"):
            load(task_id, agent_id).save(inflight={"tool": "enqueue_candidate"})
        return saved

    monkeypatch.setattr(execution_state, "load_execution", changed)
    with pytest.raises(HTTPException) as caught:
        execution_state.resume_checkpoint(task)
    assert caught.value.status_code == 409
    assert _records(agent)[1][task] == original
    assert load(task, agent).checkpoint["inflight"] == {"tool": "enqueue_candidate"}


@pytest.mark.parametrize("action", ["approve", "user_complete"])
def test_sqlite_numeric_alias_does_not_bypass_task_identity(forven_db: Path, action: str) -> None:
    agent = "execution-trader"
    _insert_agent(agent, role="executor", enabled=0)
    task = _old_task(agent, "execution", status="blocked")
    # SQLite accepts this alias for an integer primary key. The control-plane
    # lookup and the eventual update must not resolve it differently.
    request = db.insert_approval("task_approval", payload={"task_id": f"{task}.0"})
    original = db.get_approval(request)
    row = _records(agent)[1][task]
    with pytest.raises(HTTPException) as caught:
        getattr(approvals, f"post_{action}_approval")(request, ApprovalDecisionBody())
    assert caught.value.status_code == 409
    assert db.get_approval(request) == original
    assert _records(agent)[1][task] == row


@pytest.mark.parametrize("decision", ["pending", "done", "reconsidered"])
def test_approval_resolution_survives_numeric_aliases_and_retries(forven_db: Path, decision: str) -> None:
    agent = "developer"
    _insert_agent(agent, role="strategy-developer")
    task = _old_task(agent, "research", status="blocked")
    execution_state.load_execution(task, agent).save(messages=[{"role": "user", "content": "Review"}])
    if decision == "pending":
        db.insert_approval("task_approval", payload={"task_id": f"{task}.0"})
    elif decision == "done":
        db.insert_approval("task_approval", payload={"task_id": task}, status="approved", decision="completed_by_user")
    else:
        db.insert_approval("task_approval", payload={"task_id": task}, status="denied")
        db.insert_approval("task_approval", payload={"task_id": task}, status="approved")
        assert execution_state.resume_checkpoint(task)["status"] == "pending"
        return
    with pytest.raises(HTTPException) as caught:
        execution_state.resume_checkpoint(task)
    assert caught.value.status_code == 409
    assert _records(agent)[1][task]["status"] == "blocked"


@pytest.fixture
def review(forven_db: Path) -> tuple[int, int]:
    _insert_agent("developer", role="strategy-developer")
    task = brain.assign_task_direct("developer", "config_change", "Inspect config", "Inspect only", source="user")
    approval, = db.list_approvals(approval_type="task_approval")
    assert approval["payload"]["task_id"] == task
    return task, approval["id"]


def _callbacks() -> list[dict]:
    with db.get_db() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM tasks WHERE type='brain_invoke'")]


@pytest.mark.parametrize("link", ["padded", "decimal", "display", "payload_display", "payload_id"])
def test_expired_task_alias_cannot_be_claimed_on_restart(forven_db: Path, link: str) -> None:
    _insert_agent("developer", role="strategy-developer")
    task = _old_task("developer", "research", status="pending")
    with db.get_db() as conn:
        conn.execute("UPDATE agent_tasks SET started_at=NULL WHERE id=?", (task,))
    before = _records("developer")
    display = before[1][task]["display_id"]
    request = db.insert_approval(
        "task_approval", target_type="task",
        target_id={"padded": f"{task:05d}", "decimal": f"{task}.0", "display": f" {display}\t"}.get(link),
        payload={"payload_display": {"task_display_id": f"\n{display} "}, "payload_id": {"task_id": f"{task}.0"}}.get(link),
        expires_at="2000-01-01",
    )
    assert approvals.expire_overdue_approvals() == 1
    db.recover_dangling_runtime_tasks()
    assert not db.claim_pending_agent_tasks("developer")
    assert _records("developer") == before
    assert db.get_approval(request)["status"] == "expired"


@pytest.mark.parametrize("target", ["strategy", "task"])
def test_legacy_task_review_holds_only_its_linked_work(forven_db: Path, target: str) -> None:
    _insert_agent("developer", role="strategy-developer")
    task, other = [_old_task("developer", "research", status="pending") for _ in range(2)]
    with db.get_db() as conn:
        conn.execute("UPDATE agent_tasks SET started_at=NULL WHERE id IN (?,?)", (task, other))
    request = db.insert_approval(
        "code_change", target_type=target, target_id=str(task if target == "task" else other),
        payload={"task_id": task} if target == "strategy" else {}, status="pending",
    )
    db.insert_approval("strategy_promotion_approval", target_id="S00001", payload={"task_id": other})
    assert db.recover_dangling_runtime_tasks()["agent_blocked"] == 1
    assert [row["id"] for row in db.claim_pending_agent_tasks("developer")] == [other]
    assert approvals.post_approve_approval(request, ApprovalDecisionBody())["task_id"] == task
    assert [row["id"] for row in db.claim_pending_agent_tasks("developer")] == [task]


@pytest.mark.parametrize("status", ["pending", "blocked"])
def test_ambiguous_display_review_cannot_select_work_by_current_status(forven_db: Path, status: str) -> None:
    _insert_agent("developer", role="strategy-developer")
    task = _old_task("developer", "research", status=status)
    old = _old_task("developer", "research", status="done")
    with db.get_db() as conn:
        conn.execute("UPDATE agent_tasks SET display_id='T11112', started_at=NULL WHERE id IN (?,?)", (task, old))
    request = db.insert_approval("task_approval", target_type="task", target_id="T11112")
    before = _records("developer")
    db.recover_dangling_runtime_tasks()
    item, = approvals.get_approvals_list(status="pending_approval")
    assert item["linked_task"] is None
    assert not db.claim_pending_agent_tasks("developer")
    with pytest.raises(HTTPException) as caught:
        approvals.post_approve_approval(request, ApprovalDecisionBody())
    assert caught.value.status_code == 409
    assert approvals.post_deny_approval(request, ApprovalDecisionBody())["status"] == "denied"
    assert _records("developer") == before


def test_boolean_task_link_does_not_block_task_one(review: tuple[int, int]) -> None:
    task, request = review
    assert task == 1
    broken = db.insert_approval("task_approval", payload={"task_id": True})
    assert approvals.post_deny_approval(broken, ApprovalDecisionBody())["status"] == "denied"
    assert approvals.post_approve_approval(request, ApprovalDecisionBody())["ok"]
    assert [row["id"] for row in db.claim_pending_agent_tasks("developer")] == [task]


@pytest.mark.parametrize("invalid", [False, 0, [], {}])
def test_malformed_display_reference_must_not_be_discarded(review: tuple[int, int], invalid: object) -> None:
    task, _ = review
    broken = db.insert_approval("task_approval", payload={"task_id": task, "task_display_id": invalid})
    decisions = {r["id"]: r for r in approvals.get_approvals_list(status="pending_approval")}
    assert decisions[broken]["linked_task"] is None
    with pytest.raises(HTTPException) as caught:
        approvals.post_approve_approval(broken, ApprovalDecisionBody())
    assert caught.value.status_code == 409 and db.get_approval(broken)["status"] == "pending_approval"


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("action", ["approve", "deny", "user_complete"])
def test_overlapping_task_reviews_wait_for_the_last_decision(
    review: tuple[int, int], reverse: bool, action: str,
) -> None:
    task, first = review
    second = db.insert_approval("task_approval", target_type="task", target_id=f"{task:05d}")
    if reverse:
        first, second = second, first
    before = _records("developer")
    with pytest.raises(HTTPException) as caught:
        approvals.post_user_complete_approval(first, ApprovalDecisionBody())
    assert caught.value.status_code == 409 and not _callbacks()
    assert approvals.post_approve_approval(first, ApprovalDecisionBody())["status"] == "approved"
    assert _records("developer") == before
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM kv WHERE key=?", (f"{db.QUEUE_REENTRY_PREFIX}{task}",)).fetchone()
    db.recover_dangling_runtime_tasks()
    assert not db.claim_pending_agent_tasks("developer")
    assert getattr(approvals, f"post_{action}_approval")(second, ApprovalDecisionBody())["ok"]
    assert _records("developer")[1][task]["status"] == {
        "approve": "pending", "deny": "failed", "user_complete": "done",
    }[action]
    assert [row["id"] for row in db.claim_pending_agent_tasks("developer")] == ([task] if action == "approve" else [])
    assert not db.claim_pending_agent_tasks("developer")
    assert len(_callbacks()) == int(action == "user_complete")


def test_older_approval_does_not_overwrite_a_newer_denial(review: tuple[int, int]) -> None:
    task, request = review
    db.insert_approval("task_approval", payload={"task_id": task}, status="denied")
    with pytest.raises(HTTPException) as caught:
        approvals.post_approve_approval(request, ApprovalDecisionBody())
    assert caught.value.status_code == 409
    assert db.get_approval(request)["status"] == "pending_approval"
    assert _records("developer")[1][task]["status"] == "blocked"
    assert not db.claim_pending_agent_tasks("developer")


@pytest.mark.parametrize("cooldown", [None, "2099-01-01"])
def test_approval_wait_does_not_consume_the_pending_lifetime(
    review: tuple[int, int], cooldown: str | None,
) -> None:
    from forven import scheduler

    task, request = review
    with db.get_db() as conn:
        conn.execute("UPDATE agent_tasks SET created_at='2020-01-01', retry_at=? WHERE id=?", (cooldown, task))
    assert approvals.post_approve_approval(request, ApprovalDecisionBody())["ok"]
    scheduler._expire_old_pending_tasks()
    with db.get_db() as conn:
        assert tuple(conn.execute(
            "SELECT status,created_at,retry_at FROM agent_tasks WHERE id=?", (task,),
        ).fetchone()) == ("pending", "2020-01-01", cooldown)
        marker = conn.execute("SELECT 1 FROM kv WHERE key=?", (f"{db.QUEUE_REENTRY_PREFIX}{task}",)).fetchone()
        assert bool(marker) is (cooldown is None)
    assert [row["id"] for row in db.claim_pending_agent_tasks("developer")] == ([] if cooldown else [task])


@pytest.mark.parametrize("alias", ["pending", "in_progress"])
def test_expired_legacy_request_keeps_an_unapproved_queue_row_on_hold(forven_db: Path, alias: str) -> None:
    _insert_agent("developer", role="strategy-developer")
    task = _old_task("developer", "research", status="pending")
    display = _records("developer")[1][task]["display_id"]
    # An older grant must not become current when a later request expires.
    db.insert_approval("task_approval", payload={"task_id": task}, status="approved")
    request = db.insert_approval(
        "task_approval", target_type="task", target_id=display, status=alias, expires_at="2001-01-01T00:00:00Z",
    )
    assert approvals.expire_overdue_approvals() == 1
    assert db.get_approval(request)["status"] == "expired"
    db.recover_dangling_runtime_tasks()
    assert not db.claim_pending_agent_tasks("developer")
    assert _records("developer")[1][task]["status"] == "pending"


@pytest.mark.parametrize("alias", ["pending", "in_progress"])
def test_legacy_deadline_neither_permits_a_retry_nor_overrides_a_newer_review(forven_db: Path, alias: str) -> None:
    _insert_agent("developer", role="strategy-developer")
    task = _old_task("developer", "research", status="blocked")
    expired = db.insert_approval(
        "task_approval", payload={"task_id": task}, status=alias, expires_at="2001-01-01T00:00:00Z",
    )
    separate = db.insert_approval("stage", target_type="strategy", status=alias, expires_at="2001-01-01T00:00:00Z")
    with pytest.raises(HTTPException) as conflict:
        approvals.post_approve_approval(expired, ApprovalDecisionBody())
    assert conflict.value.status_code == 409
    assert db.get_approval(expired)["status"] == "expired"
    assert db.get_approval(expired)["decision"] is None
    assert db.get_approval(separate)["status"] == alias
    assert _records("developer")[1][task]["status"] == "blocked"
    with db.get_db() as conn:
        assert db.task_approval_blocks_resume(conn, task, None)
    second = db.insert_approval("task_approval", payload={"task_id": task}, status=alias, expires_at="2099-01-01")
    assert approvals.expire_overdue_approvals() == 0
    assert db.get_approval(second)["status"] == alias
    assert approvals.post_approve_approval(second, ApprovalDecisionBody())["ok"]
    assert [row["id"] for row in db.claim_pending_agent_tasks("developer")] == [task]
    assert not db.claim_pending_agent_tasks("developer")


def test_retiring_owner_expires_only_the_unresolved_task_requests(review: tuple[int, int]) -> None:
    task, request = review
    display = _records("developer")[1][task]["display_id"]
    old = db.insert_approval("task_approval", target_type="task", target_id=display, status="denied")
    pending = db.insert_approval("task_approval", payload={"task_id": f"{task}.0"})
    other = db.insert_approval("stage", target_type="strategy", target_id=str(task))
    manager.delete_agent("developer")
    assert db.get_approval(request)["status"] == db.get_approval(pending)["status"] == "expired"
    assert db.get_approval(old)["status"] == "denied"
    assert db.get_approval(other)["status"] == "pending_approval"
    with pytest.raises(HTTPException) as caught:
        approvals.post_user_complete_approval(request, ApprovalDecisionBody())
    assert caught.value.status_code == 409 and not _callbacks()


@pytest.mark.parametrize("action", ["approve", "user_complete"])
@pytest.mark.parametrize("change", ["cancel", "dismiss", "remove", "disabled", "reassign", "display", "interrupted"])
def test_task_decisions_require_the_original_work_and_owner(
    review: tuple[int, int], change: str, action: str,
) -> None:
    task, request = review
    original = db.get_approval(request)
    _insert_agent("replacement", role="strategy-developer")
    if change == "interrupted":
        execution_state.load_execution(task, "developer").save(inflight={"tool": "write_file"})
    else:
        with db.get_db() as conn:
            sql = {
                "cancel": "UPDATE agent_tasks SET status='cancelled' WHERE id=?",
                "dismiss": "UPDATE agent_tasks SET dismissed_at=datetime('now') WHERE id=?",
                "remove": "DELETE FROM agent_tasks WHERE id=?",
                "disabled": "UPDATE agents SET enabled=0 WHERE id=(SELECT agent_id FROM agent_tasks WHERE id=?)",
                "reassign": "UPDATE agent_tasks SET agent_id='replacement' WHERE id=?",
                "display": "UPDATE agent_tasks SET display_id='T11111' WHERE id=?",
            }[change]
            conn.execute(sql, (task,))
    before = [_records(name) for name in ("developer", "replacement")]
    with pytest.raises(HTTPException) as caught:
        getattr(approvals, f"post_{action}_approval")(request, ApprovalDecisionBody())
    assert caught.value.status_code == 409 and db.get_approval(request) == original
    assert before == [_records(name) for name in ("developer", "replacement")]
    assert not _callbacks()


def test_callback_failure_rolls_back_both_transitions_and_retries_once(
    review: tuple[int, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    task, request = review
    original = db.get_approval(request)
    before = _records("developer")
    enqueue = approvals.create_pending_task

    def fail(*args: object, **kwargs: object) -> None:
        enqueue(*args, **kwargs)
        raise RuntimeError("interrupted after callback")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(approvals, "create_pending_task", fail)
        with pytest.raises(RuntimeError, match="interrupted"):
            approvals.post_user_complete_approval(request, ApprovalDecisionBody())
    assert not _callbacks() and db.get_approval(request) == original and _records("developer") == before

    def decide() -> int:
        try:
            result = approvals.post_user_complete_approval(request, ApprovalDecisionBody(feedback="Verified"))
        except HTTPException as exc:
            return exc.status_code
        assert result["task_id"] == task
        return 200

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(decide) for _ in range(2)]
    assert sorted(f.result() for f in attempts) == [200, 409]
    assert _records("developer")[1][task]["status"] == "done"
    assert db.get_approval(request)["decision"] == "completed_by_user"
    callback, = _callbacks()
    payload = json.loads(callback["payload"])
    assert payload["approval_id"] == request and payload["agent_task_id"] == task
    assert callback["source"] == "user" and payload["channel"] == "general"
