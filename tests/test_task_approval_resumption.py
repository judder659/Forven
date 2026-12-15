"""Approval and checkpoint controls do not restore historical execution."""
from __future__ import annotations

from pathlib import Path

from fastapi import HTTPException
import pytest

from forven import db
from forven.agents import execution_state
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
