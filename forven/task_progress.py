"""Task checkpointing for resumable long-running agent tasks.

Some agent tasks (large backtest sweeps, multi-symbol research passes,
strategy creation) can run for many minutes. If the user closes the Tauri
window mid-task — or the app crashes — we don't want to start over from
scratch on the next open.

Pattern:
    1. The agent code calls ``checkpoint(task_id, key, payload)`` periodically
       to persist progress under a stable key (e.g. ``"symbols_processed"``).
    2. On retry, the agent calls ``read_checkpoint(task_id, key)`` first to
       resume from the most recent payload.
    3. The graceful-shutdown hook (T09) flips status from ``running`` →
       ``interrupted`` for any tasks that were live when the process exited.
    4. ``list_resumable_tasks()`` exposes those interrupted tasks to the UI
       and to the doctor CLI so they can be re-queued.

Stored in the ``task_checkpoints`` table (added in T01 schema migration).
Payload is JSON — don't put large blobs in here, store filesystem refs.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from forven.db import (
    UNRESOLVED_AGENT_CALL_SQL,
    agent_task_is_mission, agent_task_is_retired, get_db, get_db_immediate, preserve_legacy_charge,
    record_queue_reentry, task_approval_blocks_resume, tool_outcome_unknown, unresolved_agent_call,
)

log = logging.getLogger("forven.task_progress")

INTERRUPTED_STATUS = "interrupted"
NOT_INTERRUPTED = "task not found or not interrupted"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def checkpoint(task_id: int, key: str, payload: Any) -> None:
    """Persist a checkpoint under ``(task_id, key)``. UPSERTs on conflict.

    ``payload`` is anything ``json.dumps`` can serialize. Updates ``updated_at``
    on every write so the UI can show "last progress N seconds ago".
    """
    if not isinstance(task_id, int) or task_id <= 0:
        raise ValueError(f"invalid task_id: {task_id!r}")
    if not isinstance(key, str) or not key.strip():
        raise ValueError("checkpoint key must be a non-empty string")
    serialized = json.dumps(payload, default=str)
    now = _now_iso()
    with get_db() as conn:
        conn.execute(
            """INSERT INTO task_checkpoints (task_id, checkpoint_key, payload_json, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(task_id, checkpoint_key) DO UPDATE SET
                 payload_json = excluded.payload_json,
                 updated_at = excluded.updated_at""",
            (task_id, key, serialized, now, now),
        )


def read_checkpoint(task_id: int, key: str) -> Any | None:
    """Return the payload for ``(task_id, key)``, or ``None`` if absent."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT payload_json FROM task_checkpoints WHERE task_id = ? AND checkpoint_key = ?",
            (task_id, key),
        ).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row["payload_json"])
    except Exception as exc:
        log.warning("Failed to deserialize checkpoint task=%s key=%s: %s", task_id, key, exc)
        return None


def list_checkpoints(task_id: int) -> list[dict]:
    """All checkpoints for a task, newest-updated first."""
    with get_db() as conn:
        rows = conn.execute(
            """SELECT checkpoint_key, payload_json, created_at, updated_at
               FROM task_checkpoints
               WHERE task_id = ?
               ORDER BY updated_at DESC""",
            (task_id,),
        ).fetchall()
    out: list[dict] = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except Exception:
            payload = None
        out.append({
            "key": row["checkpoint_key"],
            "payload": payload,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        })
    return out


def clear_checkpoints(task_id: int) -> int:
    """Delete all checkpoints for a task. Returns rows removed."""
    with get_db() as conn:
        cursor = conn.execute(
            "DELETE FROM task_checkpoints WHERE task_id = ?", (task_id,)
        )
        return int(cursor.rowcount or 0)


def mark_interrupted(task_ids: list[int] | None = None) -> int:
    """Flip running tasks to ``status = 'interrupted'``.

    Used by the graceful-shutdown hook (T09): tasks that were live when
    the process exited are not "failed" — they're recoverable. Returns
    the count of rows updated.

    If ``task_ids`` is None, marks ALL ``status='running'`` rows.
    """
    completed_at = _now_iso()
    with get_db() as conn:
        if task_ids is None:
            cursor = conn.execute(
                "UPDATE agent_tasks SET status = ?, completed_at = ? "
                "WHERE status = 'running'",
                (INTERRUPTED_STATUS, completed_at),
            )
        else:
            if not task_ids:
                return 0
            placeholders = ",".join("?" for _ in task_ids)
            cursor = conn.execute(
                f"UPDATE agent_tasks SET status = ?, completed_at = ? "
                f"WHERE status = 'running' AND id IN ({placeholders})",
                (INTERRUPTED_STATUS, completed_at, *task_ids),
            )
        count = int(cursor.rowcount or 0)
    if count:
        log.warning("Marked %d agent task(s) as interrupted (recoverable)", count)
    return count


