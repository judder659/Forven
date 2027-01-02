"""Operator-visible Brain state, bounded decision queries and cycle requests."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from forven.brain import resolve_brain_provider_model
from forven.brain_memory import get_memory_with_meta
from forven.db import (
    PENDING_APPROVAL_SQL,
    UNEXPIRED_APPROVAL_SQL,
    create_pending_task,
    get_db,
    get_db_immediate,
    log_activity,
)
from forven.redact import redact
from forven.scheduler_status import scheduler_status_failed


def _row_to_dict(row: Any) -> dict[str, Any]:
    result = dict(row)
    for key in ("message", "error", "data"):
        if isinstance(result.get(key), str):
            result[key] = redact(result[key])[0]
    return result


_NEGATION_PREFIX = re.compile(
    r"\b(?:no|not|none|zero|0|without|resolved|cleared|fixed|unblocked)\b[\w\s,-]{0,24}$"
)
_CRITICAL_RE = re.compile(r"\bcritical\b")
_BLOCKER_RE = re.compile(r"\b(?:blocked|broken|failing|failure)\b")
_WORK_LIMIT = 20
_TASK_FIELDS = (
    "id, display_id, agent_id, type, title, status, strategy_id, "
    "priority, created_at, started_at, completed_at, error"
)
_WORK = "(COALESCE(assigned_by, '') = 'brain' OR agent_id = 'brain') AND dismissed_at IS NULL"
_TASK_STATUS = "lower(COALESCE(status, ''))"
_HELD = f"{_TASK_STATUS} IN ('blocked', 'paused_manual')"
_UNFINISHED = f"{_WORK} AND {_TASK_STATUS} IN ('running', 'pending', 'blocked', 'paused_manual')"
_FAILED = f"{_WORK} AND {_TASK_STATUS} IN ('failed', 'error')"
# Use the completion and Brain status indexes before normalizing timestamps.
# The date guard accommodates both legacy UTC and offset-bearing timestamps.
_RECENT_FAILURES = f"""
    SELECT id, type, datetime(completed_at) AS failed_at
    FROM (
        SELECT id AS task_id FROM agent_tasks
        WHERE completed_at >= date(:read_at, '-2 days')
        LIMIT -1 OFFSET 0
    ) recent
    CROSS JOIN agent_tasks ON id = recent.task_id
    WHERE {_FAILED} AND datetime(completed_at) BETWEEN datetime(:read_at, '-24 hours') AND datetime(:read_at)
    UNION ALL
    SELECT id, type, datetime(created_at) AS failed_at FROM agent_tasks
    WHERE {_FAILED} AND (completed_at IS NULL OR completed_at = '')
      AND created_at >= date(:read_at, '-2 days')
      AND datetime(created_at) BETWEEN datetime(:read_at, '-24 hours') AND datetime(:read_at)
