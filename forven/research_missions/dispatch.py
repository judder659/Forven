"""Bridge a directed comparison to one canonical task in the caller's writer.

The mission service owns experiment, budget and lease transitions. This module
owns the corresponding agent task. A comparison never enters the generic
model/tool queue, including between assignment and publication of its link.
"""

from __future__ import annotations

import json
import sqlite3

from forven import brain
from forven.db import (
    _claim_ownership_for_task,
    create_task_container,
    agent_task_is_retired,
    kv_read_scope,
    task_approval_blocks_resume,
    tool_outcome_unknown,
    unresolved_agent_call,
)
from forven.research_missions import policy
from forven.research_missions.models import Blocked
from forven.strategy_creation import creation_settings, creation_task_counts
from forven.system_mode_policy import task_source_is_claimable
from forven.system_pause import is_system_paused

AGENT = "simulation-agent"
TASK_TYPE = "research_comparison"
_ASSIGNMENTS = """
    SELECT t.*, m.initiator, a.mission_id, a.experiment_id, a.id AS attempt_id, a.dispatch_key, a.status AS attempt_status
      FROM research_attempts a JOIN research_missions m ON m.id=a.mission_id LEFT JOIN agent_tasks t
        ON a.task_id=t.id AND a.task_display_id=t.display_id AND a.role=t.agent_id
"""
_TASK_STATUS = {
    "queued": "mission_pending", "running": "mission_running", "stopping": "mission_running", "paused": "mission_paused",
    "interrupted": "blocked", "completed": "done", "cancelled": "cancelled", "failed": "failed", "blocked": "blocked",
}


class DispatchBlocked(Blocked):
    """An operator-visible admission failure without database or source content."""


