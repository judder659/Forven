from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from forven.agent_claims import (
    AgentPaused, CallbackExpired, ClaimLost, brain_claim, callback_target, completed_callback_task,
    current_claim, finish_brain_task, release_paused_claim, require_claim,
)
from forven.config import FORVEN_HOME, supervised_paper
from forven.db import agent_enabled
from forven.service_lock import ServiceLock

if TYPE_CHECKING:
    from forven.bot import ForvenBot

log = logging.getLogger("forven.runtime_worker")

_LOCK_BYTE_OFFSET = 1024
_runtime_worker_lock_fd: ServiceLock | None = None
_agent_claim_cursor = 0
_agent_claim_lock: asyncio.Lock | None = None
_active_agent_tasks: set[asyncio.Task] = set()
_mission_handlers: tuple[Callable[[], bool], Callable[[], bool]] | None = None
_mission_turn = True
BOT_TASK_WORKER_HEARTBEAT_KEY = "bot:task_worker:last_seen"
API_TASK_WORKER_HEARTBEAT_KEY = "api:task_worker:last_seen"
_BOT_REQUIRED_TASK_LOOPS = ("agent", "brain")
_API_REQUIRED_TASK_LOOPS = ("agent", "brain")
_last_bot_stale_warning_at = 0.0
try:
    BOT_TASK_WORKER_STALE_SECONDS = int(os.environ.get("FORVEN_BOT_TASK_WORKER_STALE_SECONDS", "120") or 120)
except (TypeError, ValueError):
    BOT_TASK_WORKER_STALE_SECONDS = 120
try:
    API_TASK_WORKER_STALE_SECONDS = int(os.environ.get("FORVEN_API_TASK_WORKER_STALE_SECONDS", "600") or 600)
except (TypeError, ValueError):
    API_TASK_WORKER_STALE_SECONDS = 600
_BRAIN_RATE_LIMIT_BACKOFF_SECONDS = (60, 120, 300)
_BRAIN_TRANSIENT_BACKOFF_SECONDS = (120, 300, 900)
_MAX_BRAIN_PROVIDER_RETRIES = 3
# A Brain cycle is cut off only when it STALLS: no model response and no
# finished tool call for this long. How long a cycle takes depends on the model
# (a hosted flash model vs a local LLM on a home PC), so a fixed wall-clock
# limit was wrong for someone: the old 180s cap cut nearly every cycle off
# around round 7 of 25 on MiniMax-M3.1-Flash (2026-10-20). A cycle that keeps
# making progress runs on, bounded by its 25 tool rounds and the safety
# ceiling below.
def _env_seconds(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


_BRAIN_TASK_TIMEOUT_SECONDS = _env_seconds("FORVEN_BRAIN_STALL_SECONDS", 600.0)
# Last-resort ceiling for one cycle that never stops making progress.
_BRAIN_TASK_MAX_SECONDS = _env_seconds("FORVEN_BRAIN_CYCLE_MAX_SECONDS", 3600.0)
# Autonomous cycle sources whose timeout is NOT retried: a retry replays the
# side-effecting tools the cut-off attempt already ran (duplicate agent tasks),
# and the keepalive seeds a fresh cycle after a quiet spell anyway.
_BRAIN_NO_TIMEOUT_RETRY_SOURCES = frozenset({"agent_callback", "keepalive"})
# Brain keepalive: the Brain is driven by an agent-callback chain with no
# periodic scheduler job, and a timed-out agent-callback cycle deliberately
# SUPPRESSES its retry (to avoid replaying side-effecting tools). That can leave
# the Brain with no pending work and nothing to re-arm it — stranding the whole
# AI loop until a manual restart. If the Brain has been silent this long with
# nothing queued, re-seed one fresh non-callback cycle.
_BRAIN_KEEPALIVE_SECONDS = 900
_AGENT_TASK_COMPLETION_GRACE_SECONDS = 0.2
_AGENT_CALLBACK_OUTPUT_SNIPPET_CHARS = 1500
_DEFAULT_COMPLETED_TASK_OUTPUT_SNIPPET_CHARS = 3000
_CREATION_TASK_DURABLE_COMPLETION_SECONDS = 300
_STRATEGY_CREATION_PREEMPT_SECONDS = 180
_STRATEGY_CREATION_PREEMPT_ERROR = "Preempted by higher-priority strategy creation task"


def _parse_iso_datetime(value: object) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _task_payload_dict(task: dict) -> dict:
    raw_payload = task.get("payload", "{}")
    try:
        payload = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
    except Exception:
        payload = {}
    return payload if isinstance(payload, dict) else {}


def _agent_callback_title_from_message(message: str) -> str:
    match = re.search(r"completed task ['\"](?P<title>[^'\"]+)['\"]", message or "", re.IGNORECASE)
    return str(match.group("title")).strip() if match else ""


def _bind_legacy_callback(task: dict, payload: dict) -> None:
    """Pin a unique legacy target before dispatch so a retry cannot change it."""
    from forven.db import get_db_immediate

    target = callback_target(payload)
    if target is not None and (target[1] or not target[0]):
        return
    source = str(payload.get("source") or "").strip()
    message = str(payload.get("message") or "")
    agent_id = str(payload.get("agent_id") or "").strip()
    title = str(payload.get("task_title") or "").strip()
    display = ""
    if source == "user_action" and target is None:
        # Older manual completions recorded only the task reference in this
        # generated sentence. Ordinary user actions are not task callbacks.
        if not message.startswith("The user (operator) just completed task '"):
            return
        match = re.match(
            r"^The user \(operator\) just completed task '(.+?)' \((T?[0-9]+)\) manually\. ",
            message, re.DOTALL,
        )
        if match:
            title, display = match.groups()
        else:
            target = (0, "")
    elif source == "agent_callback":
        title = title or _agent_callback_title_from_message(message)
        author = re.match(r"^Agent ([A-Za-z0-9_-]+) just completed task ", message)
        if not agent_id and author:
            agent_id = author.group(1)
        if target is None and not (agent_id or title):
            return

    with get_db_immediate() as conn:
        if target is not None:
            row = completed_callback_task(conn, (target[0], agent_id))
        else:
            rows = conn.execute(
                "SELECT t.id,t.agent_id FROM agent_tasks t JOIN agents a ON a.id=t.agent_id "
                "WHERE t.status='done' AND t.dismissed_at IS NULL "
                "AND (?='' OR t.agent_id=?) AND (?='' OR t.title=?) "
                "AND (?='' OR ((t.display_id=? OR CAST(t.id AS TEXT)=?) AND CASE WHEN json_valid(t.output_data) "
                "THEN json_extract(t.output_data,'$.completed_by')='user' END)) LIMIT 2",
                (agent_id, agent_id, title, title, display, display, display),
            ).fetchall()
            row = rows[0] if len(rows) == 1 else None
            if row:
                row = completed_callback_task(conn, (row["id"], row["agent_id"]))
        if row:
            bound = {**payload, "agent_id": row["agent_id"], "agent_task_id": row["id"]}
            encoded = json.dumps(bound)
            changed = conn.execute(
                "UPDATE tasks SET payload=? WHERE id=? AND type='brain_invoke' AND status='running' "
                "AND claimed_at=? AND dismissed_at IS NULL AND payload=?",
                (encoded, task["id"], task.get("claimed_at"), task.get("payload")),
            ).rowcount
        if not row or not changed:
            # Preserve the original evidence in storage, but fail closed for this claim.
            bound = {**payload, "agent_task_id": 0}
            encoded = json.dumps(bound)
        payload.update(bound)
        task["payload"] = encoded


def _completed_agent_tasks_for_brain_callback(payload: dict) -> list[dict]:
    from forven.db import get_db

    target = callback_target(payload)
    if target is None:
        return []
    with get_db() as conn:
        row = completed_callback_task(conn, target, include_output=True)
        return [dict(row)] if row else []


def _resolve_agent_task_timeout_seconds(task: dict) -> int:
    """Resolve the same per-task timeout policy used by the main agent runner."""
    from forven.task_timeouts import resolve_agent_task_timeout_seconds

    try:
        from forven.db import kv_get

        raw_settings = kv_get("forven:settings", {}) or {}
    except Exception:
        raw_settings = {}
    settings = dict(raw_settings) if isinstance(raw_settings, dict) else {}
    env_default = os.environ.get("FORVEN_AGENT_TASK_TIMEOUT_SECONDS")
    if env_default and "agent_task_timeout_seconds" not in settings:
        settings["agent_task_timeout_seconds"] = env_default
    task_type = str(task.get("type") or "").strip().lower()
    return resolve_agent_task_timeout_seconds(task_type, settings=settings)


def _resolve_agent_task_outer_timeout_seconds(task: dict) -> float:
    """Backstop around the runner's own progress watchdog.

    The runner cuts a run off after its timeout passes with no progress, or at
    its safety ceiling; this outer limit only catches a runner that never
    returns, so it sits just past that ceiling.
    """
    from forven.task_timeouts import AGENT_TASK_CEILING_MULTIPLIER, MAX_TASK_TIMEOUT_SECONDS

    stall = _resolve_agent_task_timeout_seconds(task)
    ceiling = max(stall, min(MAX_TASK_TIMEOUT_SECONDS, stall * AGENT_TASK_CEILING_MULTIPLIER))
    return float(ceiling) + 60.0


def _json_safe_task_output(value: object) -> object:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        safe: dict[object, object] = {
            key: _json_safe_task_output(item)
            for key, item in value.items()
        }
        profit_factor = value.get("profit_factor")
        if isinstance(profit_factor, float) and not math.isfinite(profit_factor):
            safe["profit_factor_is_infinite"] = True
        return safe
    if isinstance(value, (list, tuple)):
        return [_json_safe_task_output(item) for item in value]
    return value


def _terminal_agent_task_ids(task_ids: list[int]) -> set[int]:
    if not task_ids:
        return set()
    from forven.db import get_db

    placeholders = ",".join("?" for _ in task_ids)
    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT id
            FROM agent_tasks
            WHERE id IN ({placeholders})
              AND status NOT IN ('pending', 'running')
            """,
            tuple(task_ids),
        ).fetchall()
    return {int(row["id"]) for row in rows if row["id"] is not None}


def _recover_durable_completed_creation_tasks() -> int:
    """Close running strategy-creation tasks once their strategy container exists.

    A task that registered its strategy and then hit the tool-call limit or a
    restart would otherwise end as fruitless and lose the strategy's task link.
    """
    from forven.db import append_task_audit_event, get_db, log_activity

    cutoff = datetime.now(timezone.utc) - timedelta(seconds=_CREATION_TASK_DURABLE_COMPLETION_SECONDS)
    recovered = 0
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT id, title, started_at
            FROM agent_tasks
            WHERE status = 'running'
              AND type IN ('generate_strategies', 'develop_candidate')
              AND NOT EXISTS (SELECT 1 FROM research_attempts WHERE task_id=agent_tasks.id)
              AND started_at IS NOT NULL
            ORDER BY started_at ASC
            LIMIT 20
            """
        ).fetchall()
        for row in rows:
            started_at = _parse_iso_datetime(row["started_at"])
            if started_at is None or started_at > cutoff:
                continue
            task_id = int(row["id"])
            origin_ids = (f"T{task_id}", str(task_id))
            # An untestable archive (rejected at registration for not trading, thin
            # feed history or broken code) is not a durable completion: the agent is
            # still revising it, and closing the task here would cancel that run.
            # Like the runner's completion check, the strategy must name its idea.
            strategy_rows = conn.execute(
                """
                SELECT id, name, symbol, timeframe, status, stage, created_at, updated_at
                FROM strategies
                WHERE origin_task_id IN (?, ?)
                  AND LOWER(TRIM(COALESCE(status_reason, ''))) NOT LIKE 'untestable:%'
                  AND TRIM(COALESCE(hypothesis_id, '')) != ''
                ORDER BY COALESCE(created_at, updated_at) DESC
                """,
                origin_ids,
            ).fetchall()
            if not strategy_rows:
                continue

            now = datetime.now(timezone.utc).isoformat()
            strategies = [dict(strategy_row) for strategy_row in strategy_rows]
            output = _json_safe_task_output(
                {
                    "response": (
                        "Recovered completed strategy-creation task from persisted "
                        "strategy container output."
                    ),
                    "execution": "durable_strategy_creation_recovery",
                    "task_id": task_id,
                    "strategies": strategies,
                    "completed_at": now,
                }
            )
            cursor = conn.execute(
                """
                UPDATE agent_tasks
                SET status = 'done',
                    output_data = ?,
                    completed_at = ?,
                    error = NULL
                WHERE id = ? AND status = 'running' AND started_at IS ?
                """,
                (json.dumps(output, default=str), now, task_id, row["started_at"]),
            )
            if int(cursor.rowcount or 0) <= 0:
                continue
            append_task_audit_event(
                conn,
                task_id,
                "completed",
                {
                    "execution": "durable_strategy_creation_recovery",
                    "strategy_ids": [strategy["id"] for strategy in strategies],
                },
            )
            log_activity(
                "warning",
                "runtime_worker",
                f"Recovered strategy-creation task {task_id} from persisted strategy output",
                {
                    "task_id": task_id,
                    "strategy_ids": [strategy["id"] for strategy in strategies],
                },
                conn=conn,
            )
            recovered += 1
    return recovered


