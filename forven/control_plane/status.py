import math
import os
import sqlite3
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException

from forven import __version__, api_core as core
from forven.config import get_execution_mode, supervised_paper
from forven.db import PENDING_APPROVAL_SQL, QUEUE_REENTRY_PREFIX, UNEXPIRED_APPROVAL_SQL, _now, get_db, kv_get, kv_read_scope
from forven.circuit_breaker import hl_account_breaker, hl_price_breaker, hl_trade_breaker
from forven.exchange.risk import get_risk_status, is_trading_allowed
from forven.price_snapshot import finite_number, fresh_prices
from forven.runtime_health import STARTUP_CODE, compute_runtime_code_fingerprint, normalize_daemon_state
from forven.scheduler_status import normalize_scheduler_status, scheduler_status_failed
from forven.system_mode_policy import get_paused_manual_counts
from forven.system_pause import get_system_pause_state

_API_RUNTIME_CODE = STARTUP_CODE


def root() -> dict[str, str]:
    """Root endpoint - returns service info."""
    return {
        "service": "Forven API",
        "version": __version__,
        "status": "running",
        "docs": "/docs",
    }


def _parse_health_timestamp(value: object) -> datetime | None:
    raw = str(value or "").strip().strip('"')
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _row_int(row: object, key: str) -> int:
    if row is None:
        return 0
    try:
        if isinstance(row, dict):
            value = row.get(key)
        else:
            value = row[key]  # type: ignore[index]
        return int(value or 0)
    except (KeyError, IndexError, TypeError, ValueError):
        return 0


def _failed_execution_lock(conn: sqlite3.Connection, now: datetime) -> dict[str, object] | None:
    # A timed-out worker can outlive its scheduler await in a different process.
    # The scheduler keeps its claim until exit. A fresh claim, however, still
    # carries the previous result, so compare both timestamps at full precision.
    row = conn.execute(
        """
        SELECT running_since, last_run_at, last_status
        FROM scheduler_jobs
        WHERE id = 'forven-scanner-hourly' AND running_since IS NOT NULL
        """
    ).fetchone()
    if row is None or not scheduler_status_failed(row["last_status"]):
        return None
    started = _parse_health_timestamp(row["running_since"])
    reported = _parse_health_timestamp(row["last_run_at"])
    if started is None or reported is None or not started <= reported <= now:
        return None
    # Public health probes must never include the raw exception or payload.
    return {
        "status": normalize_scheduler_status(row["last_status"]),
        "running_since": started.isoformat(),
        "reported_at": reported.isoformat(),
        "held_seconds": int((now - started).total_seconds()),
    }


def _manual_market_idle(state: dict, connection: sqlite3.Connection | None) -> bool:
    """A new Manual profile has no price consumer until automation starts."""
    if (state.get("market_loop_status") != "paused_manual"
            or state.get("last_price_source") != "manual_pause" or connection is None):
        return False
    try:
        if get_system_pause_state()["system_mode"] != "manual":
            return False
        # Keep the warning when an open trade or a position reservation
        # still needs monitoring. Never interpret unavailable storage as flat.
        return connection.execute(
            """SELECT 1 FROM trades WHERE UPPER(TRIM(status)) IN ('OPEN', 'PENDING')
               UNION ALL SELECT 1 FROM portfolio_positions LIMIT 1"""
        ).fetchone() is None
    except sqlite3.Error:
        return False


def _protection_health(
    state: dict, now: datetime, connection: sqlite3.Connection | None = None,
) -> tuple[dict, list[str]]:
    """Expose liveness counters only. Never publish balances, marks or trade details."""
    checked = _parse_health_timestamp(state.get("last_mark_check_at"))
    age = max(0.0, (now - checked).total_seconds()) if checked else None
    failures = _row_int(state, "mark_check_failures")
    missed = _row_int(state, "risk_write_failures")
    issues = []
    if state.get("running"):
        reference = checked or _parse_health_timestamp(state.get("started_at"))
        if failures or (reference and (now - reference).total_seconds() > 60
                        and not _manual_market_idle(state, connection)):
            issues.append("Mark price checks delayed")
        if missed:
            issues.append("Risk snapshot write delayed")
    return {"mark_check_age_seconds": age, "mark_check_failures": failures, "risk_write_failures": missed}, issues