def _require_writer(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise RuntimeError("Mission dispatch requires the caller's immediate transaction.")


def _admit(conn: sqlite3.Connection, *, owns_slot: bool, source: str = "user") -> None:
    _require_writer(conn)
    with kv_read_scope(connection=conn):
        if not policy.enabled():
            raise DispatchBlocked("disabled", "Directed comparisons require the enabled paper profile.")
        if is_system_paused() or not task_source_is_claimable(source):
            raise DispatchBlocked("stopped", "The operator stopped work. Review the system controls.")
        enabled = conn.execute("SELECT 1 FROM agents WHERE id=? AND enabled=1", (AGENT,)).fetchone()
        if not enabled or agent_task_is_retired(conn, AGENT, TASK_TYPE):
            raise DispatchBlocked("agent_disabled", "Enable the Simulation Agent before starting this comparison.")
        try:
            limit = creation_settings()["max_in_flight"]
        except (ValueError, TypeError, KeyError) as exc:
            raise DispatchBlocked("settings", "Research capacity is unavailable. Review research settings.") from exc
        used = creation_task_counts(connection=conn)["in_flight"]
        if used - int(owns_slot) >= limit:
            raise DispatchBlocked("capacity", "All research slots are in use. Wait for a task to finish.")


def admit(conn: sqlite3.Connection) -> None:
    """Check a new slot under the same writer used by automatic generation."""
    _admit(conn, owns_slot=False)


def _payload(mission_id: str, experiment_id: str, attempt_id: str, dispatch_key: str) -> dict[str, str]:
    return {
        "origin_mode": "directed_mission",
        "mission_id": mission_id,
        "experiment_id": experiment_id,
        "attempt_id": attempt_id,
        "dispatch_key": dispatch_key,
    }


def _verify(row: sqlite3.Row | None, expected: dict[str, str], source: str = "user") -> None:
    try:
        payload = json.loads(row["input_data"]) if row else None
    except (TypeError, ValueError):
        payload = None
    if (not row or row["type"] != TASK_TYPE or row["agent_id"] != AGENT or row["source"] != source
            or row["assigned_by"] != "brain" or row["strategy_id"] is not None
            or not row["display_id"] or payload != expected):
        raise DispatchBlocked("task_mismatch", "The comparison task or its assignment changed. Review the mission.")


def _verify_assignment(row: sqlite3.Row | None) -> sqlite3.Row:
    if not row or row["id"] is None:
        raise DispatchBlocked("task_missing", "The original comparison task is unavailable. Review the mission.")
    _verify(row, _payload(row["mission_id"], row["experiment_id"], row["attempt_id"], row["dispatch_key"]),
            "user" if row["initiator"] == "operator" else "system")
    return row


def _linked(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row:
    _require_writer(conn)
    return _verify_assignment(conn.execute(_ASSIGNMENTS + " WHERE a.task_id=?", (task_id,)).fetchone())


def _outstanding(conn: sqlite3.Connection, task_id: int, reservation_id: str | None) -> bool:
    if reservation_id is None:
        return unresolved_agent_call(conn, task_id)
    # Only a single, proven unsent allocation may be excluded at the final
    # pre-send check. All dispatched, disputed or other pending calls still hold.
    return bool(conn.execute(
        """SELECT 1 FROM agent_call_reservations c WHERE c.task_id=? AND c.state NOT IN ('settled','released')
           AND NOT EXISTS (
               SELECT 1 FROM research_reservations r WHERE r.id=c.id AND r.id=? AND r.task_id=c.task_id
               AND r.state='reserved' AND r.dispatched_at IS NULL AND r.provider_receipt_json IS NULL
               AND c.state='pending'
           ) LIMIT 1""", (task_id, reservation_id),
    ).fetchone())


def _check_task(
    conn: sqlite3.Connection, row: sqlite3.Row, expected_status: str, reservation_id: str | None = None,
) -> None:
    task_id = row["id"]
    if (row["status"] != expected_status or row["dismissed_at"] or row["retry_at"]
            or (expected_status != "pending" and _TASK_STATUS.get(row["attempt_status"]) != expected_status)):
        raise DispatchBlocked("task_state", "The comparison task is no longer available for this action.")
    if task_approval_blocks_resume(conn, task_id, row["display_id"]):
        raise DispatchBlocked("approval", "Review the outstanding decision for the comparison task.")
    if tool_outcome_unknown(conn, task_id) or _outstanding(conn, task_id, reservation_id):
        raise DispatchBlocked("reconciliation", "Reconcile the previous provider or tool outcome before continuing.")
    _, error = _claim_ownership_for_task(conn, AGENT, row)
    if error:
        raise DispatchBlocked("ownership", "The comparison task owner changed. Review the mission.")


def _verified_result(row: sqlite3.Row, output: object) -> None:
    if (not isinstance(output, dict) or output.get("verified") is not True
            or output.get("mission_id") != row["mission_id"] or output.get("experiment_id") != row["experiment_id"]):
        raise DispatchBlocked("receipt", "Verify the paired comparison before completing the task.")


def check_history(conn: sqlite3.Connection, mission_id: str, *, reservation_id: str | None = None) -> None:
    """A retry, replacement lease or handoff inherits every earlier hold.

    Start from attempts, including those whose original task disappeared.
    Keep the caller's snapshot for task, approval, checkpoint and call reads.
    """
    for row in conn.execute(_ASSIGNMENTS + " WHERE a.mission_id=? ORDER BY a.rowid", (mission_id,)):
        _verify_assignment(row)
        _check_task(conn, row, _TASK_STATUS.get(row["attempt_status"], ""), reservation_id)
        if row["attempt_status"] == "completed":
            try:
                result = json.loads(row["output_data"])
            except (TypeError, ValueError):
                result = None
            _verified_result(row, result)


def enqueue(
    conn: sqlite3.Connection, *, mission_id: str, experiment_id: str, attempt_id: str, dispatch_key: str, now: str,
) -> int:
    """Assign by the normal Brain checks. The caller writes the link before commit."""
    _require_writer(conn)
    expected = _payload(mission_id, experiment_id, attempt_id, dispatch_key)
    initiator = conn.execute("SELECT initiator FROM research_missions WHERE id=?", (mission_id,)).fetchone()
    if not initiator:
        raise DispatchBlocked("task_missing", "The comparison mission is unavailable.")
    source = "user" if initiator[0] == "operator" else "system"
    if source == "system":
        from forven.research_missions.mandates import authorize
        authorize(conn, mission_id, assigning=True)
    prior = conn.execute("SELECT task_id FROM research_attempts WHERE dispatch_key=?", (dispatch_key,)).fetchone()
    if prior:
        _verify(_linked(conn, prior["task_id"]), expected, source)
        return int(prior["task_id"])
    _admit(conn, owns_slot=False, source=source)
    # Even a caller that catches a classified block to persist its reason must
    # never commit an unrelated dedupe match or an ordinary pending task.
    conn.execute("SAVEPOINT comparison_assignment")
    try:
        last_id = conn.execute("SELECT COALESCE(MAX(id),0) FROM agent_tasks").fetchone()[0]
        try:
            details = dict(agent_id=AGENT, task_type=TASK_TYPE, source=source, priority=5,
                           title=f"Run the declared comparison ({attempt_id})",
                           description="Run the frozen paired comparison through Missions.", input_data=expected)
            if source == "user":
                task_id = brain.assign_task_direct(**details, connection=conn)
            else:
                # The directed Brain entry point is intentionally user-only. This
                # grant-bound path cannot take a strategy, tools or general task.
                if TASK_TYPE in brain._approval_required_task_types():
                    raise ValueError("A separate approval is required.")
                task_id, _ = create_task_container(conn, **details)
        except ValueError as exc:
            raise DispatchBlocked("assignment", "Task policy prevented the comparison assignment.") from exc
        if task_id <= last_id:
            raise DispatchBlocked("deduplicated", "Another task matched this assignment. Review the mission.")
        row = conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        _verify(row, expected, source)
        _check_task(conn, row, "pending")
        conn.execute("UPDATE agent_tasks SET status='mission_pending',created_at=? WHERE id=?", (now, task_id))
    except BaseException:
        conn.execute("ROLLBACK TO comparison_assignment")
        raise
    finally:
        conn.execute("RELEASE comparison_assignment")
    return task_id


def _live(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row:
    row = _linked(conn, task_id)
    if row["initiator"] != "operator":
        from forven.research_missions.mandates import authorize
        authorize(conn, row["mission_id"], task_id=task_id)
    return row


def claim(conn: sqlite3.Connection, task_id: int, now: str) -> None:
    """Move the linked pending task into the worker's lease transaction."""
    row = _live(conn, task_id)
    _check_task(conn, row, "mission_pending")
    _admit(conn, owns_slot=True, source=row["source"])
    conn.execute("UPDATE agent_tasks SET status='mission_running',started_at=? WHERE id=?", (now, task_id))


def require_active(conn: sqlite3.Connection, task_id: int, *, reservation_id: str | None = None) -> None:
    """Recheck assignment and policy together with the caller's lease fence."""
    row = _live(conn, task_id)
    _check_task(conn, row, "mission_running", reservation_id)
    _admit(conn, owns_slot=True, source=row["source"])


def resume(conn: sqlite3.Connection, task_id: int) -> None:
    """An unclaimed paused comparison retains its task identity."""
    row = _live(conn, task_id)
    _check_task(conn, row, "mission_paused")
    _admit(conn, owns_slot=False, source=row["source"])
    conn.execute("UPDATE agent_tasks SET status='mission_pending',started_at=NULL,error=NULL WHERE id=?", (task_id,))


def finish(
    conn: sqlite3.Connection, task_id: int, *, status: str, now: str, reason: str | None = None,
    output: dict | None = None,
) -> None:
    """Release or retain ownership without resurrecting a terminal task."""
    row = _linked(conn, task_id)
    allowed = {
        "mission_running": {"mission_pending", "mission_paused", "done", "blocked", "failed", "cancelled"},
        "mission_pending": {"mission_paused", "blocked", "failed", "cancelled"},
        "mission_paused": {"blocked", "failed", "cancelled"},
    }
    if status not in allowed.get(row["status"], set()):
        raise DispatchBlocked("task_state", "The comparison task is no longer available for this action.")
    if status == "done":
        _live(conn, task_id)
        _check_task(conn, row, "mission_running")
        _verified_result(row, output)
    if status in {"mission_paused", "cancelled"}:
        # Operator explanations belong only in the protected mission history.
        reason = "Comparison paused." if status == "mission_paused" else "Comparison cancelled."
    terminal = status not in {"mission_pending", "mission_paused"}
    conn.execute(
        """UPDATE agent_tasks SET status=?,error=?,completed_at=?,started_at=?,retry_at=NULL,output_data=?
           WHERE id=?""",
        (status, reason, now if terminal else None, row["started_at"] if terminal else None,
         json.dumps(output, allow_nan=False) if output is not None else None, task_id),
    )