def _preempt_research_for_waiting_creation_tasks() -> set[int]:
    """Cancel old research/refinement when strategy creation is waiting behind it."""
    from forven.db import append_task_audit_event, get_db, log_activity

    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    cutoff = (now_dt - timedelta(seconds=_STRATEGY_CREATION_PREEMPT_SECONDS)).isoformat()
    preempted: set[int] = set()

    with get_db() as conn:
        # Only long unrelated research (web harvest, sentiment) yields to a
        # higher-priority strategy-creation task waiting behind it.
        running_rows = conn.execute(
            """
            SELECT id, agent_id, type, title, priority, started_at
            FROM agent_tasks
            WHERE status = 'running'
              AND agent_id = 'strategy-developer'
              AND type = 'research'
              AND started_at IS NOT NULL
              AND started_at <= ?
              -- Work deliberately admitted after a long queue wait must get
              -- its normal task timeout, not be cancelled for the same newer
              -- work that already starved it. User research is never preempted.
              AND COALESCE(source, 'system') != 'user'
              AND datetime(started_at) < datetime(created_at, '+30 minutes')
            ORDER BY started_at ASC
            LIMIT 10
            """,
            (cutoff,),
        ).fetchall()
        for row in running_rows:
            running_priority = int(row["priority"] or 0)
            pending = conn.execute(
                """
                SELECT id, title, priority
                FROM agent_tasks
                WHERE status = 'pending'
                  AND agent_id = ?
                  AND type IN ('generate_strategies', 'develop_candidate')
                  AND COALESCE(priority, 0) > ?
                  AND (retry_at IS NULL OR retry_at <= ?)
                ORDER BY priority DESC, created_at ASC
                LIMIT 1
                """,
                (row["agent_id"], running_priority, now),
            ).fetchone()
            if not pending:
                continue

            task_id = int(row["id"])
            pending_id = int(pending["id"])
            error = (
                f"{_STRATEGY_CREATION_PREEMPT_ERROR}: "
                f"pending strategy-creation task T{pending_id} has priority {int(pending['priority'] or 0)}"
            )
            cursor = conn.execute(
                """
                UPDATE agent_tasks
                SET status = 'cancelled',
                    error = ?,
                    completed_at = ?,
                    retry_at = NULL
                WHERE id = ? AND status = 'running'
                """,
                (error[:500], now, task_id),
            )
            if int(cursor.rowcount or 0) <= 0:
                continue
            append_task_audit_event(
                conn,
                task_id,
                "cancelled",
                {
                    "reason": "strategy_creation_preemption",
                    "pending_develop_task_id": pending_id,
                },
            )
            log_activity(
                "warning",
                "runtime_worker",
                f"Preempted research task T{task_id} so strategy creation task T{pending_id} can run",
                {
                    "task_id": task_id,
                    "pending_develop_task_id": pending_id,
                    "started_at": row["started_at"],
                },
                conn=conn,
            )
            preempted.add(task_id)
    return preempted


def _get_bot_lock_status() -> dict:
    try:
        from forven.bot import get_bot_lock_status

        payload = get_bot_lock_status()
    except Exception:
        log.debug("Could not inspect bot lock status", exc_info=True)
        return {}
    return payload if isinstance(payload, dict) else {}


