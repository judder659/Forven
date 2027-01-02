"""Legacy task numbers must keep identifying the same work across an upgrade."""

import sqlite3
from pathlib import Path

from fastapi import HTTPException
import pytest

from forven import db
from forven.api_domains import tasks as tasks_domain
from forven.control_plane import approvals
from forven.control_plane.models import ApprovalDecisionBody
from tests.test_retired_agent_history import _insert_agent, _records
from tests.test_worker_recovery_identity import _old_task


def _legacy_task(display: str | None, status: str = "pending") -> int:
    task = _old_task("developer", "research", status=status)
    with db.get_db() as conn:
        conn.execute(
            """UPDATE agent_tasks SET display_id=?, started_at=CASE WHEN status='pending' THEN NULL ELSE started_at END
               WHERE id=?""",
            (display, task),
        )
    return task


@pytest.mark.parametrize("reference", ["target", "payload", "both"])
def test_display_counter_lag_preserves_the_original_approval(
    forven_db: Path, reference: str,
) -> None:
    _insert_agent("developer", role="strategy-developer")
    # A task inserted without incrementing the old T counter left the next
    # worker holding the previous row's future canonical number.
    archived = _legacy_task(None, "done")
    old = db.format_prefixed_id("T", archived)
    task = _legacy_task(old)
    new = db.format_prefixed_id("T", task)
    payload = {"agent_id": "developer", "note": "Original scope"}
    if reference != "target":
        payload["task_display_id"] = old
    if reference == "both":
        payload["task_id"] = str(task)
    request = db.insert_approval(
        "task_approval", target_type="task", target_id=None if reference == "payload" else old,
        payload=payload, reason="Review before dispatch",
    )
    before = db.get_approval(request)
    original = _records("developer")[1][archived]
    db.init_runtime_db()
    migrated = db.get_approval(request)
    assert migrated["target_id"] == (None if reference == "payload" else new)
    assert migrated["payload"].get("task_display_id") == (None if reference == "target" else new)
    assert migrated["payload"]["_legacy_task_link"] == {
        "target_id": before["target_id"], "task_display_id": payload.get("task_display_id"),
    }
    assert migrated["payload"]["note"] == "Original scope"
    assert {**before, "target_id": migrated["target_id"], "payload": migrated["payload"]} == migrated
    db.init_runtime_db()
    assert db.get_approval(request) == migrated
    db.recover_dangling_runtime_tasks()
    item, = approvals.get_approvals_list(status="pending_approval")
    assert item["linked_task"]["id"] == task
    assert _records("developer")[1][archived] == {**original, "display_id": old}
    assert not db.claim_pending_agent_tasks("developer")
    assert approvals.post_approve_approval(request, ApprovalDecisionBody())["task_id"] == task
    assert [row["id"] for row in db.claim_pending_agent_tasks("developer")] == [task]


def test_ambiguous_labels_and_collision_chain_are_preserved(forven_db: Path) -> None:
    _insert_agent("developer", role="strategy-developer")
    first = _legacy_task("T00004")
    second = _legacy_task("T00004")
    third = _legacy_task("T00001", "done")
    fourth = _legacy_task("T00003", "done")
    other = _legacy_task("T99555", "done")
    request = db.insert_approval("task_approval", target_type="task", target_id="T00004")
    original = db.get_approval(request)
    before = _records("developer")[1]
    for _ in range(2):
        db.init_runtime_db()
        db.recover_dangling_runtime_tasks()
        tasks = _records("developer")[1]
        assert all(tasks[i] == before[i] for i in (first, second, third, fourth))
        assert tasks[other]["display_id"] == db.format_prefixed_id("T", other)
        assert db.get_approval(request) == original
        assert not db.claim_pending_agent_tasks("developer")


def test_renumbering_does_not_revive_a_missing_approval_target(forven_db: Path) -> None:
    _insert_agent("developer", role="strategy-developer")
    _legacy_task("T00002", "done")
    _legacy_task("T00003", "done")
    _legacy_task(None, "done")
    request = db.insert_approval("task_approval", payload={"task_display_id": "T00001"})
    before = _records("developer")[1]
    db.init_runtime_db()
    db.init_runtime_db()
    assert _records("developer")[1] == before
    item, = approvals.get_approvals_list(status="pending_approval")
    assert item["id"] == request and item["linked_task"] is None


def test_conflicting_refs_do_not_become_a_match_after_renumbering(forven_db: Path) -> None:
    _insert_agent("developer", role="strategy-developer")
    _legacy_task("T00002")
    second = _legacy_task("T00001")
    request = db.insert_approval(
        "task_approval", target_type="task", target_id="T00002", payload={"task_id": second},
    )
    before = _records("developer")[1]
    db.init_runtime_db()
    db.recover_dangling_runtime_tasks()
    assert _records("developer")[1] == before
    item, = approvals.get_approvals_list(status="pending_approval")
    assert item["id"] == request and item["linked_task"] is None
    assert not db.claim_pending_agent_tasks("developer")