"""


def _has_unnegated_match(body: str, pattern: re.Pattern[str]) -> bool:
    for line in body.splitlines():
        lower = line.lower()
        for match in pattern.finditer(lower):
            prefix = lower[: match.start()]
            if not _NEGATION_PREFIX.search(prefix):
                return True
    return False


def _memory_flags(body: str) -> list[dict[str, str]]:
    flags: list[dict[str, str]] = []
    if _has_unnegated_match(body, _CRITICAL_RE):
        flags.append(
            {
                "kind": "memory",
                "severity": "critical",
                "title": "Working Notes mention critical issues",
                "detail": "Brain Working Notes contain an unnegated critical flag. Review before trusting autonomous runs.",
                "href": "/brain?tab=memory",
                "action_label": "Open Working Notes",
            }
        )
    if _has_unnegated_match(body, _BLOCKER_RE):
        flags.append(
            {
                "kind": "memory",
                "severity": "warning",
                "title": "Working Notes report blockers or failures",
                "detail": "Brain Working Notes mention blocked, broken, failing, or failure conditions.",
                "href": "/brain?tab=memory",
                "action_label": "Open Working Notes",
            }
        )
    return flags


def _load_brain_runtime_status(conn: Any) -> dict[str, Any]:
    agent_row = conn.execute(
        "SELECT enabled "
        "FROM agents WHERE id = 'brain' LIMIT 1"
    ).fetchone()
    enabled = bool(agent_row["enabled"]) if agent_row is not None else True
    try:
        provider, model_id = resolve_brain_provider_model()
    except (LookupError, ValueError, RuntimeError):
        provider = model_id = None

    cycle_counts = conn.execute(
        "SELECT "
        "SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending, "
        "SUM(CASE WHEN status IN ('running', 'claimed') THEN 1 ELSE 0 END) AS running "
        "FROM tasks WHERE type = 'brain_invoke'"
    ).fetchone()
    pending_cycles = int((cycle_counts["pending"] if cycle_counts else 0) or 0)
    running_cycles = int((cycle_counts["running"] if cycle_counts else 0) or 0)

    last_row = conn.execute(
        f"SELECT {_DECISION_COLUMNS} {_DECISION_FROM} ORDER BY d.created_at DESC, d.id DESC LIMIT 1"
    ).fetchone()
    last_cycle: dict[str, Any] | None = None
    if last_row is not None:
        last_cycle = {key: last_row[key] for key in (
            "id", "cycle_id", "outcome_display", "linked_task_count", "situation_summary", "created_at",
        )}

    sched_rows = conn.execute(
        "SELECT id, name, enabled, schedule_type, schedule_expr, timezone, "
        "last_run_at, next_run_at, running_since, last_status, last_error "
        "FROM scheduler_jobs "
        "WHERE CASE WHEN json_valid(payload) THEN json_extract(payload, '$.kind') END = 'brain_invoke' "
        "ORDER BY enabled DESC, name ASC LIMIT 100"
    ).fetchall()
    schedules = [
        {
            "id": r["id"],
            "name": r["name"],
            "enabled": bool(r["enabled"]),
            "schedule_type": r["schedule_type"],
            "schedule_expr": r["schedule_expr"],
            "timezone": r["timezone"],
            "last_run_at": r["last_run_at"],
            "next_run_at": r["next_run_at"],
            "running_since": r["running_since"],
            "last_status": r["last_status"],
            "last_error": (
                "Check the job in Scheduler for details."
                if r["enabled"] and r["last_error"] and scheduler_status_failed(r["last_status"])
                else None
            ),
        }
        for r in sched_rows
    ]

    return {
        "enabled": enabled,
        "provider": provider or None,
        "model_id": model_id or None,
        "pending_cycles": pending_cycles,
        "running_cycles": running_cycles,
        "last_cycle": last_cycle,
        "schedules": schedules,
    }


def overview() -> dict[str, Any]:
    """Operator-oriented Brain summary: state, activity, work, and attention."""
    memory = get_memory_with_meta()
    body = str(memory.get("body") or "")

    with get_db() as conn:
        conn.execute("BEGIN")
        read_at = datetime.now(timezone.utc).isoformat()
        activity_rows = conn.execute(
            "SELECT id, level, source, message, data, created_at "
            "FROM activity_log "
            "WHERE lower(COALESCE(source, '')) IN ('brain', 'agent:brain') "
            "ORDER BY id DESC LIMIT 20"
        ).fetchall()

        recent_task_rows = conn.execute(
            f"SELECT {_TASK_FIELDS} FROM agent_tasks WHERE {_WORK} "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (_WORK_LIMIT,),
        ).fetchall()

        active_task_rows = conn.execute(
            f"SELECT {_TASK_FIELDS} FROM agent_tasks WHERE {_UNFINISHED} "
            f"ORDER BY CASE {_TASK_STATUS} WHEN 'running' THEN 0 WHEN 'pending' THEN 1 "
            "WHEN 'blocked' THEN 2 ELSE 3 END, created_at DESC, id DESC LIMIT ?",
            (_WORK_LIMIT,),
        ).fetchall()
        unfinished = conn.execute(
            f"SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE {_HELD}) AS held "
            f"FROM agent_tasks WHERE {_UNFINISHED}"
        ).fetchone()
        failure_groups = conn.execute(
            f"SELECT type, COUNT(*) AS count, SUM(COUNT(*)) OVER () AS total FROM ({_RECENT_FAILURES}) "
            "GROUP BY type ORDER BY count DESC, type LIMIT 5",
            {"read_at": read_at},
        ).fetchall()
        failed_count = failure_groups[0]["total"] if failure_groups else 0
        blocked_count = unfinished["held"]
        active_task_count = unfinished["total"] + failed_count
        remaining = _WORK_LIMIT - len(active_task_rows)
        if failed_count and remaining:
            active_task_rows.extend(conn.execute(
                f"""
                SELECT {_TASK_FIELDS} FROM (
                    SELECT id AS task_id, failed_at FROM ({_RECENT_FAILURES})
                    ORDER BY failed_at DESC, id DESC LIMIT :remaining
                ) recent CROSS JOIN agent_tasks ON id = recent.task_id
                ORDER BY recent.failed_at DESC, id DESC
                """,
                {"read_at": read_at, "remaining": remaining},
            ).fetchall())
        pending_approval_count = int(
            conn.execute(
                f"SELECT COUNT(*) AS c FROM approvals WHERE {PENDING_APPROVAL_SQL} AND {UNEXPIRED_APPROVAL_SQL}"
            ).fetchone()["c"]
        )
        decisions_count = int(
            conn.execute("SELECT COUNT(*) AS c FROM brain_decisions").fetchone()["c"]
        )
        recall_count = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM agent_tasks WHERE lower(COALESCE(type, '')) = 'recall'"
            ).fetchone()["c"]
        )

        runtime_status = _load_brain_runtime_status(conn)

    attention = _memory_flags(body)
    if not runtime_status["enabled"]:
        attention.append(
            {
                "kind": "status",
                "severity": "warning",
                "title": "Brain is currently paused",
                "detail": "The Brain agent is disabled. Check its settings before requesting a new cycle.",
                "href": "/agents",
                "action_label": "Open Agents",
            }
        )
    if failed_count:
        attention.append(
            {
                "kind": "tasks",
                "severity": "warning",
                "title": f"{failed_count} Brain tasks failed in the last 24h",
                "detail": "Inspect undismissed failures on the Runs view.",
                "href": "/agents?tab=tasks&status=failed",
                "action_label": "Inspect failures",
            }
        )
    if blocked_count:
        attention.append(
            {
                "kind": "tasks",
                "severity": "warning",
                "title": f"{blocked_count} Brain tasks are blocked or paused",
                "detail": "Blocked or paused work may need operator intervention.",
                "href": "/agents?tab=tasks&status=blocked",
                "action_label": "Inspect blocked",
            }
        )
    if pending_approval_count:
        attention.append(
            {
                "kind": "approvals",
                "severity": "warning",
                "title": f"{pending_approval_count} approvals are waiting",
                "detail": "Review pending approvals before expecting Brain to make progress.",
                "href": "/agents#decisions",
                "action_label": "Review approvals",
            }
        )
    if decisions_count == 0 and activity_rows:
        attention.append(
            {
                "kind": "audit",
                "severity": "info",
                "title": "Decision ledger is empty",
                "detail": "Recent activity has no recorded decision yet. Check again after the next cycle.",
                "href": "/brain?tab=decisions",
                "action_label": "Open Decisions",
            }
        )
    return {
        "memory": memory,
        "status": runtime_status,
        "stats": {
            "activity_count": len(activity_rows),
            "active_tasks": active_task_count,
            "recent_tasks": len(recent_task_rows),
            "failed_tasks": failed_count,
            "blocked_tasks": blocked_count,
            "pending_approvals": pending_approval_count,
            "decisions": decisions_count,
            "recalls": recall_count,
        },
        "attention": attention[:12],
        "activity": [_row_to_dict(r) for r in activity_rows],
        "active_tasks": [_row_to_dict(r) for r in active_task_rows],
        "recent_tasks": [_row_to_dict(r) for r in recent_task_rows],
        "repeated_failures": [{"type": row["type"], "count": row["count"]} for row in failure_groups if row["count"] >= 3],
    }


class BrainPaused(ValueError):
    """The operator disabled the Brain agent."""


def queue_cycle(message: str | None, *, allow_duplicate: bool = False) -> dict[str, Any]:
    """Serialize concurrent manual clicks with their audit row and use restricted tools."""
    with get_db_immediate() as conn:
        row = conn.execute("SELECT enabled FROM agents WHERE id='brain'").fetchone()
        if row is not None and not row["enabled"]:
            raise BrainPaused("The Brain agent is paused. Resume it before requesting a cycle.")
        if not allow_duplicate:
            existing = conn.execute(
                "SELECT id, status FROM tasks "
                "WHERE type = 'brain_invoke' AND status IN ('pending', 'claimed', 'running') "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if existing is not None:
                return {
                    "ok": True,
                    "queued": False,
                    "already_pending": True,
                    "task_id": int(existing["id"]),
                    "status": str(existing["status"]),
                }

        prompt = (message or "").strip() or (
            "Operator-triggered Brain cycle from /brain. Review current pipeline, "
            "blockers, and recent completions, then take the highest-value next step."
        )
        task_id = create_pending_task(
            conn,
            "brain_invoke",
            {
                "source": "operator_ui",
                "tools_context": "scheduled",
                "message": prompt,
            },
            priority=1,
            source="user",
        )
        log_activity(
            "info", "brain", f"Operator queued manual Brain cycle (task #{task_id})",
            {"task_id": task_id, "source": "operator_ui"}, conn=conn,
        )
        return {"ok": True, "queued": True, "already_pending": False, "task_id": task_id, "status": "pending"}


# A single projection drives the overview, the detail drawer, and the searchable ledger.
# Resolve unsettled historical rows in SQLite so a filter never deserializes the full ledger.
_LINKED = "EXISTS (SELECT 1 FROM agent_tasks a WHERE a.brain_decision_id=d.id)"
_OUTCOME = f"""
    CASE
      WHEN d.cycle_id GLOB 'research-*' THEN COALESCE((
          SELECT e.state FROM research_decisions r JOIN research_decision_events e ON e.decision_id=r.id
          WHERE r.brain_id=d.id AND d.cycle_id='research-' || r.id ORDER BY e.version DESC LIMIT 1
      ), NULLIF(d.outcome_observed,''), 'pending')
      WHEN COALESCE(d.outcome_observed, '') <> '' THEN d.outcome_observed
      WHEN t.id IS NULL OR {_LINKED} THEN 'pending'
      WHEN t.status IN ('pending','claimed','running') THEN 'running'
      WHEN COALESCE(d.action_taken, '') <> '' THEN CASE WHEN t.status='done' THEN 'no_action' ELSE 'failed' END
      WHEN t.status='done' THEN 'retried'
      WHEN instr(lower(t.error), 'timeout') > 0 THEN 'timed_out'
      ELSE 'failed'
    END