def _bot_runtime_active() -> bool:
    """Return True when the gateway bot owns task processing."""
    global _last_bot_stale_warning_at

    status = _get_bot_lock_status()
    if not bool(status.get("lock_held") and status.get("active_pid_running")):
        return False

    heartbeat = get_bot_task_worker_status()
    pid = status.get("active_pid")
    same_process = bool(pid and heartbeat.get("pid") == pid)
    if same_process and heartbeat.get("role") == "gateway":
        return False
    if heartbeat.get("fresh") and (same_process or not pid or not heartbeat.get("pid")):
        return True

    now = time.monotonic()
    if now - _last_bot_stale_warning_at >= 300:
        _last_bot_stale_warning_at = now
        log.warning(
            "Bot lock is held by pid=%s but task-worker heartbeat is stale; "
            "allowing API fallback workers to process queues",
            status.get("active_pid"),
        )
    return False


def get_bot_task_worker_status(*, stale_seconds: int | None = None) -> dict[str, object]:
    """Return bot task-worker heartbeat freshness.

    The bot lock only proves the Discord process exists. A gateway process can
    stay alive while its queue loops are not consuming work, so API fallback
    workers require a fresh queue-loop heartbeat before standing down.
    """
    max_age = max(1, int(stale_seconds or BOT_TASK_WORKER_STALE_SECONDS))
    status: dict[str, object] = {
        "key": BOT_TASK_WORKER_HEARTBEAT_KEY,
        "fresh": False,
        "last_seen_at": None,
        "age_seconds": None,
        "stale_seconds": max_age,
    }
    try:
        from forven.db import kv_get

        payload = kv_get(BOT_TASK_WORKER_HEARTBEAT_KEY, {}) or {}
    except Exception as exc:
        status["error"] = str(exc)
        return status

    if not isinstance(payload, dict):
        return status

    if payload.get("role") == "gateway":
        # An announcement is not proof of a running queue worker.
        status.update(role="gateway", pid=payload.get("pid"))
        return status

    loops_payload = payload.get("loops")
    loops = loops_payload if isinstance(loops_payload, dict) else {}
    loop_status: dict[str, dict[str, object]] = {}
    fresh_required = True
    newest_age: float | None = None

    for loop_name in _BOT_REQUIRED_TASK_LOOPS:
        loop_timestamp = str(loops.get(loop_name) or "").strip()
        loop_fresh = False
        loop_age: float | None = None
        if loop_timestamp:
            try:
                parsed_loop = datetime.fromisoformat(loop_timestamp.replace("Z", "+00:00"))
                if parsed_loop.tzinfo is None:
                    parsed_loop = parsed_loop.replace(tzinfo=timezone.utc)
                loop_age = max(
                    0.0,
                    (datetime.now(timezone.utc) - parsed_loop.astimezone(timezone.utc)).total_seconds(),
                )
                loop_fresh = loop_age <= max_age
                if newest_age is None or loop_age < newest_age:
                    newest_age = loop_age
            except Exception as exc:
                loop_status[loop_name] = {
                    "fresh": False,
                    "last_seen_at": loop_timestamp,
                    "error": f"invalid heartbeat timestamp: {exc}",
                }
                fresh_required = False
                continue
        if not loop_fresh:
            fresh_required = False
        loop_status[loop_name] = {
            "fresh": loop_fresh,
            "last_seen_at": loop_timestamp or None,
            "age_seconds": loop_age,
        }

    timestamp = str(payload.get("updated_at") or payload.get("last_seen_at") or "").strip()
    status.update(
        {
            "last_seen_at": timestamp or None,
            "pid": payload.get("pid"),
            "loop": payload.get("loop"),
            "loops": loop_status,
        }
    )
    if loops:
        status["age_seconds"] = newest_age
        status["fresh"] = fresh_required
        return status

    if not timestamp:
        return status
    try:
        parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)).total_seconds()
    except Exception as exc:
        status["error"] = f"invalid heartbeat timestamp: {exc}"
        return status

    status["age_seconds"] = max(0.0, age)
    status["fresh"] = age <= max_age
    return status


def _api_task_worker_loop_key(loop_name: str) -> str:
    normalized = str(loop_name or "").strip().lower() or "unknown"
    return f"{API_TASK_WORKER_HEARTBEAT_KEY}:{normalized}"


def _write_api_task_worker_heartbeat(
    loop_name: str,
    *,
    processed: int = 0,
    concurrency: int | None = None,
    limit: int | None = None,
    error: str | None = None,
) -> None:
    """Record API-owned worker loop liveness without blocking queue progress."""
    timestamp = datetime.now(timezone.utc).isoformat()
    payload: dict[str, object] = {
        "pid": os.getpid(),
        "loop": str(loop_name or "").strip().lower() or "unknown",
        "updated_at": timestamp,
        "processed": max(0, int(processed or 0)),
        "active_agent_tasks": len(_active_agent_tasks),
    }
    if concurrency is not None:
        payload["concurrency"] = max(1, int(concurrency))
    if limit is not None:
        payload["limit"] = max(1, int(limit))
    if error:
        payload["error"] = str(error)[:500]

    try:
        from forven.db import kv_set_many_best_effort

        kv_set_many_best_effort(
            {_api_task_worker_loop_key(str(loop_name)): payload, API_TASK_WORKER_HEARTBEAT_KEY: payload},
            timeout_seconds=0.15,
        )
    except Exception:
        log.debug("Failed to write API task-worker heartbeat for loop=%s", loop_name, exc_info=True)


def _task_worker_payload_status(payload: object, *, max_age: int) -> dict[str, object]:
    status: dict[str, object] = {
        "fresh": False,
        "last_seen_at": None,
        "age_seconds": None,
    }
    if not isinstance(payload, dict):
        return status
    timestamp = str(payload.get("updated_at") or payload.get("last_seen_at") or "").strip()
    status.update(
        {
            "last_seen_at": timestamp or None,
            "pid": payload.get("pid"),
            "loop": payload.get("loop"),
            "processed": payload.get("processed"),
            "active_agent_tasks": payload.get("active_agent_tasks"),
            "concurrency": payload.get("concurrency"),
            "limit": payload.get("limit"),
            "error": payload.get("error"),
        }
    )
    if not timestamp:
        return status
    parsed = _parse_iso_datetime(timestamp)
    if parsed is None:
        status["error"] = f"invalid heartbeat timestamp: {timestamp}"
        return status
    age = max(0.0, (datetime.now(timezone.utc) - parsed).total_seconds())
    status["age_seconds"] = age
    status["fresh"] = age <= max_age
    return status


def get_api_task_worker_status(*, stale_seconds: int | None = None) -> dict[str, object]:
    """Return API-owned headless worker heartbeat freshness."""
    max_age = max(1, int(stale_seconds or API_TASK_WORKER_STALE_SECONDS))
    status: dict[str, object] = {
        "key": API_TASK_WORKER_HEARTBEAT_KEY,
        "fresh": False,
        "last_seen_at": None,
        "age_seconds": None,
        "stale_seconds": max_age,
    }
    try:
        from forven.db import kv_get

        summary_payload = kv_get(API_TASK_WORKER_HEARTBEAT_KEY, {}) or {}
        loop_payloads = {
            loop_name: kv_get(_api_task_worker_loop_key(loop_name), {}) or {}
            for loop_name in _API_REQUIRED_TASK_LOOPS
        }
    except Exception as exc:
        status["error"] = str(exc)
        return status

    summary = _task_worker_payload_status(summary_payload, max_age=max_age)
    loops: dict[str, dict[str, object]] = {}
    fresh_required = True
    newest_age: float | None = None
    for loop_name in _API_REQUIRED_TASK_LOOPS:
        loop_status = _task_worker_payload_status(loop_payloads.get(loop_name), max_age=max_age)
        loops[loop_name] = loop_status
        if not loop_status.get("fresh"):
            fresh_required = False
        age = loop_status.get("age_seconds")
        if isinstance(age, (int, float)) and (newest_age is None or float(age) < newest_age):
            newest_age = float(age)

    status.update(
        {
            "fresh": fresh_required,
            "last_seen_at": summary.get("last_seen_at"),
            "age_seconds": newest_age,
            "pid": summary.get("pid"),
            "loop": summary.get("loop"),
            "loops": loops,
            "active_agent_tasks": summary.get("active_agent_tasks"),
        }
    )
    return status


def _headless_task_processing_allowed() -> bool:
    """Gate API fallback task processing behind runtime ownership and mode."""
    try:
        from forven.system_mode_policy import reconcile_manual_mode_backlog
        from forven.system_pause import is_autonomy_paused

        if is_autonomy_paused():
            reconcile_manual_mode_backlog()
            return False
    except Exception:
        log.debug("Could not inspect system autonomy mode", exc_info=True)

    if _bot_runtime_active():
        return False
    return True