def test_closed_reviews_keep_their_decision_and_original_task(forven_db: Path) -> None:
    _insert_agent("developer", role="strategy-developer")
    first = _legacy_task("T00002", "done")
    second = _legacy_task("T00001")
    request = db.insert_approval(
        "task_approval", target_type="task", target_id="T00001", status="denied",
        decision="denied", actor="operator", feedback="Do not repeat",
    )
    original = db.get_approval(request)
    db.init_runtime_db()
    db.init_runtime_db()
    after = db.get_approval(request)
    assert {**original, "target_id": "T00002", "payload": after["payload"]} == after
    with db.get_db() as conn:
        assert db.task_approval_blocks_resume(conn, second, "T00002")
        assert not db.task_approval_blocks_resume(conn, first, "T00001")
    assert not db.claim_pending_agent_tasks("developer")


def test_failed_task_rename_rolls_back_references_and_can_retry(forven_db: Path) -> None:
    _insert_agent("developer", role="strategy-developer")
    task = _legacy_task("T00042")
    numeric = str(task).zfill(6)
    request = db.insert_approval(
        "task_approval", target_type="task", target_id=numeric, payload={"task_display_id": "T00042"},
    )
    before = db.get_approval(request)
    with db.get_db() as conn:
        conn.execute(
            """CREATE TRIGGER interrupt_rename BEFORE UPDATE OF display_id ON agent_tasks
               BEGIN SELECT RAISE(ABORT, 'interrupted task rename'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError, match="interrupted task rename"):
        db.init_runtime_db()
    assert db.get_approval(request) == before
    assert _records("developer")[1][task]["display_id"] == "T00042"
    with db.get_db() as conn:
        conn.execute("DROP TRIGGER interrupt_rename")
    db.init_runtime_db()
    after = db.get_approval(request)
    assert after["target_id"] == numeric
    assert after["payload"]["task_display_id"] == db.format_prefixed_id("T", task)


def test_task_rename_cannot_redirect_an_unrelated_reviews_audit_link(forven_db: Path) -> None:
    _insert_agent("developer", role="strategy-developer")
    _legacy_task(None, "done")
    task = _legacy_task("T00001", "done")
    request = db.insert_approval(
        "stage", target_type="strategy", target_id="S00001", payload={"task_display_id": "T00001"},
    )
    before = db.get_approval(request)
    db.init_runtime_db()
    assert db.get_approval(request) == before
    item, = approvals.get_approvals_list(status="pending_approval")
    assert item["linked_task"]["id"] == task


@pytest.mark.parametrize("evidence", ["message", "tool", "origin"])
def test_renumbering_does_not_transfer_legacy_audit_history(forven_db: Path, evidence: str) -> None:
    _insert_agent("developer", role="strategy-developer")
    _legacy_task(None, "done")
    task = _legacy_task("T00001")
    if evidence == "message":
        db.append_task_message("T00001", "developer", 1, "user", content="Original task")
    elif evidence == "tool":
        db.log_tool_call("T00001", "developer", "read_history", {}, "Original task", 1)
    else:
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO strategies(id,name,type,symbol,timeframe,origin_task_id)
                   VALUES ('S00999','Audit','research','BTC/USDT','1h','T00001')"""
            )
    request = db.insert_approval("task_approval", target_type="task", target_id="T00001")
    for _ in range(2):
        db.init_runtime_db()
        db.recover_dangling_runtime_tasks()
        audit = tasks_domain.get_task_container_audit("T00001")
        assert audit["task"]["id"] == task
        if evidence == "message":
            assert audit["transcript"][0]["content"] == "Original task"
        elif evidence == "tool":
            assert audit["tool_calls"][0]["output_summary"] == "Original task"
        item, = approvals.get_approvals_list(status="pending_approval")
        assert item["linked_task"]["id"] == task
        assert not db.claim_pending_agent_tasks("developer")
    assert approvals.post_approve_approval(request, ApprovalDecisionBody())["task_id"] == task
    assert [row["id"] for row in db.claim_pending_agent_tasks("developer")] == [task]


def test_ambiguous_history_does_not_show_a_different_task_in_the_approval_detail(forven_db: Path) -> None:
    _insert_agent("developer", role="strategy-developer")
    _legacy_task("T00001", "done")
    task = _legacy_task("T00001", "blocked")
    db.append_task_message("T00001", "developer", 1, "user", content="Unknown owner")
    request = db.insert_approval("task_approval", target_type="task", target_id="T00001", payload={"task_id": task})
    db.init_runtime_db()
    for read in (tasks_domain.get_task_container_audit, tasks_domain.get_task_transcript):
        with pytest.raises(HTTPException) as caught:
            read("T00001")
        assert caught.value.status_code == 409
    context = approvals.get_approval_context(request)
    assert context["linked_task"]["id"] == task and context["linked_task_detail"] is None
    assert approvals.post_approve_approval(request, ApprovalDecisionBody())["task_id"] == task
    assert [row["id"] for row in db.claim_pending_agent_tasks("developer")] == [task]
