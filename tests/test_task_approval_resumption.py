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