_BRAIN_CHAT_RESULT_MAX_CHARS = 16000


def _brain_response_text(response: object) -> str:
    """Unwrap a brain-call result into displayable text.

    ``_call_with_tools`` returns a ``(text, usage)`` tuple. Storing
    ``str(response)`` on the whole tuple made chat replies render as a raw
    Python tuple repr like ``('answer', {'input_tokens': ...})``. Unwrap to the
    text and cap with an explicit marker instead of a silent slice.
    """
    text = response[0] if isinstance(response, tuple) and response else response
    text = str(text if text is not None else "")
    if len(text) > _BRAIN_CHAT_RESULT_MAX_CHARS:
        return text[:_BRAIN_CHAT_RESULT_MAX_CHARS] + "\n…(truncated)"
    return text


def _record_brain_spend(provider: str, model: str | None, response: object) -> None:
    """Persist Brain-cycle token usage into the daily spend rollup.

    The current runner settles every provider call directly. Count the cycle
    here without charging that usage again. Keep older runner compatibility.
    """
    usage = response[1] if isinstance(response, tuple) and len(response) > 1 else None
    if not isinstance(usage, dict):
        return
    try:
        from forven.cost_pricing import estimate_cost_usd
        from forven.db import record_agent_spend

        metered = usage.get("_metered") is True
        record_agent_spend(
            "brain",
            cost_usd=0 if metered else estimate_cost_usd(provider, model, usage),
            input_tokens=0 if metered else usage.get("input_tokens", 0),
            output_tokens=0 if metered else usage.get("output_tokens", 0),
        )
    except Exception:
        log.debug("brain spend accounting skipped", exc_info=True)


def _brain_tool_call_summaries(cycle_id: str) -> list[dict]:
    from forven.db import get_task_tool_calls

    return [
        {"tool": c.get("tool_name"), "summary": str(c.get("output_summary") or "")[:160]}
        for c in get_task_tool_calls(cycle_id)
    ]


def _close_brain_decision_after_failure(task: dict, outcome: str, error_detail: str) -> None:
    """Record what a cut-off or failed Brain cycle did before it stopped.

    The cycle may already have run tools (and spawned agent tasks) when it was
    cut off; without this its decision row showed no action and stayed
    "pending" forever. Best-effort, never raises.
    """
    try:
        from forven.brain_decisions import (
            close_cycle_outcome,
            decision_id_for_cycle,
            update_action_taken,
        )

        cycle_id = f"B{int(task['id']):04d}"
        decision_id = decision_id_for_cycle(cycle_id)
        if not decision_id:
            return
        update_action_taken(decision_id, {
            "tool_calls": _brain_tool_call_summaries(cycle_id),
            "response": f"Cycle stopped before finishing: {error_detail}"[:1500],
        })
        close_cycle_outcome(decision_id, outcome)
    except Exception:
        log.debug("brain_decisions: failure close-out skipped for task %s", task.get("id"), exc_info=True)


async def _run_agent_task(agent: dict, task: dict) -> dict:
    from forven.agents.runner import run_agent_task

    return await run_agent_task(agent, task)


async def _run_brain_task(task: dict) -> str | None:
    from forven.agents.execution_state import IncompleteTask, current_execution, load_execution
    from forven.db import get_db, get_db_immediate, tool_outcome_unknown, unresolved_agent_call

    claim = brain_claim(task, _task_payload_dict(task))
    token = current_claim.set(claim)
    try:
        with get_db() as conn:
            require_claim(conn, -int(task["id"]), dispatch=True)
            if not agent_enabled(conn, "brain"):
                return None
            if claim and tool_outcome_unknown(conn, claim.task_id):
                raise IncompleteTask("Interrupted Brain tool. Reconcile the outcome before retrying.")
        execution = load_execution(claim.task_id, "brain") if claim else None
        state_token = current_execution.set(execution)
        try:
            return await _run_claimed_brain_task(task)
        finally:
            current_execution.reset(state_token)
    except AgentPaused as exc:
        if claim:
            release_paused_claim(claim, exc)
    except CallbackExpired as exc:
        # A deleted or already-reviewed task cannot authorize a fresh turn.
        # Keep an interrupted action held even when the callback is now stale.
        with get_db_immediate() as conn:
            task_id = -int(task["id"])
            pending = tool_outcome_unknown(conn, task_id) or unresolved_agent_call(conn, task_id)
            status = "blocked" if pending else "cancelled"
            error = str(exc) + (" Review interrupted work before resuming." if pending else "")
            held = finish_brain_task(conn, task, status=status, error=error)
        if held:
            from forven.brain_decisions import OUTCOME_FAILED

            _close_brain_decision_after_failure(task, OUTCOME_FAILED, error)
    except IncompleteTask as exc:
        with get_db() as conn:
            held = finish_brain_task(conn, task, status="blocked", error=str(exc)[:500])
        if held:
            from forven.brain_decisions import OUTCOME_FAILED

            _close_brain_decision_after_failure(task, OUTCOME_FAILED, str(exc))
    except ClaimLost:
        log.info("Discarded a stale Brain result for task %s", task["id"])
    finally:
        current_claim.reset(token)
    return None