"""
_DECISION_COLUMNS = f"""
    d.id, d.cycle_id, d.situation_summary, d.decision_json, d.action_taken, d.outcome_observed,
    d.outcome_at, d.prompt_hash, d.created_at, {_OUTCOME} AS outcome_display,
    (SELECT COUNT(*) FROM agent_tasks a WHERE a.brain_decision_id=d.id) AS linked_task_count
"""
_DECISION_FROM = """
    FROM brain_decisions d LEFT JOIN tasks t ON t.id = CASE
        WHEN d.cycle_id GLOB 'B[0-9]*' AND substr(d.cycle_id, 2) NOT GLOB '*[^0-9]*'
        THEN CAST(substr(d.cycle_id, 2) AS INTEGER) END
"""


def _decision_row_to_dict(row: Any) -> dict[str, Any]:
    out = {k: row[k] for k in row.keys()}
    decision_blob = out.get("decision_json")
    if isinstance(decision_blob, str) and decision_blob:
        try:
            out["decision"] = json.loads(decision_blob)
        except (TypeError, ValueError):
            out["decision"] = None
    else:
        out["decision"] = None
    return out


def decisions(
    *, cycle_id: str | None, action_type: str | None, strategy_id: str | None,
    outcome: str | None, has_tasks: bool | None, hours: int | None, limit: int, offset: int,
) -> dict[str, Any]:
    where: list[str] = []
    params: list[Any] = []
    if cycle_id:
        where.append("d.cycle_id = ?")
        params.append(cycle_id)
    if outcome:
        where.append(f"({_OUTCOME}) = ?")
        params.append(outcome)
    if hours is not None:
        where.append("datetime(d.created_at) >= datetime('now', ?)")
        params.append(f"-{hours} hours")
    if has_tasks is not None:
        where.append(_LINKED if has_tasks else f"NOT {_LINKED}")
    if action_type or strategy_id:
        task = ["a.brain_decision_id=d.id"]
        if action_type:
            task.append("a.type=?")
            params.append(action_type)
        if strategy_id:
            task.append("a.strategy_id=?")
            params.append(strategy_id)
        where.append("EXISTS (SELECT 1 FROM agent_tasks a WHERE " + " AND ".join(task) + ")")
    condition = " WHERE " + " AND ".join(where) if where else ""
    with get_db() as conn:
        # Count and page in one read snapshot, including concurrent cycle inserts.
        conn.execute("BEGIN")
        source = _DECISION_FROM if outcome else "FROM brain_decisions d"
        total = int(conn.execute(f"SELECT COUNT(*) {source}{condition}", params).fetchone()[0])
        rows = conn.execute(
            f"SELECT {_DECISION_COLUMNS} {_DECISION_FROM}{condition} "
            "ORDER BY d.created_at DESC, d.id DESC LIMIT ? OFFSET ?", [*params, limit, offset],
        ).fetchall()
    return {"items": [_decision_row_to_dict(row) for row in rows], "total": total, "limit": limit, "offset": offset}


def decision_detail(decision_id: int) -> dict[str, Any] | None:
    if not 0 < decision_id < 2**63:
        return None
    with get_db() as conn:
        conn.execute("BEGIN")
        row = conn.execute(f"SELECT {_DECISION_COLUMNS} {_DECISION_FROM} WHERE d.id=?", (decision_id,)).fetchone()
        if not row:
            return None
        decision = _decision_row_to_dict(row)
        task_rows = conn.execute(
            "SELECT id, display_id, agent_id, type, title, status, strategy_id, provider, model_id, "
            "cost_usd, created_at, completed_at "
            "FROM agent_tasks WHERE brain_decision_id = ? "
            "ORDER BY created_at ASC, id ASC",
            (int(decision_id),),
        ).fetchall()
    decision["linked_tasks"] = [dict(r) for r in task_rows]
    return decision