def list_resumable_tasks(*, include_payload: bool = True) -> list[dict]:
    """Read task counts and the newest checkpoint together.

    The UI needs the checkpoint name and time only. Omit the payload at the
    SQL boundary so a task's working context never enters the HTTP response.
    Existing local callers still receive the saved payload by default.
    """
    payload = "c.payload_json" if include_payload else "NULL"
    with get_db() as conn:
        rows = conn.execute(
            f"""SELECT t.id, t.display_id, t.agent_id, t.type, t.title, t.started_at,
                       t.completed_at AS interrupted_at, c.checkpoint_key, c.created_at, c.updated_at,
                       {payload} AS payload, k.updated_at AS worker_updated,
                       CASE WHEN json_valid(k.value) THEN
                           json_type(k.value,'$.messages')='array' AND json_array_length(k.value,'$.messages')>0
                       END AS worker_progress,
                       EXISTS(SELECT 1 FROM agent_call_reservations r
                              WHERE r.task_id=t.id AND r.state IN ('pending','unverified')) AS review_receipt,
                       EXISTS(SELECT 1 FROM agent_call_reservations
                              WHERE task_id=t.id AND {UNRESOLVED_AGENT_CALL_SQL}) AS provider_receipt_hold,
                       (SELECT COUNT(*) FROM task_checkpoints WHERE task_id = t.id) AS checkpoint_count
                  FROM agent_tasks t
                  LEFT JOIN kv k ON k.key='agent_checkpoint:' || t.id
                  LEFT JOIN task_checkpoints c ON c.id = (
                      SELECT cp.id FROM task_checkpoints cp WHERE cp.task_id = t.id
                      ORDER BY cp.updated_at DESC, cp.id DESC LIMIT 1
                  )
                 WHERE t.status = ? AND t.dismissed_at IS NULL
                 ORDER BY t.completed_at DESC, t.id DESC""",
            (INTERRUPTED_STATUS,),
        ).fetchall()
    out: list[dict] = []
    for row in rows:
        latest = None
        if row["checkpoint_key"] is not None:
            saved = None
            if row["payload"] is not None:
                try:
                    saved = json.loads(row["payload"])
                except (TypeError, ValueError, RecursionError):
                    pass
            latest = {
                "key": row["checkpoint_key"],
                "payload": saved,
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        # The runner stores its conversation separately. Project only its
        # presence and timestamp, even when a local caller asks for payloads.
        worker_progress = bool(row["worker_progress"])
        if worker_progress and (not latest or (row["worker_updated"] or "") >= latest["updated_at"]):
            latest = {
                "key": "agent_checkpoint", "payload": None,
                "created_at": row["worker_updated"], "updated_at": row["worker_updated"],
            }
        out.append({
            "id": int(row["id"]),
            "display_id": row["display_id"],
            "agent_id": row["agent_id"],
            "type": row["type"],
            "title": row["title"],
            "started_at": row["started_at"],
            "interrupted_at": row["interrupted_at"],
            "latest_checkpoint": latest,
            "checkpoint_count": row["checkpoint_count"] + int(worker_progress),
            "review_receipt": bool(row["review_receipt"]),
            "provider_receipt_hold": bool(row["provider_receipt_hold"]),
        })
    return out


def resume_interrupted_task(task_id: int) -> str | None:
    """Atomically queue the task or explain why it remains interrupted."""
    with get_db_immediate() as conn:
        task = conn.execute(
            "SELECT agent_id,type,display_id,dismissed_at FROM agent_tasks WHERE id=? AND status=?",
            (task_id, INTERRUPTED_STATUS),
        ).fetchone()
        if not task:
            return NOT_INTERRUPTED
        if task["dismissed_at"] or agent_task_is_retired(conn, task["agent_id"], task["type"]):
            return "This task was dismissed or retired."
        if agent_task_is_mission(conn, task_id):
            return "Review this task in Missions."
        if task_approval_blocks_resume(conn, task_id, task["display_id"]):
            return "Review the task approval before resuming."
        if unresolved_agent_call(conn, task_id):
            return "Reconcile the outstanding provider receipt before resuming."
        if tool_outcome_unknown(conn, task_id):
            return "Review the interrupted tool's outcome before resuming."
        preserve_legacy_charge(conn, task_id)
        conn.execute(
            "UPDATE agent_tasks SET status='pending', started_at=NULL, completed_at=NULL, error=NULL, retry_at=NULL "
            "WHERE id = ? AND status = ?",
            (task_id, INTERRUPTED_STATUS),
        )
        record_queue_reentry(conn, task_id)
        return None


def resume_task(task_id: int) -> bool:
    """Return True only when this call has queued the interrupted task."""
    return resume_interrupted_task(task_id) is None


__all__ = [
    "INTERRUPTED_STATUS",
    "NOT_INTERRUPTED",
    "checkpoint",
    "read_checkpoint",
    "list_checkpoints",
    "clear_checkpoints",
    "mark_interrupted",
    "list_resumable_tasks",
    "resume_interrupted_task",
    "resume_task",
]