async def _run_claimed_brain_task(task: dict) -> str | None:
    from forven.agent_context import IncompleteTask, experiment_review_active
    from forven.roster import is_experiment_review
    from forven.agents.runner import _call_with_tools, reset_tool_context, set_tool_context
    from forven.agents.tool_definitions import brain_chat_tools, brain_cycle_tools
    from forven.brain import (
        _clear_post_mortems,
        _get_completed_agent_tasks,
        _get_pending_post_mortems,
        mark_agent_tasks_reviewed,
        resolve_brain_provider_model,
    )
    from forven.context import build_brain_context, build_chat_context
    from forven.db import get_db, get_db_immediate, kv_write_scope

    payload = _task_payload_dict(task)
    # Check even imported callbacks before bootstrap/chat can replace their
    # context or pull any workspace material into a general Brain turn.
    if (experiment_review_active(payload.get("agent_id"), payload.get("tools_context"))
            or is_experiment_review(None, payload.get("task_type"))):
        raise IncompleteTask("Experiment reviews can only run through Missions.")

    provider, model = resolve_brain_provider_model(
        payload.get("provider"),
        payload.get("model"),
    )

    message = str(payload.get("message") or "Run your cycle.")
    source = str(payload.get("source") or "").strip()
    is_chat = source == "ui_chat"
    is_agent_callback = source == "agent_callback"

    if source == "bootstrap":
        from forven.brain import assign_research_cycle

        # This branch mutates the queue without a provider/tool round.
        from forven.agents.execution_state import current_execution

        execution = current_execution.get()
        if execution:
            execution.save(inflight=True, intent={"name": "assign_research_cycle"})
        assign_research_cycle()
        response_text = (
            "Bootstrap dispatched the strategy-developer research swarm "
            "to create first-class hypotheses and initial strategy candidates."
        )
        with get_db_immediate() as conn:
            return response_text if finish_brain_task(conn, task, result={"response": response_text}) else None

    if is_chat:
        context = build_chat_context()
        ui_path = str(payload.get("context") or "").strip()
        entity_type = str(payload.get("entity_type") or "").strip().lower()
        entity_id = str(payload.get("entity_id") or "").strip()
        if entity_type and entity_id:
            context += (
                "\n\n---\n\n# USER CONTEXT\n"
                f"The user is currently viewing {entity_type} **{entity_id}**"
                f"{f' (path: {ui_path})' if ui_path else ''}.\n"
                "When the user refers to 'this' / 'it' / 'the current one', assume they mean this entity unless they say otherwise.\n"
                "Default tool calls to this entity_id when appropriate."
            )
        elif ui_path:
            context += f"\n\n---\n\n# USER CONTEXT\nThe user is on page: {ui_path}"
        history = payload.get("history") or []
        messages: list[dict[str, str]] = []
        for entry in history[-20:]:
            role = str(getattr(entry, "get", lambda *_: "")("role") or "").strip()
            content = str(getattr(entry, "get", lambda *_: "")("content") or "").strip()
            if role in {"user", "assistant"} and content:
                messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": message})

        chat_tools = brain_chat_tools(actions=True)
        if chat_tools:
            context += (
                "\n\n---\n\n# TOOLS\n"
                "You have tools to look things up and take actions when asked.\n"
                "Use them directly instead of only describing the next step."
            )

        # Chat is operator-interactive — no context default-deny applies.
        tool_tokens = set_tool_context("brain", f"B{int(task['id']):04d}", tools_context="interactive")
        try:
            response = await _call_with_tools(provider, model, messages, context, tools=chat_tools)
        finally:
            reset_tool_context(tool_tokens)

        _record_brain_spend(provider, model, response)
        response_text = _brain_response_text(response)
        with get_db_immediate() as conn:
            return response_text if finish_brain_task(conn, task, result={"response": response_text}) else None

    ui_context = str(payload.get("context") or "").strip()
    if ui_context:
        message = f"[UI Context: {ui_context}]\n\n{message}"

    context = build_brain_context("worker" if is_agent_callback else "main")
    brain_tools_context, brain_tools = brain_cycle_tools(payload.get("tools_context"))
    if brain_tools:
        context += (
            "\n\n---\n\n# TOOLS\n"
            "Use the tools available in this cycle to review current work and follow up as needed."
        )
    if is_agent_callback:
        context += (
            "\n\n---\n\n# AUTOMATIC AGENT CALLBACK\n"
            "This callback is for the single completed agent task below. Keep the review compact. "
            "Do not repeat expensive validation that is already present unless the task output clearly requires it."
        )

    target = callback_target(payload)
    completed_tasks = (
        _completed_agent_tasks_for_brain_callback(payload)
        if is_agent_callback or target is not None
        else _get_completed_agent_tasks()
    )
    if target is not None and not completed_tasks:
        raise CallbackExpired("The original completed task or its owner is no longer available for review.")
    review_ids: list[int] = []
    output_snippet_chars = (
        _AGENT_CALLBACK_OUTPUT_SNIPPET_CHARS
        if is_agent_callback
        else _DEFAULT_COMPLETED_TASK_OUTPUT_SNIPPET_CHARS
    )
    if completed_tasks:
        context += "\n\n---\n\n# COMPLETED AGENT TASKS\n"
        for completed in completed_tasks:
            review_ids.append(int(completed["id"]))
            context += f"\n## [{completed['agent_id']}] {completed.get('title', 'Untitled')}\n"
            output_data = completed.get("output_data")
            if output_data:
                try:
                    parsed_output = json.loads(output_data) if isinstance(output_data, str) else output_data
                    context += f"Output:\n```\n{json.dumps(parsed_output, indent=2)[:output_snippet_chars]}\n```\n"
                except Exception:
                    context += f"Output: {str(output_data)[:output_snippet_chars]}\n"

    post_mortems = _get_pending_post_mortems()
    if post_mortems:
        context += "\n\n---\n\n# PENDING TRADE POST-MORTEMS\n"
        for post_mortem in post_mortems:
            context += (
                f"\n## Trade {post_mortem.get('trade_id', '?')} - {post_mortem.get('strategy', '?')}\n"
                f"Direction: {post_mortem.get('direction', '?')} | "
                f"PnL: {post_mortem.get('pnl_pct', 0):+.2%}\n"
            )

    # P1-T06 (wired to the LIVE path): record a brain_decisions row for every
    # autonomous cycle. brain.invoke was the only writer before, but production
    # runs THIS tool loop — so the decision ledger sat at 0 rows and the
    # Decisions/Lessons UI was removed as "orphaned". assign_agent_task links
    # any tasks it creates to this decision via the active-decision ContextVar;
    # action_taken is filled in after the loop from the tool audit.
    from forven.brain_decisions import (
        OUTCOME_NO_ACTION,
        close_cycle_outcome,
        decision_id_for_cycle,
        record_decision,
        reset_active_decision_id,
        set_active_decision_id,
        update_action_taken,
    )

    decision_id = 0
    cycle_id = f"B{int(task['id']):04d}"
    try:
        # A retried task keeps its cycle id: reuse that row rather than writing
        # one duplicate decision per attempt.
        decision_id = decision_id_for_cycle(cycle_id) or record_decision(
            cycle_id=cycle_id,
            situation_summary=(
                f"[{source or 'headless'}] {message[:500]}"
                + (f" | reviewing {len(review_ids)} completed agent task(s)" if review_ids else "")
                + (f" | {len(post_mortems)} pending post-mortem(s)" if post_mortems else "")
            ),
            decision_json={"source": source or "headless", "tools_context": brain_tools_context},
        )
    except Exception:
        log.debug("brain_decisions: record_decision failed for task %s", task.get("id"), exc_info=True)

    tool_tokens = set_tool_context(
        "brain", cycle_id, tools_context=brain_tools_context
    )
    decision_token = set_active_decision_id(decision_id or None)
    brain_trace: list[dict] = []
    try:
        response = await _call_with_tools(
            provider,
            model,
            [{"role": "user", "content": message}],
            context,
            tools=brain_tools,
            agent_id="brain",
            trace=brain_trace,
        )
    finally:
        reset_active_decision_id(decision_token)
        reset_tool_context(tool_tokens)

    _record_brain_spend(provider, model, response)

    with get_db() as conn:
        require_claim(conn, -int(task["id"]))

    if decision_id:
        try:
            update_action_taken(decision_id, {
                "tool_calls": _brain_tool_call_summaries(cycle_id),
                "response": _brain_response_text(response)[:1500],
            })
            # Nothing spawned means nothing for the strategy backfill to
            # resolve later: settle it now instead of leaving it "pending".
            close_cycle_outcome(decision_id, OUTCOME_NO_ACTION)
        except Exception:
            log.debug("brain_decisions: update_action_taken failed for task %s", task.get("id"), exc_info=True)

    from forven.redact import redact_dict

    # Scrub any secret-shaped content from the persisted Brain request before it lands
    # in tasks.result and the Logs "calls" view (defense-in-depth; the system context
    # carries no credentials today, but redact_dict matches the codebase convention).
    _brain_request, _ = redact_dict({
        "system": (context or "")[:12000],
        "messages": [{"role": "user", "content": message}],
    })
    with kv_write_scope() as conn:
        if not finish_brain_task(conn, task, result={
            "response": _brain_response_text(response),
            "request": _brain_request,
            "ai_trace": brain_trace,
        }):
            return None
        if review_ids:
            mark_agent_tasks_reviewed(review_ids, conn)
        if post_mortems and _get_pending_post_mortems() == post_mortems:
            _clear_post_mortems()
    return _brain_response_text(response)


async def _deliver_brain_reply(
    task: dict, payload: dict, response: str, gateway: ForvenBot | None,
) -> None:
    """Deliver only after the active worker committed this task's result."""
    from forven.bot import _render_operational_discord_reply, _sanitize_response, send_sync
    from forven.notifications import discord_delivery_allowed

    delivery_channel = str(payload.get("channel") or "").strip()
    source = str(payload.get("source") or "").strip()
    if not delivery_channel or (gateway is None and source in {"bootstrap", "ui_chat"}):
        return

    try:
        outbound = _sanitize_response(response)
        if source != "ui_chat":
            outbound = _render_operational_discord_reply(
                outbound, source=source, task_message=str(payload.get("message") or "Run your cycle."),
            )
        if gateway is not None:
            await gateway._send_worker_response(delivery_channel, outbound, "brain_response")
            return

        def _post_to_discord() -> None:
            if discord_delivery_allowed("brain_response", delivery_channel) and not send_sync(delivery_channel, outbound):
                raise RuntimeError("send returned false (channel circuit open or missing access)")

        await asyncio.to_thread(_post_to_discord)
    except Exception as exc:
        log.warning("Brain task %s: Discord delivery to %r failed: %s", task.get("id"), delivery_channel, exc)


def acquire_runtime_worker_lock(lock_name: str = "api_runtime_worker.lock") -> bool:
    """Acquire a singleton lock so only one API process runs background loops.

    H-R3: the lock FD must never leak on partial failure. Any exception between
    `os.open` and storing the FD to the module global closes the FD first.
    """
    global _runtime_worker_lock_fd

    if _runtime_worker_lock_fd is not None and _runtime_worker_lock_fd.held:
        return False
    lock = ServiceLock(FORVEN_HOME / lock_name, offset=_LOCK_BYTE_OFFSET)
    if not lock.try_acquire():
        return False
    _runtime_worker_lock_fd = lock
    return True


def release_runtime_worker_lock() -> None:
    global _runtime_worker_lock_fd

    lock, _runtime_worker_lock_fd = _runtime_worker_lock_fd, None
    if lock is not None:
        lock.release()