def _runtime_health_summary(connection: sqlite3.Connection | None = None) -> dict[str, object]:
    now = datetime.now(timezone.utc)
    issues: list[str] = []
    details: dict[str, object] = {}
    from forven.control_plane.runtime_diagnostics import runtime_thread_health

    runtime_threads = runtime_thread_health()
    details["runtime_threads"] = runtime_threads
    # The scanner runs in the runtime process, so read the revision from its
    # source module rather than this process's loaded scanner.
    try:
        from forven.strategies.execution_contract import EXECUTION_RUNTIME_REVISION

        details["execution_runtime_revision"] = EXECUTION_RUNTIME_REVISION
    except Exception:  # noqa: BLE001
        details["execution_runtime_revision"] = None
    for thread in runtime_threads:
        if not thread["alive"] and not thread["expected_stop"]:
            issues.append(f"runtime thread stopped unexpectedly: {thread['name']}")

    last_progress = (
        _parse_health_timestamp(kv_get("scheduler:last_progress_at"))
        or _parse_health_timestamp(kv_get("scheduler:last_successful_tick"))
        or _parse_health_timestamp(kv_get("scheduler:last_tick_started"))
    )
    scheduler_age = None
    if last_progress is None:
        issues.append("scheduler heartbeat missing")
    else:
        scheduler_age = max(0.0, (now - last_progress).total_seconds())
        if scheduler_age > 10 * 60:
            issues.append(f"scheduler heartbeat stale ({scheduler_age:.0f}s)")
    details["scheduler_last_progress_at"] = last_progress.isoformat() if last_progress else None
    details["scheduler_age_seconds"] = scheduler_age
    daemon = kv_get("daemon_state", {})
    if isinstance(daemon, dict):
        details["protection"], protection_issues = _protection_health(daemon, now, connection)
        issues.extend(protection_issues)

    try:
        with (nullcontext(connection) if connection is not None else get_db()) as conn:
            # The original creation time survives approval, manual pauses and
            # crash recovery. Age a resumed item from its actual queue entry,
            # just as the pending-task expiry sweep does. Disabled workers
            # still own their pending rows but cannot be expected to claim them.
            queue_row = conn.execute(
                """
                SELECT
                  SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS agent_pending,
                  SUM(CASE WHEN status='running' THEN 1 ELSE 0 END) AS agent_running,
                  SUM(CASE WHEN status='pending' AND datetime(COALESCE(retry_at,
                        (SELECT updated_at FROM kv WHERE key=? || agent_tasks.id), created_at))
                        < datetime('now','-30 minutes')
                        AND NOT EXISTS (SELECT 1 FROM agents WHERE id=agent_tasks.agent_id AND enabled=0)
                      THEN 1 ELSE 0 END) AS agent_stale_pending,
                  SUM(CASE WHEN status='running' AND datetime(started_at) < datetime('now','-60 minutes') THEN 1 ELSE 0 END) AS agent_stale_running
                FROM agent_tasks
                WHERE status IN ('pending', 'running')
                """,
                (QUEUE_REENTRY_PREFIX,),
            ).fetchone()
            brain_row = conn.execute(
                """
                SELECT
                  SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS brain_pending,
                  SUM(CASE WHEN status='running' THEN 1 ELSE 0 END) AS brain_running,
                  SUM(CASE WHEN status='pending' AND datetime(COALESCE(retry_at,
                        (SELECT updated_at FROM kv WHERE key=? || tasks.id), created_at))
                        < datetime('now','-30 minutes')
                        AND NOT EXISTS (SELECT 1 FROM agents WHERE id='brain' AND enabled=0)
                      THEN 1 ELSE 0 END) AS brain_stale_pending,
                  SUM(CASE WHEN status='running' AND datetime(claimed_at) < datetime('now','-30 minutes') THEN 1 ELSE 0 END) AS brain_stale_running
                FROM tasks
                WHERE type='brain_invoke' AND status IN ('pending', 'running')
                """,
                (QUEUE_REENTRY_PREFIX + "-",),
            ).fetchone()
            job_row = conn.execute(
                """
                SELECT COUNT(*) AS long_running_jobs
                FROM scheduler_jobs
                WHERE running_since IS NOT NULL
                  AND TRIM(running_since) <> ''
                  AND datetime(running_since) < datetime('now','-60 minutes')
                """
            ).fetchone()
            failed_lock = _failed_execution_lock(conn, now)
            schedule_rows = conn.execute(
                """
                SELECT id, next_run_at, running_since
                FROM scheduler_jobs
                WHERE enabled = 1
                  AND (running_since IS NULL OR TRIM(running_since) = '')
                  AND datetime(next_run_at) <= datetime(?)
                """,
                ((now - timedelta(minutes=5)).isoformat(),),
            ).fetchall()
    except Exception as exc:
        issues.append(f"runtime DB health check failed: {exc}")
        queue_row = brain_row = job_row = failed_lock = None
        schedule_rows = []

    queue_details = {
        "agent_pending": _row_int(queue_row, "agent_pending"),
        "agent_running": _row_int(queue_row, "agent_running"),
        "agent_stale_pending": _row_int(queue_row, "agent_stale_pending"),
        "agent_stale_running": _row_int(queue_row, "agent_stale_running"),
        "brain_pending": _row_int(brain_row, "brain_pending"),
        "brain_running": _row_int(brain_row, "brain_running"),
        "brain_stale_pending": _row_int(brain_row, "brain_stale_pending"),
        "brain_stale_running": _row_int(brain_row, "brain_stale_running"),
    }
    details["queues"] = queue_details
    for key, value in queue_details.items():
        if key.endswith(("stale_pending", "stale_running")) and int(value) > 0:
            issues.append(f"{key}={value}")

    long_running_jobs = _row_int(job_row, "long_running_jobs")
    details["long_running_scheduler_jobs"] = long_running_jobs
    if long_running_jobs:
        issues.append(f"long_running_scheduler_jobs={long_running_jobs}")

    details["execution_scanner_lock_after_failure"] = failed_lock
    if failed_lock:
        issues.append(f"Execution scanner lock still held after {failed_lock['status']}")

    overdue_due_job_ids: list[str] = []
    overdue_cutoff = now - timedelta(minutes=5)
    for row in schedule_rows or []:
        try:
            running_since = str(row["running_since"] or "").strip()
            if running_since:
                continue
            next_run = _parse_health_timestamp(row["next_run_at"])
            if next_run is not None and next_run < overdue_cutoff:
                overdue_due_job_ids.append(str(row["id"]))
        except Exception:
            continue
    details["overdue_due_scheduler_jobs"] = len(overdue_due_job_ids)
    details["overdue_due_scheduler_job_ids"] = overdue_due_job_ids[:10]
    if overdue_due_job_ids:
        issues.append(f"overdue_due_scheduler_jobs={len(overdue_due_job_ids)}")

    bot_owns_runtime = os.environ.get("FORVEN_BOT_OWNS_RUNTIME", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    details["runtime_owner"] = "bot" if bot_owns_runtime else "api"
    if bot_owns_runtime:
        try:
            from forven.runtime_worker import get_bot_task_worker_status

            bot_worker = get_bot_task_worker_status()
            details["bot_task_worker"] = bot_worker
            if not bot_worker.get("fresh"):
                issues.append("bot task-worker heartbeat stale")
        except Exception as exc:
            issues.append(f"bot task-worker health failed: {exc}")
    else:
        try:
            from forven.runtime_worker import get_api_task_worker_status

            api_worker = get_api_task_worker_status()
            details["api_task_worker"] = api_worker
            if not api_worker.get("fresh"):
                issues.append("api task-worker heartbeat stale")
        except Exception as exc:
            issues.append(f"api task-worker health failed: {exc}")

    # Event-loop lag: stalls at/over the WS send timeout WILL drop live clients —
    # surface them here so a starved loop is a named issue, not a mystery disconnect.
    try:
        from forven.loop_watchdog import loop_lag_issues, loop_lag_snapshot

        details["event_loop"] = loop_lag_snapshot()
        issues.extend(loop_lag_issues())
    except Exception as exc:
        issues.append(f"event-loop watchdog unavailable: {exc}")

    return {"status": "degraded" if issues else "ok", "issues": issues, "details": details}


def health_check() -> dict[str, object]:
    # OPS-4: FORVEN_ALLOW_MAINNET is the single switch between "every mainnet
    # order is refused" and "orders spend real funds", and it used to be read
    # exactly once, deep inside exchange.hyperliquid._assert_execution_allowed —
    # a live-armed instance was indistinguishable from a testnet-only one from
    # every status surface. mainnet_arming_snapshot() is env-only and never
    # raises (it falls back to reading the var itself), so this cannot take the
    # health endpoint down.
    with kv_read_scope() as connection:
        arming = core.mainnet_arming_snapshot()
        summary = _runtime_health_summary(connection)
    return {
        "status": summary["status"],
        "time": _now(),
        **summary,
        # After the splat on purpose: a future key in _runtime_health_summary()
        # must never be able to shadow the real-money arming flag.
        "supervised_paper": supervised_paper(),
        "mainnet_armed": bool(arming.get("armed")),
        "mainnet_arming": arming,
    }


def health_check_compat() -> dict[str, object]:
    return health_check()


def get_system_status() -> dict[str, object]:
    daemon = normalize_daemon_state(write_back=True)
    state = get_system_pause_state()
    paused = bool(state.get("paused"))
    paused_at = state.get("paused_at")
    generation_paused = bool(state.get("generation_paused"))
    generation_paused_at = state.get("generation_paused_at")
    return {
        "paused": paused,
        "paused_at": str(paused_at) if paused_at else None,
        "generation_paused": generation_paused,
        "generation_paused_at": (
            str(generation_paused_at)
            if generation_paused and generation_paused_at
            else None
        ),
        "system_mode": state.get("system_mode"),
        "system_mode_at": state.get("system_mode_at"),
        "paused_manual_counts": get_paused_manual_counts(),
        "runtime_code": _extract_runtime_code_payload(daemon if isinstance(daemon, dict) else {}),
    }


def _normalize_status(value: object) -> str:
    return str(value or "").strip().lower()


def _pluralize(value: int, singular: str, plural: str | None = None) -> str:
    if value == 1:
        return f"{value} {singular}"
    return f"{value} {plural or f'{singular}s'}"


# Sidebar badges carry the ids of the items they count, so the frontend can tell
# new items from ones the operator has already seen (and never has to guess from
# a truncated key). Capped: past this many a badge reads "99+" anyway.
_NAV_ITEM_ID_LIMIT = 200


def _empty_nav_indicator() -> dict[str, object]:
    return {
        "kind": "none",
        "severity": "neutral",
        "label": "",
        "summary": "",
        "count": 0,
        "item_ids": [],
    }


def _nav_item_ids(raw_ids: list[object]) -> list[str]:
    ids: list[str] = []
    for raw in raw_ids:
        token = str(raw if raw is not None else "").strip()
        if token:
            ids.append(token)
        if len(ids) >= _NAV_ITEM_ID_LIMIT:
            break
    return ids


def _build_nav_indicator(
    kind: str,
    severity: str,
    label: str,
    summary: str,
    *,
    count: int,
    item_ids: list[object],
    danger_ids: list[object] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "kind": kind,
        "severity": severity,
        "label": label,
        "summary": summary,
        "count": int(max(0, count)),
        "item_ids": _nav_item_ids(item_ids),
    }
    if danger_ids is not None:
        payload["danger_ids"] = _nav_item_ids(danger_ids)
    return payload


def _is_live_open_trade(trade: dict[str, Any]) -> bool:
    """True only for REAL live exchange exposure.

    ``read_open_trades`` returns every OPEN row — paper AND live — so the
    "Live Trades" badge must not count paper positions (that would show, e.g.,
    12 when there are zero live positions). A row is live when its
    ``execution_type`` is 'live', or when it's a synthetic exchange-only
    position (``source='exchange'``) appended from a real HyperLiquid position
    that carries no ``execution_type``.
    """
    execution_type = str(trade.get("execution_type") or "").strip().lower()
    if execution_type == "live":
        return True
    if execution_type in {"paper", "replay"}:
        return False
    return str(trade.get("source") or "").strip().lower() == "exchange"


def _trade_id(trade: dict[str, Any]) -> object:
    return trade.get("id") or trade.get("trade_id")


def _build_live_trades_nav_indicator(open_trades: list[dict[str, Any]]) -> dict[str, object]:
    live_trades = [trade for trade in open_trades if _is_live_open_trade(trade)]
    if not live_trades:
        return _empty_nav_indicator()
    return _build_nav_indicator(
        "count",
        "info",
        str(len(live_trades)),
        f"{_pluralize(len(live_trades), 'live position')} open",
        count=len(live_trades),
        item_ids=[_trade_id(trade) for trade in live_trades],
    )


def _build_paper_trades_nav_indicator(open_trades: list[dict[str, Any]]) -> dict[str, object]:
    """Open PAPER positions — the same rows the Paper Trades page lists as open.

    (It used to count "active sessions", watching ones included, which matched
    nothing on the page and re-lit on every session state change.)
    """
    paper_trades = [
        trade
        for trade in open_trades
        if str(trade.get("execution_type") or "").strip().lower() in {"paper", "replay"}
    ]
    if not paper_trades:
        return _empty_nav_indicator()
    return _build_nav_indicator(
        "count",
        "info",
        str(len(paper_trades)),
        f"{_pluralize(len(paper_trades), 'paper position')} open",
        count=len(paper_trades),
        item_ids=[_trade_id(trade) for trade in paper_trades],
    )


def _approval_badge(count: int, item_ids: list[object]) -> dict[str, object]:
    if not count:
        return _empty_nav_indicator()
    return _build_nav_indicator(
        "count",
        "warn",
        str(count),
        f"{_pluralize(count, 'approval')} waiting",
        count=count,
        item_ids=item_ids,
    )


def _pending_approval_badge(conn: sqlite3.Connection) -> dict[str, object]:
    # Total and ids must come from one snapshot, independent of pagination.
    # Use the same deadline semantics as the approval decision itself.
    rows = conn.execute(
        f"""SELECT id, COUNT(*) OVER () AS total FROM approvals
           WHERE {PENDING_APPROVAL_SQL} AND {UNEXPIRED_APPROVAL_SQL}
           ORDER BY created_at DESC, id DESC LIMIT ?""",
        (_NAV_ITEM_ID_LIMIT,),
    ).fetchall()
    return _approval_badge(rows[0]["total"] if rows else 0, [row["id"] for row in rows])


def _build_approvals_nav_indicator(approvals: list[dict[str, Any]]) -> dict[str, object]:
    if len(approvals) >= 100 or any(item.get("expires_at") for item in approvals):
        with get_db() as conn:
            return _pending_approval_badge(conn)
    return _approval_badge(
        len(approvals), [item.get("id") or item.get("approval_id") or item.get("strategy_id") for item in approvals],
    )


def _build_ops_nav_indicator(notification_summary: dict[str, Any]) -> dict[str, object]:
    """Recent unacknowledged issues. The frontend shows only the ones the
    operator has not seen since last opening Diagnostics."""
    notification_ids = list(notification_summary.get("notification_ids") or [])
    if not notification_ids:
        return _empty_nav_indicator()

    highest_severity = _normalize_status(notification_summary.get("highest_severity"))
    severity = {
        "critical": "danger",
        "fail": "danger",
        "warn": "warn",
    }.get(highest_severity, "info")

    count = len(notification_ids)
    return _build_nav_indicator(
        "count",
        severity,
        str(count),
        f"{_pluralize(count, 'issue')} raised in the last {int(notification_summary.get('window_days') or 7)} days",
        count=count,
        item_ids=notification_ids,
        danger_ids=list(notification_summary.get("danger_ids") or []),
    )


def _running_bot_badge(conn: sqlite3.Connection) -> dict[str, object]:
    rows = conn.execute(
        "SELECT bot_id FROM bot_status WHERE LOWER(COALESCE(status, '')) = 'running'"
    ).fetchall()
    if not rows:
        return _empty_nav_indicator()
    bot_ids = [str(r["bot_id"]) for r in rows]
    return _build_nav_indicator(
        "count",
        "info",
        str(len(bot_ids)),
        f"{_pluralize(len(bot_ids), 'bot')} running",
        count=len(bot_ids),
        item_ids=bot_ids,
    )


def _build_bot_factory_nav_indicator() -> dict[str, object]:
    try:
        with get_db() as conn:
            return _running_bot_badge(conn)
    except sqlite3.Error:
        return _empty_nav_indicator()


def _build_nav_indicators(
    *,
    open_trades: list[dict[str, Any]],
    approvals: list[dict[str, Any]],
    notification_summary: dict[str, Any],
) -> dict[str, object]:
    # Keys MUST match the sidebar badge hrefs in the notification catalog
    # (forven/notification_catalog.py NAV_BADGES; the /data badge is computed
    # client-side from the SLA census). Each badge can be switched off in
    # Settings → Notifications; nothing else in the sidebar carries a number.
    return {
        "/paper-trades": _build_paper_trades_nav_indicator(open_trades),
        "/live-trades": _build_live_trades_nav_indicator(open_trades),
        "/bot-factory": _build_bot_factory_nav_indicator(),
        "/agents": _build_approvals_nav_indicator(approvals),
        "/diagnostics": _build_ops_nav_indicator(notification_summary),
    }


def _reported_flag(value: object) -> bool | None:
    """An absent or malformed status flag must not clear an operator check."""
    return value if isinstance(value, bool) else None


def _reported_balance(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return amount if math.isfinite(amount) and amount >= 0 else None


def _extract_recovery_payload(daemon: dict[str, Any]) -> dict[str, object]:
    return {
        "active": _reported_flag(daemon.get("recovery_active")),
        "status": str(daemon.get("recovery_status") or "idle"),
        "started_at": daemon.get("recovery_started_at"),
        "position_count": int(daemon.get("recovery_position_count", 0) or 0),
        "discrepancy_count": int(daemon.get("recovery_discrepancy_count", 0) or 0),
        "requires_operator": _reported_flag(daemon.get("recovery_requires_operator")),
        "batch_id": daemon.get("recovery_batch_id"),
        "summary": str(daemon.get("recovery_summary") or "").strip(),
        "open_order_count": int(daemon.get("recovery_open_order_count", 0) or 0),
        "last_checked_at": daemon.get("recovery_last_checked_at"),
        "network": daemon.get("recovery_network"),
    }


def _extract_runtime_code_payload(daemon: dict[str, Any]) -> dict[str, object]:
    current_disk = compute_runtime_code_fingerprint()
    daemon_runtime_fingerprint = str(daemon.get("runtime_code_fingerprint") or "").strip() or None
    return {
        "api_runtime_fingerprint": str(_API_RUNTIME_CODE.get("fingerprint") or ""),
        "api_runtime_captured_at": _API_RUNTIME_CODE.get("generated_at"),
        "current_disk_fingerprint": str(current_disk.get("fingerprint") or ""),
        "current_disk_checked_at": current_disk.get("generated_at"),
        "tracked_files": list(current_disk.get("files") or []),
        "api_matches_disk": (_API_RUNTIME_CODE["fingerprint"] == current_disk["fingerprint"]
                             if _API_RUNTIME_CODE.get("fingerprint") and current_disk.get("fingerprint") else None),
        "daemon_runtime_fingerprint": daemon_runtime_fingerprint,
        "daemon_runtime_captured_at": daemon.get("runtime_code_captured_at"),
        "daemon_matches_disk": (
            daemon_runtime_fingerprint == str(current_disk.get("fingerprint") or "")
            if daemon_runtime_fingerprint and current_disk.get("fingerprint")
            else None
        ),
    }


# Read-only API keys can fetch status. Task input, error logs, instructions and
# approval notes belong to the operator endpoints, even on the full heartbeat.
_HEARTBEAT_TASK_FIELDS = (
    "id", "agent_id", "type", "source", "status", "priority", "created_at",
    "started_at", "completed_at", "retry_at", "retry_count",
)
_HEARTBEAT_APPROVAL_FIELDS = (
    "id", "approval_type", "target_type", "target_id", "status", "created_at", "expires_at",
)

# What the heartbeat keeps of each paper session card: identity, state and the
# headline numbers. Trades, positions, params and diagnostics stay on
# /api/paper/sessions.
_HEARTBEAT_SESSION_FIELDS = (
    "id",
    "strategy_id",
    "strategy_name",
    "symbol",
    "timeframe",
    "status",
    "compat_kind",
    "started_at",
    "total_pnl",
    "total_pnl_pct",
    "total_trades",
    "winning_trades",
    "blocked_reason",
)


def get_shell_heartbeat() -> dict[str, object]:
    """Refresh shared state independently of task and research histories.

    Return an explicit gap for an unavailable section. An empty list of
    positions is a positive observation and must never mean a read failed.
    """
    try:
        with kv_read_scope() as conn:
            return _read_shell_heartbeat(conn)
    except sqlite3.Error:
        raise HTTPException(
            status_code=503,
            detail="Status storage is unavailable. Check Diagnostics and retry the refresh.",
        ) from None


def _read_shell_heartbeat(conn: sqlite3.Connection) -> dict[str, object]:
    from forven.api_domains import trading as trading_domain
    from forven.notifications import get_actionable_notification_summary

    unavailable: list[str] = []
    badges: dict[str, object] = {}
    result: dict[str, object] = {"unavailable": unavailable, "nav_indicators": badges}

    def read(section: str, fetch: Callable[[], Any]) -> Any:
        try:
            value = fetch()
            if section == "open_trades":
                if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
                    raise ValueError("Invalid position list")
            elif not isinstance(value, dict):
                raise ValueError("Invalid status section")
            return value
        except Exception as exc:
            core.log.warning("Heartbeat section %s unavailable (%s)", section, type(exc).__name__)
            unavailable.append(section)
            return None

    # Reconciliation can update the risk ledger. Read open trades before
    # reading the dashboard and risk views of those positions.
    trades = read("open_trades", lambda: trading_domain.read_open_trades(verify_exchange=None))
    for name, reader in (
        ("dashboard", get_dashboard),
        ("risk", get_risk),
        ("sentiment", get_sentiment),
        ("regime", get_regime),
        ("scanner_state", get_scanner_state),
    ):
        result[name] = read(name, reader)
    result["open_trades"] = trades
    if trades is not None:
        badges["/paper-trades"] = _build_paper_trades_nav_indicator(trades)
        badges["/live-trades"] = _build_live_trades_nav_indicator(trades)
    for route, fetch in (
        ("/agents", lambda: _pending_approval_badge(conn)),
        ("/bot-factory", lambda: _running_bot_badge(conn)),
        ("/diagnostics", lambda: _build_ops_nav_indicator(get_actionable_notification_summary())),
    ):
        badge = read(route, fetch)
        if badge is not None:
            badges[route] = badge
    return result


def get_system_heartbeat() -> dict[str, object]:
    """Aggregated control-plane data for the frontend refresh cycle."""
    from forven.api_domains import analytics as analytics_domain
    from forven.api_domains import data as data_domain
    from forven.api_domains import paper as paper_domain
    from forven.api_domains import tasks as tasks_domain
    from forven.api_domains import trading as trading_domain
    from forven.control_plane.approvals import get_approvals_list
    from forven.notifications import get_actionable_notification_summary

    open_trades = trading_domain.read_open_trades(verify_exchange=None)
    dashboard = get_dashboard()
    risk = get_risk()
    sentiment = get_sentiment()
    regime = get_regime()
    scanner_state = get_scanner_state()
    agent_tasks = [
        {key: task[key] for key in _HEARTBEAT_TASK_FIELDS if key in task}
        for task in tasks_domain.get_agent_tasks(include_details=False) if isinstance(task, dict)
    ]
    datasets = data_domain.get_cached_datasets_stub()
    research_metrics = analytics_domain.get_research_feed_metrics_stub()
    scans = analytics_domain.list_scanner_scans_stub()
    # Keep the shell heartbeat payload compact. Pages that need strategy or
    # session detail already fetch it from the dedicated endpoints
    # (/api/paper/sessions carries the full cards); the full cards made up
    # two thirds of a 5 MB heartbeat that the shell refreshes on every badge
    # event and never reads.
    paper_sessions = [
        {field: session.get(field) for field in _HEARTBEAT_SESSION_FIELDS}
        for session in paper_domain.get_paper_sessions()
        if isinstance(session, dict)
    ]
    strategies: list[dict[str, object]] = []
    approvals = [
        {key: approval[key] for key in _HEARTBEAT_APPROVAL_FIELDS if key in approval}
        for approval in get_approvals_list(status="pending_approval") if isinstance(approval, dict)
    ]

    try:
        notification_summary = get_actionable_notification_summary()
    except Exception:
        notification_summary = {"count": 0, "highest_severity": "info", "notification_ids": []}

    return {
        "dashboard": dashboard,
        "risk": risk,
        "sentiment": sentiment,
        "regime": regime,
        "scanner_state": scanner_state,
        "open_trades": open_trades,
        "agent_tasks": agent_tasks,
        "datasets": datasets,
        "research_metrics": research_metrics,
        "scans": scans,
        "paper_sessions": paper_sessions,
        "strategies": strategies,
        "approvals": approvals,
        "nav_indicators": _build_nav_indicators(
            open_trades=[item for item in open_trades if isinstance(item, dict)] if isinstance(open_trades, list) else [],
            approvals=[item for item in approvals if isinstance(item, dict)] if isinstance(approvals, list) else [],
            notification_summary=notification_summary if isinstance(notification_summary, dict) else {},
        ),
    }


def get_dashboard(require_account_connection: bool = False) -> dict[str, object]:
    """Aggregated overview: mode, prices, equity, risk, sentiment, trading status."""
    daemon = normalize_daemon_state(write_back=True)
    risk_state = kv_get("risk_state", {}) or {}
    daily_risk = kv_get("daily_risk", {}) or {}
    if not isinstance(daemon, dict):
        daemon = {}
    if not isinstance(risk_state, dict):
        risk_state = {}
    if not isinstance(daily_risk, dict):
        daily_risk = {}
    sentiment = kv_get("sentiment", {})
    sim_state = kv_get("simulation_state", {})
    pause_state = get_system_pause_state()
    paused = _reported_flag(pause_state.get("paused"))
    generation_paused = bool(pause_state.get("generation_paused"))
    recovery = _extract_recovery_payload(daemon)

    mode = get_execution_mode()
    allowed, reason = is_trading_allowed()
    settings_payload = core._load_settings_payload()
    exchange_name = str(settings_payload.get("exchange") or "hyperliquid").strip().lower()
    strict_hyperliquid_account = bool(require_account_connection and exchange_name == "hyperliquid")
    default_initial_capital = core._coerce_float(
        settings_payload.get("initial_capital"),
        10_000.0,
    ) or 10_000.0

    hwm = core._coerce_float(risk_state.get("high_water_mark"), 0.0) or 0.0
    drawdown_raw = risk_state.get("drawdown_pct")
    drawdown = core._coerce_float(drawdown_raw, 0.0) or 0.0
    if drawdown > 1.0:
        drawdown = drawdown / 100.0
    drawdown = min(max(drawdown, 0.0), 1.0)
    has_drawdown_snapshot = drawdown_raw is not None
    reconstructed_equity = hwm * (1 - drawdown) if hwm > 0 and has_drawdown_snapshot else 0.0

    daemon_account = daemon.get("exchange_account")
    if not isinstance(daemon_account, dict):
        daemon_account = {}

    # An observed zero is a balance. Never turn it into a previous balance or
    # the paper starting amount. Estimated values must lose the exchange stamp.
    from forven.api_domains.trading import current_account_scope

    scope = daemon_account.get("account_scope")
    degraded = daemon_account.get("degraded", False) is not False
    observed = _reported_balance(daemon_account.get("accountValue"))
    account_value = observed
    account_source = str(daemon_account.get("source") or "").strip() or None
    account_synced_at = daemon_account.get("synced_at")
    if observed is None:
        account_value = next((
            value for raw in (daemon.get("account_equity"), daily_risk.get("current_equity"),
                              reconstructed_equity, daily_risk.get("start_equity"))
            if (value := _reported_balance(raw)) is not None and value > 0
        ), 0.0)
        account_source = "estimated" if account_value else None
        account_synced_at = None

    total_margin_used = _reported_balance(daemon_account.get("totalMarginUsed"))
    withdrawable = _reported_balance(daemon_account.get("withdrawable"))
    account_network = str(daemon_account.get("network") or "").strip() or None
    should_fetch_live_account = strict_hyperliquid_account or (
        not daemon_account and account_value <= 0
    )
    if should_fetch_live_account:
        try:
            from forven.api_domains.trading import _resolve_exchange_testnet
            # EQ-BASIS-1: use the SAME books-aware aggregate the risk cycle uses.
            # A master-only get_account_value here wrote the wrong basis back into
            # daemon_state (master reserve funds are not at-risk capital when
            # direction books are enabled), silently clobbering the daemon's
            # books-only snapshot for every downstream reader.
            from forven.daemon import _book_aware_account_value

            resolved_testnet = _resolve_exchange_testnet()
            requested_at = _now()
            live_account = _book_aware_account_value(testnet=resolved_testnet)
            if (not isinstance(live_account, dict) or live_account.get("degraded", False) is not False
                    or resolved_testnet != _resolve_exchange_testnet()):
                raise ValueError("Missing account snapshot")
            live_equity = _reported_balance(live_account.get("accountValue"))
            if live_equity is None or (strict_hyperliquid_account and live_account.get("source") == "paper"):
                raise ValueError("No verified account value")
            # The daemon owns its state. Writing back the snapshot captured
            # before this request can undo recovery and erase newer book data.
            scope = live_account.get("account_scope")
            if scope and scope != current_account_scope():
                raise ValueError("Account changed during read")
            observed = account_value = live_equity
            account_network = "testnet" if resolved_testnet else "mainnet"
            account_source = str(live_account.get("source") or "").strip() or None
            degraded = False
            account_synced_at = requested_at
            total_margin_used = _reported_balance(live_account.get("totalMarginUsed"))
            withdrawable = _reported_balance(live_account.get("withdrawable", live_account.get("totalRawUsd")))
        except Exception as exc:
            if strict_hyperliquid_account:
                raise HTTPException(
                    status_code=503,
                    detail="Unable to fetch HyperLiquid wallet balance. Check the account connection and try again.",
                ) from None
            core.log.debug("Dashboard account fallback failed (%s)", type(exc).__name__)

    if observed is None and account_value <= 0 and str(mode).strip().lower() == "paper" and not strict_hyperliquid_account:
        account_value = default_initial_capital
        account_source = "paper"

    if scope and scope != current_account_scope():
        # A different wallet's balance is not even an estimate for this one.
        degraded = True
        scope = account_network = account_value = None
    if degraded:
        account_source = "estimated"
        account_synced_at = total_margin_used = withdrawable = None

    account = {
        **({"account_scope": scope} if scope else {}),
        "degraded": degraded,
        "accountValue": account_value,
        "totalMarginUsed": total_margin_used,
        "withdrawable": withdrawable,
        "network": account_network,
        "source": account_source,
        "synced_at": account_synced_at,
    }

    # execution_mode is a global label; a strategy's stage decides whether it
    # trades real money, so the header derives LIVE from these counts.
    try:
        from forven.api_domains.live_fleet import count_live_armed

        live_armed = count_live_armed()
    except Exception as exc:
        core.log.debug("Dashboard live-armed count failed: %s", exc)
        live_armed = {"strategies": None, "bots": None}

    return {
        "execution_mode": mode,
        "live_strategy_count": live_armed["strategies"],
        "live_bot_count": live_armed["bots"],
        "trading_allowed": allowed,
        "trading_reason": reason,
        "paused": paused,
        "paused_at": pause_state.get("paused_at"),
        "generation_paused": generation_paused,
        "generation_paused_at": pause_state.get("generation_paused_at"),
        "system_mode": pause_state.get("system_mode"),
        "system_mode_at": pause_state.get("system_mode_at"),
        "paused_manual_counts": get_paused_manual_counts(),
        "recovery": recovery,
        "account": account,
        "runtime_code": _extract_runtime_code_payload(daemon),
        "prices": fresh_prices(daemon),
        "prices_as_of": finite_number(daemon.get("last_tick_ts")),
        "scan_count": daemon.get("scan_count", 0),
        "daemon_running": daemon.get("running", False),
        "started_at": daemon.get("started_at"),
        "last_scan": daemon.get("last_scan"),
        "risk": {
            "kill_switch_active": _reported_flag(risk_state.get("kill_switch_active")),
            "daily_loss_halt": _reported_flag(risk_state.get("daily_loss_halt")),
            "high_water_mark": hwm,
            "drawdown_pct": drawdown if has_drawdown_snapshot else None,
        },
        "circuit_breakers": {
            "hl_price": hl_price_breaker.state.value,
            "hl_trade": hl_trade_breaker.state.value,
            "hl_account": hl_account_breaker.state.value,
        },
        "daily_risk": daily_risk,
        "sentiment": sentiment,
        "simulation_active": isinstance(sim_state, dict) and sim_state.get("active", False),
        "simulation_phase": sim_state.get("phase", "idle") if isinstance(sim_state, dict) else "idle",
        "simulation_time": sim_state.get("current_time", "") if isinstance(sim_state, dict) else "",
        "simulation_progress": sim_state.get("progress", 0) if isinstance(sim_state, dict) else 0,
        "simulation_prices": sim_state.get("prices", {}) if isinstance(sim_state, dict) else {},
    }


def get_regime() -> dict[str, object]:
    result = {}
    for asset in ("BTC", "ETH", "SOL"):
        cached = kv_get(f"regime:{asset}")
        if cached:
            since = kv_get(f"regime:{asset}:since") or {}
            result[asset] = {
                "regime": cached.get("regime", "UNKNOWN"),
                "confidence": cached.get("confidence", 0),
                "adx": cached.get("adx", 0),
                "ema_alignment": cached.get("ema_alignment", "mixed"),
                "atr_ratio": cached.get("atr_ratio", 1.0),
                "rsi": cached.get("rsi", 50),
                # epoch seconds of the last label flip (None = not yet observed)
                "since": since.get("since") if since.get("regime") == cached.get("regime") else None,
                "asset": asset,
            }
    return result


_REGIME_SERIES_CACHE: dict[tuple, tuple[float, dict]] = {}
_REGIME_SERIES_TTL_SECONDS = 300
_REGIME_SERIES_WARMUP_BARS = 260


def get_regime_series(symbol: str, timeframe: str = "1h", bars: int = 1000) -> dict[str, object]:
    """Per-bar causal regime labels over the tail of a lake series, compressed
    to contiguous segments for chart shading. Same classifier the backtest,
    the trade stamp, and the entry gate use — no hindsight labels."""
    import time as _time

    import pandas as pd

    from forven.data import load_parquet

    bars = max(100, min(int(bars or 1000), 3000))
    timeframe = str(timeframe or "1h").strip() or "1h"
    raw = str(symbol or "").strip().upper().replace("/", "-")
    if not raw:
        return {"symbol": symbol, "timeframe": timeframe, "segments": []}

    cache_key = (raw, timeframe, bars)
    cached = _REGIME_SERIES_CACHE.get(cache_key)
    if cached and _time.time() - cached[0] < _REGIME_SERIES_TTL_SECONDS:
        return cached[1]

    candidates = [raw] if "-" in raw else [raw + sfx for sfx in ("-USDT", "-USD", "-USDC")] + [raw]
    df = None
    resolved = None
    for candidate in candidates:
        loaded = load_parquet(candidate, timeframe)
        if loaded is not None and not loaded.empty and "timestamp" in loaded.columns:
            df = loaded
            resolved = candidate
            break
    if df is None:
        payload = {"symbol": raw, "timeframe": timeframe, "segments": []}
        _REGIME_SERIES_CACHE[cache_key] = (_time.time(), payload)
        return payload

    # Extra warmup bars so the returned window carries real labels, not the
    # classifier's <210-bar RANGE_BOUND default.
    tail = df.tail(bars + _REGIME_SERIES_WARMUP_BARS).reset_index(drop=True)
    from forven.strategies.backtest import _precompute_regimes

    labels = _precompute_regimes(tail)
    ts = pd.to_datetime(tail["timestamp"], utc=True, errors="coerce")
    start = max(0, len(tail) - bars)

    segments: list[dict] = []
    for i in range(start, len(tail)):
        stamp = ts.iloc[i]
        if pd.isna(stamp):
            continue
        label = str(labels.iloc[i])
        if segments and segments[-1]["regime"] == label:
            segments[-1]["end"] = stamp.isoformat()
        else:
            segments.append({"start": stamp.isoformat(), "end": stamp.isoformat(), "regime": label})

    payload = {
        "symbol": raw,
        "series": resolved,
        "timeframe": timeframe,
        "bars": min(bars, max(0, len(tail) - start)),
        "segments": segments,
    }
    _REGIME_SERIES_CACHE[cache_key] = (_time.time(), payload)
    return payload


def get_risk() -> dict[str, object]:
    payload = get_risk_status()
    # REGIME-GATE-1: the Risk page's gate panel rides on the existing risk
    # payload (one fetch). Best-effort — gate telemetry must never take down
    # the risk endpoint.
    try:
        from forven.regime_gate import get_regime_gate_status

        payload["regime_gate"] = get_regime_gate_status()
    except Exception:
        payload["regime_gate"] = None
    return payload


def get_sentiment() -> dict[str, object]:
    return kv_get("sentiment", {})


def get_equity_history() -> dict[str, object]:
    from forven.trade_accounting import install_report_clock, report_totals, reported_trades_sql

    reports = reported_trades_sql(
        "id, closed_at",
        "WHERE UPPER(status)='CLOSED' AND LOWER(execution_type)='live' AND report_utc(closed_at)<report_utc(?)",
    )
    with get_db() as conn:
        install_report_clock(conn)
        closes = conn.execute(
            f"SELECT closed_at, net AS pnl_usd FROM ({reports}) ORDER BY report_utc(closed_at), id",
            (datetime.now(timezone.utc).isoformat(),),
        ).fetchall()

    rows = [row for row in closes if row["pnl_usd"] is not None]
    total_pnl = math.fsum(row["pnl_usd"] for row in rows)
    coverage = report_totals(len(closes), len(rows), total_pnl, digits=2)
    if not rows:
        return {"base": 0, "curve": [], **coverage}

    # Prefer the live account equity to derive the base so the curve's
    # endpoint matches the actual exchange balance.
    daemon = normalize_daemon_state(write_back=False)
    if not isinstance(daemon, dict):
        daemon = {}
    daemon_account = daemon.get("exchange_account")
    if not isinstance(daemon_account, dict):
        daemon_account = {}
    account_value = core._coerce_float(daemon_account.get("accountValue"), 0.0) or 0.0
    if account_value <= 0:
        account_value = core._coerce_float(daemon.get("account_equity"), 0.0) or 0.0

    if account_value > 0:
        base = round(account_value - total_pnl, 2)
    else:
        daily = kv_get("daily_risk", {})
        base = daily.get("start_equity", 1000)

    curve = []
    cumulative = 0.0
    for row in rows:
        pnl = row["pnl_usd"]
        cumulative += pnl
        curve.append(
            {
                "time": row["closed_at"],
                "value": round(base + cumulative, 2),
                "pnl": round(pnl, 2),
            }
        )

    if curve:
        curve.append(
            {
                "time": _now(),
                "value": round(base + cumulative, 2),
                "pnl": 0,
                "is_current": True,
            }
        )

    return {"base": base, "curve": curve, **coverage}


def get_scanner_state() -> dict[str, object]:
    return kv_get("scanner_state", {})


__all__ = [
    "get_dashboard",
    "get_equity_history",
    "get_regime",
    "get_risk",
    "get_scanner_state",
    "get_sentiment",
    "get_shell_heartbeat",
    "get_system_heartbeat",
    "get_system_status",
    "health_check",
    "health_check_compat",
    "root",
]
