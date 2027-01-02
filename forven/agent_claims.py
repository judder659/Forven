"""Fence agent task mutations by the queue claim that started the work."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import sqlite3

from forven.agent_context import (
    AgentDisabled as AgentDisabled,
    AgentPaused as AgentPaused,
    CallbackExpired as CallbackExpired,
    Claim as Claim,
    ClaimLost as ClaimLost,
    current_claim as current_claim,
    current_tool as current_tool,
)
from forven.roster import is_experiment_review
from forven.db import agent_checkpoint_key, agent_enabled, agent_task_is_mission, kv_read_scope, preserve_legacy_charge


def release_paused_claim(claim: Claim, reason: AgentPaused) -> None:
    """Preserve a paused queue item and its evidence without touching a later owner."""
    from forven.db import get_db_immediate, tool_outcome_unknown, unresolved_agent_call
    from forven.system_mode_policy import is_manual_mode

    with get_db_immediate() as conn, kv_read_scope(connection=conn):
        if claim.task_id > 0 and agent_task_is_mission(conn, claim.task_id):
            return
        pending = unresolved_agent_call(conn, claim.task_id) or tool_outcome_unknown(conn, claim.task_id)
        status = "blocked" if pending else "pending"
        # The operator can resume before we acquire this writer. Never leave
        # an item frozen after that transition or freeze an operator request.
        freeze = not pending and is_manual_mode()
        detail = str(reason)
        if pending:
            detail += " Review the interrupted tool or provider request before resuming."
        if claim.task_id < 0:
            conn.execute(
                "UPDATE tasks SET status=CASE WHEN ? AND COALESCE(source,'system')<>'user' "
                "THEN 'paused_manual' ELSE ? END,error=?,claimed_at=NULL WHERE id=? AND type='brain_invoke' "
                "AND status='running' AND claimed_at=? AND dismissed_at IS NULL",
                (freeze, status, detail, -claim.task_id, claim.started_at),
            )
        else:
            conn.execute(
                "UPDATE agent_tasks SET status=CASE WHEN ? AND COALESCE(source,'system')<>'user' "
                "THEN 'paused_manual' ELSE ? END,error=?,started_at=NULL WHERE id=? AND agent_id=? "
                "AND status='running' AND started_at=? AND dismissed_at IS NULL",
                (freeze, status, detail, claim.task_id, claim.agent_id, claim.started_at),
            )


def callback_target(payload: dict) -> tuple[int, str] | None:
    """An explicit callback ID must never fall back to a title or the latest work."""
    if str(payload.get("source") or "").strip() not in {"agent_callback", "user_action"}:
        return None
    if "agent_task_id" not in payload and "task_id" not in payload:
        return None
    raw = str(payload.get("agent_task_id", payload.get("task_id"))).strip()
    task_id = int(raw) if raw.isdecimal() and len(raw) <= 19 else 0
    if task_id > 2**63 - 1 or str(payload.get("task_id", raw)).strip() != raw:
        task_id = 0
    return task_id, str(payload.get("agent_id") or "").strip()


def completed_callback_task(
    conn: sqlite3.Connection, target: tuple[int, str], *, include_output: bool = False,
) -> sqlite3.Row | None:
    """The Brain can review completed work without enabling or running its author."""
    task_id, owner = target
    if not task_id or agent_task_is_mission(conn, task_id):
        return None
    fields = "t.id,t.agent_id,t.title,t.output_data" if include_output else "t.id,t.agent_id"
    return conn.execute(
        f"SELECT {fields} FROM agent_tasks t JOIN agents a ON a.id=t.agent_id "
        "WHERE t.id=? AND t.status='done' AND t.dismissed_at IS NULL "
        "AND (?='' OR t.agent_id=?)",
        (task_id, owner, owner),
    ).fetchone()


def brain_claim(task: dict, payload: dict) -> Claim | None:
    """Queue claims use the persisted timestamp and the Brain task ID namespace."""
    if not task.get("claimed_at"):
        return None
    return Claim(-int(task["id"]), "brain", task["claimed_at"], callback=callback_target(payload))


def finish_brain_task(
    conn: sqlite3.Connection, task: dict, *, result: dict | None = None,
    status: str = "done", error: str | None = None,
) -> bool:
    """A late provider receipt remains valid even after this worker loses its claim."""
    import json

    if status == "done":
        require_claim(conn, -int(task["id"]))
    changed = conn.execute(
        "UPDATE tasks SET status=?,completed_at=?,result=?,error=? WHERE id=? AND type='brain_invoke' "
        "AND status='running' AND claimed_at IS ? AND dismissed_at IS NULL",
        (status, datetime.now(timezone.utc).isoformat(), json.dumps(result) if result is not None else None,
         error, task["id"], task.get("claimed_at")),
    ).rowcount == 1
    if changed and status == "done":
        conn.execute("DELETE FROM kv WHERE key=?", (agent_checkpoint_key(-int(task["id"])),))
    return changed


def start_claim(conn: sqlite3.Connection, agent_id: str, task: dict, *, pending_handoff: bool) -> Claim:
    """Consume one queue timestamp, replacing it with the worker's execution timestamp.

    A second worker holding the same queue row cannot consume it again. Direct
    single-task runners can still take a pending task, never a newer execution.
    """
    task_id = int(task["id"])
    if is_experiment_review(agent_id, task.get("type")) or is_experiment_review(task.get("agent_id")):
        raise ClaimLost("Experiment reviews can only run through Missions.")
    if str(task.get("type") or "").strip().lower() == "research_comparison" or agent_task_is_mission(conn, task_id):
        raise ClaimLost("Directed comparisons can only run through Missions.")
    status = str(task.get("status") or "pending")
    if status not in {"pending", "running"} and not (status == "blocked" and pending_handoff):
        raise ClaimLost("Task is no longer runnable.")
    queued_at = task.get("started_at")
    if status == "running" and (not queued_at or task.get("_queue_claim") != queued_at):
        raise ClaimLost("A running task must be started from its original queue claim.")
    now = datetime.now(timezone.utc)
    if now.isoformat() == queued_at:
        now += timedelta(microseconds=1)
    stamp = now.isoformat()
    preserve_legacy_charge(conn, task_id)
    changed = conn.execute(
        "UPDATE agent_tasks SET status='running', started_at=? "
        "WHERE id=? AND agent_id=? AND status=? AND started_at IS ? AND dismissed_at IS NULL",
        (stamp, task_id, agent_id, status, queued_at),
    ).rowcount
    if changed != 1:
        raise ClaimLost("Task ownership changed before dispatch.")
    # An explicit single-task invocation can consume a pending row directly.
    # The headless and Discord queues always supply a running claim.
    return Claim(task_id, agent_id, stamp, queued=status == "running")


def require_claim(conn: sqlite3.Connection, task_id: int, *, dispatch: bool = False) -> None:
    """Check inside the same short writer transaction as the protected mutation."""
    claim = current_claim.get()
    if task_id > 0 and agent_task_is_mission(conn, task_id):
        raise ClaimLost("Directed comparisons can only run through Missions.")
    if claim is None:
        return
    if not agent_enabled(conn, claim.agent_id):
        raise AgentDisabled(f"{claim.agent_id} is disabled.")
    if claim.task_id != task_id:
        raise ClaimLost("The active claim belongs to a different task.")
    if task_id < 0:
        row = conn.execute(
            "SELECT source FROM tasks WHERE id=? AND type='brain_invoke' AND status='running' "
            "AND claimed_at=? AND dismissed_at IS NULL",
            (-task_id, claim.started_at),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT source FROM agent_tasks WHERE id=? AND agent_id=? AND status='running' "
            "AND started_at=? AND dismissed_at IS NULL",
            (task_id, claim.agent_id, claim.started_at),
        ).fetchone()
    if not row:
        raise ClaimLost("Task ownership changed while the worker was running.")
    if claim.callback and not completed_callback_task(conn, claim.callback):
        raise CallbackExpired("The original completed task or its owner is no longer available for review.")
    # Manual mode stops the next dispatch. Receipts and checkpoints for work
    # already issued must still land, including when the mode changes mid-call.
    if dispatch and claim.queued and row["source"] != "user":
        from forven.system_mode_policy import is_manual_mode

        with kv_read_scope(connection=conn):
            if is_manual_mode():
                raise AgentPaused("Manual mode paused autonomous work.")