def on_research_missions(has_work: Callable[[], bool], process_one: Callable[[], bool]) -> None:
    """Install the bounded comparison handler when the runtime owner starts."""
    global _mission_handlers
    _mission_handlers = (has_work, process_one)


async def ready_research_step() -> Callable[[], bool] | None:
    """Look for work off the event loop. Only the worker may take a lease."""
    from forven.async_utils import contain_process_exit

    if _mission_handlers is None:
        return None
    has_work, process_one = _mission_handlers
    try:
        if await contain_process_exit(asyncio.to_thread(has_work)):
            return process_one
    except Exception:
        log.exception("Could not inspect directed comparisons")
    return None


async def run_research_step(process_one: Callable[[], bool]) -> bool:
    """Use the existing agent pool. Recovery remains with the mission owner."""
    from forven.async_utils import contain_process_exit

    try:
        return await contain_process_exit(asyncio.to_thread(process_one))
    except Exception:
        log.exception("Directed comparison stopped before its next checkpoint")
        return False


async def process_agent_tasks_once(concurrency: int = 5) -> int:
    """Claim and execute one round of pending agent tasks."""
    from forven.db import claim_pending_agent_tasks, get_db

    global _agent_claim_cursor, _agent_claim_lock, _mission_turn

    legacy = _headless_task_processing_allowed()
    # Manual mode still permits explicit operator comparisons. A gateway
    # heartbeat reserves both queues, including in Manual.
    if not legacy:
        from forven.system_pause import is_autonomy_paused

        if _mission_handlers is None or not is_autonomy_paused() or _bot_runtime_active():
            return 0

    if _agent_claim_lock is None:
        _agent_claim_lock = asyncio.Lock()

    def _load_enabled_agents() -> list[dict]:
        with get_db() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM agents WHERE enabled = 1").fetchall()]

    def _claim_for_agent(agent_id: str, limit: int) -> list[dict]:
        return [dict(row) for row in claim_pending_agent_tasks(agent_id, limit=limit)]

    def _forget_agent_task(done: asyncio.Task) -> None:
        _active_agent_tasks.discard(done)
        try:
            done.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("Headless agent task crashed outside guarded runner")

    async with _agent_claim_lock:
        recovered = await asyncio.to_thread(_recover_durable_completed_creation_tasks) if legacy else 0
        if recovered:
            log.warning("Recovered %d durable completed strategy-creation task(s)", recovered)

        preempted_result = await asyncio.to_thread(_preempt_research_for_waiting_creation_tasks) if legacy else 0
        if isinstance(preempted_result, int):
            preempted_task_ids: set[int] = set()
            preempted_count = int(preempted_result)
        else:
            preempted_task_ids = {int(task_id) for task_id in (preempted_result or set())}
            preempted_count = len(preempted_task_ids)
        if preempted_count:
            log.warning(
                "Preempted %d research task(s) so waiting strategy creation can run",
                preempted_count,
            )

        for task in list(_active_agent_tasks):
            if task.done():
                _forget_agent_task(task)

        active_task_ids = [
            int(getattr(task, "_forven_agent_task_id", 0) or 0)
            for task in _active_agent_tasks
            if not task.done() and int(getattr(task, "_forven_agent_task_id", 0) or 0)
        ]
        terminal_task_ids = await asyncio.to_thread(_terminal_agent_task_ids, active_task_ids)
        terminal_task_ids.update(preempted_task_ids)
        if terminal_task_ids:
            cancelled_active: list[asyncio.Task] = []
            for task in list(_active_agent_tasks):
                task_id = int(getattr(task, "_forven_agent_task_id", 0) or 0)
                if task_id in terminal_task_ids and not task.done():
                    task.cancel()
                    cancelled_active.append(task)
            if cancelled_active:
                await asyncio.wait(
                    cancelled_active,
                    timeout=_AGENT_TASK_COMPLETION_GRACE_SECONDS,
                )
                for task in cancelled_active:
                    if task.done():
                        _forget_agent_task(task)
                    else:
                        _active_agent_tasks.discard(task)
            else:
                await asyncio.sleep(0)
            for task in list(_active_agent_tasks):
                if task.done():
                    _forget_agent_task(task)

        available_slots = max(0, int(concurrency) - len(_active_agent_tasks))
        if available_slots <= 0:
            return 0
        active_agent_ids = {
            str(getattr(task, "_forven_agent_id", "") or "")
            for task in _active_agent_tasks
            if not task.done()
        }
        active_agent_ids.discard("")
        research = None if "simulation-agent" in active_agent_ids else await ready_research_step()
        # Alternate first refusal when both queues want one worker. If the
        # preferred queue has no eligible work the other uses the spare slot.
        reserve = research is not None and _mission_turn
        if reserve:
            active_agent_ids.add("simulation-agent")
            available_slots -= 1

        # Sync DB calls are routed through a worker thread so the event loop keeps
        # servicing other coroutines (heartbeats, scheduler ticks, UI requests)
        # even when the DB is briefly contended. Previously these ran inline and
        # any WAL stall would freeze the entire async runtime.
        agents = await asyncio.to_thread(_load_enabled_agents) if legacy and available_slots else []

        claimed: list[tuple[dict, dict]] = []
        if agents:
            from forven.agents.runner import agent_provider_paused

            start_index = _agent_claim_cursor % len(agents)
            # Agents whose provider hit its usage limit wait for the pause to end
            # instead of each new task failing on the same limit.
            ordered_agents = [
                agent
                for agent in [*agents[start_index:], *agents[:start_index]]
                if str(agent.get("id") or "") not in active_agent_ids
                and not agent_provider_paused(agent)
            ]
        else:
            ordered_agents = []

        claim_budget = available_slots
        claimed_agent_ids: set[str] = set()
        exhausted_agent_ids: set[str] = set()
        while len(claimed) < claim_budget:
            made_progress = False
            for agent in ordered_agents:
                if len(claimed) >= claim_budget:
                    break
                agent_id = str(agent.get("id") or "")
                if not agent_id or agent_id in claimed_agent_ids or agent_id in exhausted_agent_ids:
                    continue
                agent_claims = await asyncio.to_thread(_claim_for_agent, agent_id, 1)
                if not agent_claims:
                    exhausted_agent_ids.add(agent_id)
                    continue
                for task in agent_claims:
                    claimed.append((agent, task))
                    claimed_agent_ids.add(agent_id)
                    made_progress = True
                    break
            if not made_progress:
                break

        if agents:
            _agent_claim_cursor = (_agent_claim_cursor + max(1, len(claimed))) % len(agents)

        if research is not None and not reserve:
            if len(claimed) >= claim_budget or "simulation-agent" in claimed_agent_ids:
                research = None
                _mission_turn = True
        if not claimed and research is None:
            return 0

        sem = asyncio.Semaphore(max(1, int(concurrency)))

        def _persist_task_failure(
            task_id: int, agent_id: str, error_text: str, exc_type: str, started_at: str | None,
        ) -> None:
            try:
                with get_db() as conn:
                    changed = conn.execute(
                        "UPDATE agent_tasks SET status='failed', error=?, completed_at=? "
                        "WHERE id=? AND agent_id=? AND status='running' AND started_at IS ?",
                        (error_text, datetime.now(timezone.utc).isoformat(), task_id, agent_id, started_at),
                    ).rowcount
                    if not changed:
                        return
                    # H-O1: record the failure in the task audit_log
                    # so the per-task history shows the error cause.
                    try:
                        from forven.db import append_task_audit_event
                        append_task_audit_event(
                            conn,
                            int(task_id or 0),
                            "failed",
                            {
                                "agent_id": agent_id,
                                "error_type": exc_type,
                                "error_summary": error_text[:200],
                            },
                        )
                    except Exception:
                        log.debug("audit event append failed for task=%s", task_id, exc_info=True)
            except Exception:
                log.exception("Failed to persist failure status for task=%s", task_id)

        def _requeue_agent_task_transient(
            task_id: int, error_text: str, started_at: str | None, max_retries: int = 3,
        ) -> bool:
            """Requeue a transiently-failed agent task with bounded retries.

            Returns True when requeued, False when retries are exhausted (the
            caller then persists a terminal failure). Used for SQLite lock
            storms so a momentary contention spike doesn't permanently kill a
            backtest and leave its strategy metric-less.
            """
            try:
                with get_db() as conn:
                    row = conn.execute(
                        "SELECT retry_count FROM agent_tasks WHERE id=?", (task_id,)
                    ).fetchone()
                    retry_count = int(row["retry_count"] or 0) if row else 0
                    if retry_count >= max_retries:
                        return False
                    retry_at = datetime.now(timezone.utc) + timedelta(
                        seconds=60 * (retry_count + 1)
                    )
                    cur = conn.execute(
                        "UPDATE agent_tasks SET status='pending', started_at=NULL, "
                        "completed_at=NULL, retry_at=?, retry_count=?, error=? "
                        "WHERE id=? AND status='running' AND started_at IS ?",
                        (
                            retry_at.isoformat(),
                            retry_count + 1,
                            f"Transient retry {retry_count + 1}/{max_retries}: {error_text}"[:500],
                            task_id, started_at,
                        ),
                    )
                    if cur.rowcount == 0:
                        return False
                return True
            except Exception:
                log.exception("Failed to requeue transient task=%s", task_id)
                return False

        async def _run_one(agent: dict, task: dict) -> None:
            from forven.async_utils import contain_process_exit

            async with sem:
                timeout_seconds = _resolve_agent_task_outer_timeout_seconds(task)
                try:
                    await asyncio.wait_for(
                        contain_process_exit(_run_agent_task(agent, task)),
                        timeout=timeout_seconds,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if isinstance(exc, asyncio.TimeoutError):
                        error_text = f"Agent task timeout after {timeout_seconds:.0f}s"[:500]
                    else:
                        error_text = f"{type(exc).__name__}: {exc}"[:500] or "Unknown error"
                    # Transient SQLite lock contention: requeue with bounded
                    # retries rather than terminally failing, so a momentary
                    # write-lock storm doesn't permanently kill a backtest and
                    # starve its strategy of metrics (which would mislabel it).
                    if not isinstance(exc, asyncio.TimeoutError):
                        from forven.ai import is_transient_provider_exception
                        if is_transient_provider_exception(exc):
                            requeued = await asyncio.to_thread(
                                _requeue_agent_task_transient,
                                int(task.get("id") or 0),
                                error_text,
                                task.get("_run_started_at", task.get("started_at")),
                            )
                            if requeued:
                                log.warning(
                                    "Transient failure; requeued agent=%s task=%s: %s",
                                    agent.get("id"),
                                    task.get("id"),
                                    error_text,
                                )
                                return
                    log.error(
                        "Headless agent runner failed for agent=%s task=%s: %s",
                        agent.get("id"),
                        task.get("id"),
                        error_text,
                        exc_info=not isinstance(exc, asyncio.TimeoutError),
                    )
                    # C18: persist failure on the task row so it's queryable.
                    # Otherwise the task can sit "running" forever after the
                    # runner raised before it could mark itself failed.
                    await asyncio.to_thread(
                        _persist_task_failure,
                        int(task.get("id") or 0),
                        str(agent.get("id") or ""),
                        error_text,
                        type(exc).__name__,
                        task.get("_run_started_at", task.get("started_at")),
                    )

        started_tasks: list[asyncio.Task] = []
        comparison: asyncio.Task[bool] | None = None
        if research is not None:
            _mission_turn = False
            comparison = asyncio.create_task(run_research_step(research), name="headless-research-comparison")
            setattr(comparison, "_forven_agent_id", "simulation-agent")
            _active_agent_tasks.add(comparison)
            comparison.add_done_callback(_forget_agent_task)
            started_tasks.append(comparison)
        for agent, task in claimed:
            active = asyncio.create_task(
                _run_one(agent, task),
                name=f"headless-agent-task-{task.get('id')}",
            )
            setattr(active, "_forven_agent_id", str(agent.get("id") or ""))
            setattr(active, "_forven_agent_task_id", int(task.get("id") or 0))
            _active_agent_tasks.add(active)
            active.add_done_callback(_forget_agent_task)
            started_tasks.append(active)

    if started_tasks:
        await asyncio.wait(started_tasks, timeout=_AGENT_TASK_COMPLETION_GRACE_SECONDS)
    # Another owner may have taken the last ready attempt between the read
    # and the writer. Do not report work that the poll already knows it lost.
    if comparison and comparison.done() and (comparison.cancelled() or not comparison.result()):
        return len(claimed)
    return len(started_tasks)


def _last_brain_cycle(conn: sqlite3.Connection) -> tuple[float | None, str | None]:
    """Return idle time and outcome from the same row, including legacy UTC timestamps."""
    row = conn.execute(
        "SELECT COALESCE(completed_at, claimed_at, created_at) AS t, status "
        "FROM tasks WHERE type='brain_invoke' ORDER BY julianday(t) DESC, id DESC LIMIT 1"
    ).fetchone()
    raw = row["t"] if row else None
    previous = row["status"] if row else None
    if not raw:
        return None, previous
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ts).total_seconds(), previous
    except Exception:
        return None, previous


def ensure_brain_keepalive() -> bool:
    """Re-seed a periodic brain cycle when the Brain has gone silent with nothing
    pending, so a suppressed/failed callback can't permanently strand the loop.

    Bounded cadence: if the configured model is chronically too slow each
    keepalive cycle times out and is requeued/exhausted, after which another is
    seeded at most once per ``_BRAIN_KEEPALIVE_SECONDS`` — no tight loop — and it
    self-heals the moment the operator selects a workable model. Respects an
    operator autonomy pause (won't auto-run the Brain when paused/manual).
    Returns True if a keepalive cycle was enqueued.
    """
    # The scheduler and scanner need to run in a supervised paper installation.
    # An empty AI queue there is intentional. Leave explicit tasks alone.
    if supervised_paper():
        return False
    try:
        from forven.db import create_pending_task, get_db_immediate
        from forven.system_pause import is_autonomy_paused

        if is_autonomy_paused():
            return False
        with get_db_immediate() as conn:
            if not agent_enabled(conn, "brain"):
                return False
            pending = conn.execute(
                "SELECT COUNT(*) AS n FROM tasks "
                "WHERE type='brain_invoke' AND status NOT IN ('done','cancelled','failed')"
            ).fetchone()["n"]
            if pending:
                return False  # work already queued/running — not stranded
            idle, previous = _last_brain_cycle(conn)
            if idle is not None and idle < _BRAIN_KEEPALIVE_SECONDS:
                return False
            create_pending_task(
                conn,
                "brain_invoke",
                {
                    "source": "keepalive",
                    "message": (
                        f"Periodic brain cycle: no Brain work for {_BRAIN_KEEPALIVE_SECONDS // 60} "
                        "minutes, so this cycle reviews the current state and continues."
                    ),
                },
                priority=0,
                source="system",
            )
        if previous in {"failed", "cancelled"}:
            log.warning("Brain keepalive restarted work after a %s cycle", previous)
        else:
            log.info("Brain keepalive started an idle cycle (prior outcome %s)", previous or "none")
        return True
    except Exception:
        log.debug("Brain keepalive check failed", exc_info=True)
        return False


async def _run_with_progress_watchdog(coro):
    """Run one Brain cycle, cutting it off only when it stops making progress."""
    from forven.agents.progress import run_with_progress_watchdog

    return await run_with_progress_watchdog(
        coro,
        stall_seconds=_BRAIN_TASK_TIMEOUT_SECONDS,
        max_seconds=_BRAIN_TASK_MAX_SECONDS,
        label="Brain task timeout",
    )


async def process_brain_tasks_once(limit: int | None = None, *, gateway: ForvenBot | None = None) -> int:
    """Claim and execute one round of pending brain tasks."""
    from forven.ai import _is_rate_limit_exception, is_transient_provider_exception
    from forven.db import (
        claim_pending_tasks, get_db, get_db_immediate, requeue_brain_task, tool_outcome_unknown,
        unresolved_agent_call,
    )

    # Defer entirely if another runtime (the Discord bot) owns task processing.
    if gateway is None and _bot_runtime_active():
        return 0
    # Do NOT block on manual/paused autonomy here. claim_pending_tasks() already
    # restricts the claim to user-source tasks in manual mode, so operator-
    # initiated chat (source='user') still runs while autonomous brain work stays
    # paused. We only preserve the manual-mode backlog reconciliation side-effect.
    try:
        from forven.system_mode_policy import reconcile_manual_mode_backlog
        from forven.system_pause import is_autonomy_paused

        if is_autonomy_paused():
            reconcile_manual_mode_backlog()
    except Exception:
        log.debug("Could not reconcile manual-mode backlog", exc_info=True)

    claimed = [dict(row) for row in claim_pending_tasks("brain_invoke", limit=limit, priority=True)]
    if not claimed:
        # Idle tick: re-seed a brain cycle if the loop has stalled (e.g. a
        # timed-out callback suppressed its retry and left nothing pending).
        ensure_brain_keepalive()
        return 0

    for task in claimed:
        import time as _time
        start_ts = _time.monotonic()
        payload = _task_payload_dict(task)
        cycle_source = str(payload.get("source") or "").strip()
        is_agent_callback = cycle_source == "agent_callback"
        if gateway is not None:
            gateway._active_brain_task_ids.add(int(task["id"]))
        try:
            from forven.async_utils import contain_process_exit

            if cycle_source in {"agent_callback", "user_action"}:
                _bind_legacy_callback(task, payload)
            response = await _run_with_progress_watchdog(contain_process_exit(_run_brain_task(task)))
            if response and payload.get("channel"):
                await _deliver_brain_reply(task, payload, response, gateway)
        except Exception as exc:
            elapsed = _time.monotonic() - start_ts
            from forven.agents.progress import ProgressStalled

            if isinstance(exc, ProgressStalled):
                error_detail = str(exc)
            elif isinstance(exc, asyncio.TimeoutError):
                error_detail = f"Brain task timeout after {elapsed:.2f}s"
            else:
                error_detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            # H-O2: structured context so log queries can filter on
            # task_id/timeout/elapsed without parsing the message.
            log.error(
                "Headless brain worker failed for task=%s: %s",
                task.get("id"), error_detail,
                exc_info=True,
                extra={
                    "task_id": task.get("id"),
                    "task_type": "brain_invoke",
                    "elapsed_s": round(elapsed, 2),
                    "timeout_s": _BRAIN_TASK_TIMEOUT_SECONDS,
                    "timed_out": isinstance(exc, asyncio.TimeoutError),
                },
            )
            from forven.brain_decisions import OUTCOME_FAILED, OUTCOME_TIMED_OUT

            # A watchdog can cancel a tool coroutine while its worker thread
            # is still writing. Do not acknowledge, review or requeue it.
            with get_db_immediate() as conn:
                task_id = -int(task["id"])
                ambiguous = tool_outcome_unknown(conn, task_id) or unresolved_agent_call(conn, task_id)
                if ambiguous:
                    held = finish_brain_task(
                        conn, task, status="blocked",
                        error=f"Reconcile interrupted tool or provider work before retrying. {error_detail}"[:500],
                    )
            if ambiguous:
                if held:
                    _close_brain_decision_after_failure(task, OUTCOME_FAILED, error_detail)
                continue

            if isinstance(exc, asyncio.TimeoutError) and cycle_source in _BRAIN_NO_TIMEOUT_RETRY_SOURCES:
                reviewed_ids: list = []
                if is_agent_callback:
                    try:
                        reviewed_ids = [int(row["id"]) for row in _completed_agent_tasks_for_brain_callback(payload)]
                    except Exception:
                        log.exception(
                            "Failed to mark agent callback task(s) reviewed after brain timeout for task=%s",
                            task.get("id"),
                        )
                    suppressed = (
                        f"{error_detail}; automatic callback retry suppressed "
                        f"after marking reviewed agent tasks: {reviewed_ids}"
                    )
                    result_text = (
                        "Automatic agent callback timed out; retry suppressed "
                        "to avoid duplicate downstream tool actions."
                    )
                else:
                    suppressed = (
                        f"{error_detail}; retry suppressed (the keepalive starts a "
                        "fresh cycle after a quiet spell)"
                    )
                    result_text = (
                        "Periodic Brain cycle timed out; retry suppressed to avoid "
                        "replaying tool actions."
                    )
                with get_db_immediate() as conn:
                    target = callback_target(payload)
                    if target is not None and not completed_callback_task(conn, target):
                        reviewed_ids = []
                        suppressed = f"{error_detail}; original callback task no longer available."
                    if not finish_brain_task(
                        conn, task, status="cancelled", error=suppressed[:500],
                        result={"response": result_text, "reviewed_agent_task_ids": reviewed_ids},
                    ):
                        continue
                    if reviewed_ids and agent_enabled(conn, "brain"):
                        from forven.brain import mark_agent_tasks_reviewed

                        mark_agent_tasks_reviewed(reviewed_ids, conn)
                _close_brain_decision_after_failure(task, OUTCOME_TIMED_OUT, error_detail)
            elif isinstance(exc, asyncio.TimeoutError):
                if not requeue_brain_task(
                    int(task["id"]),
                    error_detail,
                    backoff_seconds=_BRAIN_TRANSIENT_BACKOFF_SECONDS,
                    max_retries=_MAX_BRAIN_PROVIDER_RETRIES,
                    claimed_at=task.get("claimed_at"),
                    exhausted_label="Brain task timeout retries exhausted",
                ):
                    _close_brain_decision_after_failure(task, OUTCOME_TIMED_OUT, error_detail)
            elif _is_rate_limit_exception(exc):
                if not requeue_brain_task(
                    int(task["id"]),
                    f"Rate-limited by provider: {error_detail[:350]}",
                    backoff_seconds=_BRAIN_RATE_LIMIT_BACKOFF_SECONDS,
                    max_retries=_MAX_BRAIN_PROVIDER_RETRIES,
                    claimed_at=task.get("claimed_at"),
                    exhausted_label="Rate-limit retries exhausted",
                ):
                    _close_brain_decision_after_failure(task, OUTCOME_FAILED, error_detail)
            elif is_transient_provider_exception(exc):
                if not requeue_brain_task(
                    int(task["id"]),
                    f"Provider unavailable; requeued for retry: {error_detail[:350]}",
                    backoff_seconds=_BRAIN_TRANSIENT_BACKOFF_SECONDS,
                    max_retries=_MAX_BRAIN_PROVIDER_RETRIES,
                    claimed_at=task.get("claimed_at"),
                    exhausted_label="Provider retries exhausted",
                ):
                    _close_brain_decision_after_failure(task, OUTCOME_FAILED, error_detail)
            else:
                with get_db() as conn:
                    if not finish_brain_task(conn, task, status="failed", error=error_detail[:500]):
                        continue
                _close_brain_decision_after_failure(task, OUTCOME_FAILED, error_detail)
        finally:
            if gateway is not None:
                gateway._active_brain_task_ids.discard(int(task["id"]))
    return len(claimed)


async def run_headless_agent_loop(
    poll_seconds: float = 5.0,
    concurrency: int = 5,
) -> None:
    """Fallback agent-task processor for API-only deployments."""
    try:
        while True:
            try:
                _write_api_task_worker_heartbeat("agent", concurrency=concurrency)
                processed = await process_agent_tasks_once(concurrency=concurrency)
                _write_api_task_worker_heartbeat("agent", processed=processed, concurrency=concurrency)
                if processed:
                    log.info("Headless agent worker processed %d task(s)", processed)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _write_api_task_worker_heartbeat(
                    "agent",
                    concurrency=concurrency,
                    error=f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__,
                )
                log.exception("Headless agent worker loop failed")
            await asyncio.sleep(max(1.0, float(poll_seconds)))
    finally:
        active = list(_active_agent_tasks)
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        _active_agent_tasks.clear()


async def run_headless_brain_loop(
    poll_seconds: float = 20.0,
    limit: int | None = None,
) -> None:
    """Fallback brain-task processor for API-only deployments."""
    while True:
        try:
            _write_api_task_worker_heartbeat("brain", limit=limit)
            processed = await process_brain_tasks_once(limit=limit)
            _write_api_task_worker_heartbeat("brain", processed=processed, limit=limit)
            if processed:
                log.info("Headless brain worker processed %d task(s)", processed)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _write_api_task_worker_heartbeat(
                "brain",
                limit=limit,
                error=f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__,
            )
            log.exception("Headless brain worker loop failed")
        await asyncio.sleep(max(1.0, float(poll_seconds)))


async def stop_background_task(task: asyncio.Task | None) -> None:
    if task is None or task.done():
        return
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


__all__ = [
    "API_TASK_WORKER_HEARTBEAT_KEY",
    "API_TASK_WORKER_STALE_SECONDS",
    "BOT_TASK_WORKER_HEARTBEAT_KEY",
    "BOT_TASK_WORKER_STALE_SECONDS",
    "acquire_runtime_worker_lock",
    "get_api_task_worker_status",
    "get_bot_task_worker_status",
    "process_agent_tasks_once",
    "process_brain_tasks_once",
    "release_runtime_worker_lock",
    "run_headless_agent_loop",
    "run_headless_brain_loop",
    "stop_background_task",
]
