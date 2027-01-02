"""Scheduler — cron and interval job execution.

Runs as an in-process background loop inside the FastAPI backend (started in the
API lifespan, under the single runtime-worker lock), gated on the Tauri app being
open — there are no 24/7 OS services. Supports:
- Cron expressions (via croniter)
- Interval (every N milliseconds)
- Job types: shell commands, brain_invoke, scanner_run, scanner_signal_run
"""

import asyncio
import concurrent.futures
import contextvars
import functools
import json
import logging
import math
import os
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from croniter import croniter

from forven.model_routing import get_default_model_for_provider
from forven.db import create_pending_task, get_db, init_runtime_db, is_user_active, kv_get, kv_set, kv_set_many_best_effort, log_activity, reap_long_running_agent_tasks, recover_stale_running_tasks
from forven.system_pause import is_autonomy_paused, is_generation_paused
from forven.throughput_policy import THROUGHPUT_DEFAULTS
from forven.task_timeouts import coerce_stale_recovery_minutes, recommended_agent_reaper_timeout_minutes, recommended_stale_recovery_minutes


log = logging.getLogger("forven.scheduler")

_after_backup: Callable[[], None] | None = None
_refresh_live_attribution: Callable[[], dict] | None = None
_replay_live_engine: Callable[[], int] | None = None


def on_scheduled_backup(callback: Callable[[], None] | None) -> None:
    """Runtime owners may submit optional work after a durable local snapshot."""
    global _after_backup
    _after_backup = callback


def on_live_attribution(callback: Callable[[], dict] | None) -> None:
    """Let the runtime supply the report builder without importing the analytics stack."""
    global _refresh_live_attribution
    _refresh_live_attribution = callback


def on_live_engine_replay(callback: Callable[[], int] | None) -> None:
    """The runtime supplies the replay worker. The scheduler never owns approvals."""
    global _replay_live_engine
    _replay_live_engine = callback


_PROBATION_WATCHDOG_JOB_ID = "forven-probation-watchdog"
_PROBATION_COST_VERIFY_JOB_ID = "forven-probation-cost-verify"
_PROBATION_COST_VERIFY_TIMEOUT = 180
_LIVE_ATTRIBUTION_JOB_ID = "forven-live-attribution"
_LIVE_REPLAY_JOB_ID = "forven-live-engine-replay"
_PROBATION_LIVE_TIMEOUT = 300
_PROBATION_PAPER_TIMEOUT = 1200

_DEFAULT_JOB_IDS = {
    "forven-strategy-creation",
    "forven-testing-cycle",
    "forven-paper-graduation",
    "forven-risk-audit",
    "forven-decay-tracker",
    "forven-weekly-review",
    "forven-regime-update",
    "forven-regime-gate-mtm",
    "forven-slippage-monitor",
    # SEED-DRIFT-1: these were seeded but missing from this allowlist, so
    # every reconcile_forven_jobs run silently DELETED them (the testnet harness
    # and exec-quality watchdog quietly stopped running until the next reseed).
    # forven-live-graduation-scan (LIVE-LOOP-1) was a later instance of the same
    # defect: seeded by seed_forven_jobs, reaped by the very next reconcile, so
    # the paper->live recommender never stayed on its daily schedule.
    "forven-exec-quality-watchdog",
    "forven-testnet-harness",
    "forven-live-graduation-scan",
    "forven-probation-watchdog",
    "forven-probation-cost-verify",
    _LIVE_ATTRIBUTION_JOB_ID,
    _LIVE_REPLAY_JOB_ID,
    "forven-scanner-signal",
    "forven-scanner-hourly",
    "forven-recalibration",
    "forven-daily-learning",
    "forven-orphan-type-scan",
    "forven-decay-kill-switch",
    "forven-reconcile-sweep",
    "forven-source-reconciliation",
    "forven-market-data-collect",
    "forven-funding-history-reconcile",
    "forven-data-sla-collector",
    "forven-data-oi-collect",
    "forven-data-funding-collect",
    "forven-data-bv-backfill",
    "forven-overnight-summary",
    "forven-weekly-funnel-report",
    "forven-xs-momentum-paper",
    "forven-data-lsr-collect",
    "forven-data-taker-collect",
    "forven-data-liquidation-collect",
    "forven-data-fng-collect",
    "forven-data-macro-collect",
    "forven-data-btcdom-collect",
    "forven-data-basis-collect",
    "forven-data-hl-venue-collect",
    "forven-quant-skills-consolidation",
    "forven-stale-triage",
    "forven-auto-intake",
    "forven-wal-checkpoint",
    "forven-db-maintenance",
    # HARDEN-DATA-OPS (no-backup-before-destructive-migration): nothing was
    # taking a periodic copy of the DB that holds every trade, position, verdict
    # and equity record. Listed here as well as in seed_forven_jobs — SEED-DRIFT-1
    # above is exactly this omission, and it has silently deleted seeded jobs twice.
    "forven-db-backup",
    # 2026-10 gate plan: paper-pool retirement + queue admission (forven.paper_pool).
    "forven-paper-pool-tick",
    "forven-gauntlet-step-loop",
    "forven-phantom-sweep",
    "forven-param-optimization",
}

# PROPR-1: the Propr mirror job exists only while the hidden Propr flag is
# on, so the scheduler page leaks nothing while it's off. reconcile_forven_jobs
# removes it when the flag is later disabled and restores it when re-enabled.
_PROPR_JOB_IDS = {
    "forven-propr-mirror",
}


def _propr_on() -> bool:
    try:
        from forven.config import propr_enabled

        return bool(propr_enabled())
    except Exception:
        return False


def _default_job_ids() -> set[str]:
    ids = set(_DEFAULT_JOB_IDS)
    if _propr_on():
        ids |= _PROPR_JOB_IDS
    return ids


# P1-5: Unified timeout source of truth.
# Agent task timeout MUST exceed evolution testing timeout to prevent orphaned runs.
_EVOLUTION_TESTING_TIMEOUT_SECONDS = 20 * 60  # 20 min — evolution backtests
_AGENT_TASK_TIMEOUT_MINUTES = 25  # 25 min — must exceed evolution timeout
_JOB_RUNNING_STALE_SECONDS = _AGENT_TASK_TIMEOUT_MINUTES * 60  # derived, not independent
_STALE_RECOVERY_MINUTES = 7
_SCANNER_JOB_TIMEOUT_SECONDS = 180
# Creation includes a multi-market study before it queues any tasks. Give
# it its own bounded worker and keep the scheduler claim longer than the study.
_STRATEGY_CREATION_TIMEOUT_SECONDS = 180
_SCANNER_TIME_BUDGET_FRACTION = 0.8
_USER_PRIORITY_MAX_DEFER_SECONDS = 120

# Clamp the operational defaults to the true agent runtime window so stale
# recovery cannot requeue work that is still within its allowed execution time.
_AGENT_TASK_TIMEOUT_MINUTES = recommended_agent_reaper_timeout_minutes()
_JOB_RUNNING_STALE_SECONDS = _AGENT_TASK_TIMEOUT_MINUTES * 60
_STALE_RECOVERY_MINUTES = recommended_stale_recovery_minutes()
_DATA_MANAGER_JOB_TIMEOUT_SECONDS = 60
_DAILY_LEARNING_HARD_TIMEOUT_SECONDS = 120

# The SLA collector (forven/dataeng/collector.py): one job keeps every stored
# series inside its freshness SLA. Its tick stops at
# min(collector.max_tick_seconds, timeout - 30 s), so it always returns before
# the scheduler would abandon the thread.
_DATA_SLA_COLLECTOR_JOB_ID = "forven-data-sla-collector"
_DATA_SLA_COLLECT_TIMEOUT_SECONDS = 180

_DATA_MANAGER_TIMEOUT_DEFAULTS = {
    "data_sla_collect": float(_DATA_SLA_COLLECT_TIMEOUT_SECONDS),
    "data_manager_collect_oi": 180.0,
    "data_manager_collect_funding": 180.0,
    "data_manager_collect_lsr": 120.0,
    "data_manager_collect_taker": 120.0,
    "data_manager_collect_liquidation": 120.0,
    "data_manager_collect_fng": 120.0,
    "data_manager_collect_macro": 180.0,
    "data_manager_collect_btcdom": 120.0,
    "data_manager_collect_basis": 120.0,
    "hl_venue_collect": 180.0,
}

# Job kinds the SLA collector replaced: the OHLCV keep-alive, the Data Engine
# catch-up and the implied-vol collect. Their rows are disabled by
# migrate_data_sla_collector (and reaped by reconcile_forven_jobs); a row left
# enabled on a half-migrated database runs as a logged no-op.
_RETIRED_DATA_JOB_KINDS = frozenset({"data_manager_collect_ohlcv", "data_engine_catchup", "data_manager_collect_iv"})
_RETIRED_DATA_JOB_IDS = ("forven-data-ohlcv-keepalive", "forven-data-engine-catchup", "forven-data-iv-collect")
_RETIRED_DEFAULT_JOB_IDS = {
    *_RETIRED_DATA_JOB_IDS,
    "forven-basket-funding-carry",
    "forven-capital-slot-dedupe",
    "forven-coding-daily",
    "forven-crucible-discovery",
    "forven-crucible-planner",
    "forven-hypothesis-promotion-loop",
    "forven-hypothesis-revisit-pass",
    "forven-hypothesis-unstarted-ageout",
    "forven-hypothesis-verdict-loop",
    "forven-ideation-daily",
    "forven-portfolio-allocation",
    "forven-universe-books",
}
_HL_FUNDING_JOB_NAME = "Hyperliquid Funding Snapshot"

_DATA_MANAGER_JOB_PAYLOAD_DEFAULTS: dict[str, dict[str, object]] = {
    _DATA_SLA_COLLECTOR_JOB_ID: {"kind": "data_sla_collect", "timeout_seconds": _DATA_SLA_COLLECT_TIMEOUT_SECONDS},
    "forven-data-oi-collect": {"kind": "data_manager_collect_oi", "timeout_seconds": 180},
    "forven-data-funding-collect": {"kind": "data_manager_collect_funding", "timeout_seconds": 180},
    "forven-data-lsr-collect": {"kind": "data_manager_collect_lsr", "timeout_seconds": 120},
    "forven-data-taker-collect": {"kind": "data_manager_collect_taker", "timeout_seconds": 120},
    "forven-data-liquidation-collect": {"kind": "data_manager_collect_liquidation", "timeout_seconds": 120},
    "forven-data-fng-collect": {"kind": "data_manager_collect_fng", "timeout_seconds": 120},
    "forven-data-macro-collect": {"kind": "data_manager_collect_macro", "timeout_seconds": 180},
    "forven-data-btcdom-collect": {"kind": "data_manager_collect_btcdom", "timeout_seconds": 120},
    "forven-data-basis-collect": {"kind": "data_manager_collect_basis", "timeout_seconds": 120},
    "forven-data-hl-venue-collect": {"kind": "hl_venue_collect", "timeout_seconds": 180},
}

# Jobs that can be deferred when a user is actively running tests.
# Critical jobs (scanner-hourly, risk-audit, slippage-monitor) still run.
_DEFERRABLE_JOBS = {
    "forven-strategy-creation",
    "forven-testing-cycle",
    "forven-paper-graduation",
    "forven-decay-tracker",
    "forven-weekly-review",
    "forven-recalibration",
    "forven-daily-learning",
    "forven-orphan-type-scan",
    "forven-quant-skills-consolidation",
}
_GENERATION_JOB_IDS = {
    "forven-strategy-creation",
    "forven-testing-cycle",
    "forven-auto-intake",
}
# Jobs that CREATE new work — blocked when pipeline is saturated.
# Testing is NOT included because it DRAINS the backlog.
_PIPELINE_INTAKE_JOB_IDS = {
    "forven-strategy-creation",
    "forven-auto-intake",
}
# Backpressure gates only jobs that CREATE work. The scanner jobs
# (forven-scanner-signal / forven-scanner-hourly) are deliberately exempt:
# scanner-hourly manages open paper positions (exits/stops) and must keep
# running during failure storms.
_AUTONOMY_BACKPRESSURE_JOB_IDS = set(_PIPELINE_INTAKE_JOB_IDS)
_AUTONOMY_BACKPRESSURE_LOOKBACK_MINUTES = 120
_AUTONOMY_PENDING_TASK_LIMIT = 20
_AUTONOMY_RECENT_FAILURE_LIMIT = 12
_AUTONOMY_DB_LOCK_FAILURE_LIMIT = 3
_RESTART_RECOVERY_ERROR_LIKE = "recovered after process restarted%"
_BACKGROUND_SCHEDULER_JOB_KINDS = {
    # Each has a separate scheduler claim; execution also keeps run_scan's
    # single-flight guard. Slow scans must not delay every other due job.
    "scanner_run",
    "scanner_signal_run",
    "propr_mirror_tick",
    "probation_tick",
    "probation_cost_verify",
    "live_attribution",
    "live_engine_replay",
    "strategy_creation",
    "evolution_testing",
    # Graduation ends with a research-recovery sweep that may re-certify every
    # research-only strategy when none promotes. Keep that unbounded, CPU/DB-
    # heavy work off the inline due-job drain so it cannot hold the critical
    # execution scanner behind it.
    "evolution_graduation",
    "param_optimization",
    "data_manager_backfill",
    # The claim below serializes the two disk-heavy tasks without holding
    # other due jobs behind a backup or retention sweep.
    "db_backup",
    "db_maintenance",
    "data_manager_collect_basis",  # discovery and venue requests can outlast a scheduler tick
    "data_manager_collect_oi",
    "data_sla_collect",  # network-heavy collection tick: must run concurrently, not
    # inline — inline a slow/hung run blocks the due-job loop and holds up every
    # other inline job behind it (scanner, phantom recovery, validation cycle).
    "gauntlet_step_loop",
}
_SCHEDULER_BACKGROUND_TASKS: set[asyncio.Task] = set()
_SCHEDULER_BACKGROUND_JOB_IDS: set[str] = set()


def _job_has_live_background_task(job_id: str) -> bool:
    """True while a not-yet-done asyncio task is actually running this background job.

    Lets stale-lock recovery tell "a live task owns this lock" (trust it) from "the
    in-memory flag leaked but nothing is running" (force-recover) — without this, a
    background job whose task crashed before clearing its DB lock would be skipped by
    recovery forever and never run again (e.g. the gauntlet step-loop silently stops).
    """
    name = f"forven-scheduler-job:{job_id}"
    return any((not t.done()) and t.get_name() == name for t in _SCHEDULER_BACKGROUND_TASKS)

# --- Zombie worker-thread tracking (B-30) -----------------------------------
# Python cannot kill a worker thread when a sync job hits its await timeout —
# the thread keeps running after wait_for gives up. Releasing the scheduler
# lock at that point lets the next due tick start a SECOND copy of the same
# job (e.g. tick_active_gauntlet_workflows) while the first thread is still
# alive — self-inflicted double execution. We therefore track the still-alive
# ("zombie") threads per job id; while any is alive the DB lock is kept, the
# tick loop refuses to re-claim, and stale-lock recovery skips the job. The
# lock is released by a done_callback the moment the thread actually exits
# (or implicitly on app restart, when the thread is gone with the process).
_CURRENT_SCHEDULER_JOB_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "forven_current_scheduler_job_id", default=None
)
_ZOMBIE_JOB_THREADS: dict[str, list[concurrent.futures.Future]] = {}
_ZOMBIE_LOCKED_JOB_IDS: dict[str, str | None] = {}  # job id -> original running_since claim
_ZOMBIE_JOB_THREADS_LOCK = threading.Lock()


def _job_has_live_zombie_threads(job_id: str) -> bool:
    """True while a timed-out worker thread for this job is still running."""
    with _ZOMBIE_JOB_THREADS_LOCK:
        futures = [f for f in _ZOMBIE_JOB_THREADS.get(job_id, []) if not f.done()]
        if futures:
            _ZOMBIE_JOB_THREADS[job_id] = futures
            return True
        _ZOMBIE_JOB_THREADS.pop(job_id, None)
        return False


def _release_job_lock_after_worker_exit(job_id: str, claimed_at: str | None) -> None:
    """Arm the worker's release only after committing the attempted due slot."""
    with _ZOMBIE_JOB_THREADS_LOCK:
        _ZOMBIE_LOCKED_JOB_IDS[job_id] = claimed_at
    # A fast worker may have already run its done callback during the write.
    _reap_zombie_job_threads(job_id)


def _reap_zombie_job_threads(job_id: str) -> None:
    """done_callback target: drop finished zombie futures and, once the last
    one for a zombie-locked job has exited, release the scheduler DB lock."""
    with _ZOMBIE_JOB_THREADS_LOCK:
        futures = [f for f in _ZOMBIE_JOB_THREADS.get(job_id, []) if not f.done()]
        if futures:
            _ZOMBIE_JOB_THREADS[job_id] = futures
            return
        _ZOMBIE_JOB_THREADS.pop(job_id, None)
        if job_id not in _ZOMBIE_LOCKED_JOB_IDS:
            return
        claimed_at = _ZOMBIE_LOCKED_JOB_IDS.pop(job_id)
    try:
        with get_db() as conn:
            released = conn.execute(
                "UPDATE scheduler_jobs SET running_since = NULL "
                "WHERE id = ? AND (? IS NULL OR running_since = ?)",
                (job_id, claimed_at, claimed_at),
            )
            if not released.rowcount:
                return
        log.warning(
            "Released scheduler lock for %s — zombie worker thread finally exited",
            job_id,
        )
    except Exception:
        log.exception("Failed to release zombie-held scheduler lock for %s", job_id)


def _register_zombie_sync_job_thread(cfut: concurrent.futures.Future) -> None:
    """Record a still-running worker thread after its await timed out."""
    job_id = _CURRENT_SCHEDULER_JOB_ID.get()
    if not job_id or cfut.done():
        return
    with _ZOMBIE_JOB_THREADS_LOCK:
        _ZOMBIE_JOB_THREADS.setdefault(job_id, []).append(cfut)
    log.warning(
        "Job %s: worker thread survived its timeout — tracking as zombie; "
        "the scheduler lock stays held until the thread exits",
        job_id,
    )

    def _on_done(done_future: concurrent.futures.Future) -> None:
        try:
            exc = done_future.exception()
        except Exception:
            exc = None
        if exc is not None:
            log.warning(
                "Zombie worker thread for job %s finished with error: %s", job_id, exc
            )
        else:
            log.info("Zombie worker thread for job %s finished", job_id)
        _reap_zombie_job_threads(job_id)

    cfut.add_done_callback(_on_done)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _coerce_bool(value, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on", "y"}:
            return True
        if normalized in {"0", "false", "no", "off", "n"}:
            return False
    return default


def _coerce_int(value, default: int, lower: int, upper: int) -> int:
    if value is None:
        return default
    try:
        parsed = int(float(str(value).strip()))
    except Exception:
        parsed = default
    return max(lower, min(upper, parsed))


def _load_runtime_scheduler_tuning() -> dict[str, int | bool]:
    raw = kv_get("forven:settings", {})
    settings = raw if isinstance(raw, dict) else {}
    return {
        "throughput_auto_scheduler_control": _coerce_bool(
            settings.get("throughput_auto_scheduler_control"),
            True,
        ),
        # Fallbacks come from the shared single-source constants (they used to be
        # hardcoded 15/15/5 here — dead in practice, since startup seeding persists
        # the api_core defaults into KV, but drift-prone for the settings UI).
        "ideation_interval_minutes": _coerce_int(
            settings.get("ideation_interval_minutes"),
            THROUGHPUT_DEFAULTS["ideation_interval_minutes"],
            1,
            1440,
        ),
        "coding_interval_minutes": _coerce_int(
            settings.get("coding_interval_minutes"),
            THROUGHPUT_DEFAULTS["coding_interval_minutes"],
            1,
            1440,
        ),
        "testing_interval_minutes": _coerce_int(
            settings.get("testing_interval_minutes"),
            THROUGHPUT_DEFAULTS["testing_interval_minutes"],
            1,
            1440,
        ),
        "graduation_interval_minutes": _coerce_int(
            settings.get("graduation_interval_minutes"),
            THROUGHPUT_DEFAULTS["graduation_interval_minutes"],
            1,
            10080,
        ),
        "scanner_signal_interval_minutes": _coerce_int(
            settings.get("scanner_signal_interval_minutes"),
            5,
            1,
            1440,
        ),
        "scanner_execution_interval_minutes": _coerce_int(
            settings.get("scanner_execution_interval_minutes"),
            15,
            1,
            1440,
        ),
        "gauntlet_step_loop_interval_minutes": _coerce_int(
            settings.get("gauntlet_step_loop_interval_minutes"),
            1,
            1,
            60,
        ),
        "gauntlet_step_loop_max_workflows": _coerce_int(
            settings.get("gauntlet_step_loop_max_workflows"),
            50,
            1,
            200,
        ),
    }


def _load_runtime_task_timeout_settings() -> dict[str, int]:
    from forven.gauntlet.settings import step_stale_minutes

    raw_settings = kv_get("forven:settings", {})
    settings = raw_settings if isinstance(raw_settings, dict) else {}
    raw_stale_minutes = (
        settings.get("task_stale_recovery_minutes")
        or settings.get("stale_recovery_minutes")
        or settings.get("agent_task_stale_minutes")
    )
    return {
        "agent_task_timeout_minutes": recommended_agent_reaper_timeout_minutes(settings),
        "gauntlet_stale_minutes": step_stale_minutes(kv_get("forven:pipeline:settings", {}), settings),
        "stale_recovery_minutes": coerce_stale_recovery_minutes(
            raw_stale_minutes,
            settings=settings,
        ),
    }


def _runtime_interval_expr(minutes: int) -> str:
    return str(max(1, int(minutes)) * 60 * 1000)


def _autonomy_backpressure_status() -> tuple[bool, str]:
    """Return whether autonomous intake should pause due to unhealthy queues."""
    failure_expr = f"-{_AUTONOMY_BACKPRESSURE_LOOKBACK_MINUTES} minutes"
    with get_db() as conn:
        agent_pending_running = conn.execute(
            "SELECT COUNT(*) AS c FROM agent_tasks WHERE status IN ('pending', 'running')"
        ).fetchone()
        brain_pending_running = conn.execute(
            "SELECT COUNT(*) AS c FROM tasks WHERE status IN ('pending', 'running')"
        ).fetchone()
        recent_failed_agents = conn.execute(
            """
            SELECT COUNT(*) AS c
            FROM agent_tasks
            WHERE status = 'failed'
              AND datetime(COALESCE(completed_at, started_at, created_at)) >= datetime('now', ?)
              AND LOWER(COALESCE(error, '')) NOT LIKE ?
            """,
            (failure_expr, _RESTART_RECOVERY_ERROR_LIKE),
        ).fetchone()
        recent_failed_brain = conn.execute(
            """
            SELECT COUNT(*) AS c
            FROM tasks
            WHERE status = 'failed'
              AND datetime(COALESCE(completed_at, claimed_at, created_at)) >= datetime('now', ?)
              AND LOWER(COALESCE(error, '')) NOT LIKE ?
            """,
            (failure_expr, _RESTART_RECOVERY_ERROR_LIKE),
        ).fetchone()
        recent_db_lock_failures = conn.execute(
            """
            SELECT
                COALESCE((
                    SELECT COUNT(*)
                    FROM agent_tasks
                    WHERE status = 'failed'
                      AND datetime(COALESCE(completed_at, started_at, created_at)) >= datetime('now', ?)
                      AND LOWER(COALESCE(error, '')) LIKE '%database is lock%'
                ), 0)
                +
                COALESCE((
                    SELECT COUNT(*)
                    FROM tasks
                    WHERE status = 'failed'
                      AND datetime(COALESCE(completed_at, claimed_at, created_at)) >= datetime('now', ?)
                      AND LOWER(COALESCE(error, '')) LIKE '%database is lock%'
                ), 0)
                AS c
            """,
            (failure_expr, failure_expr),
        ).fetchone()

    agent_backlog = int(agent_pending_running["c"] if agent_pending_running else 0)
    brain_backlog = int(brain_pending_running["c"] if brain_pending_running else 0)
    failed_agents = int(recent_failed_agents["c"] if recent_failed_agents else 0)
    failed_brain = int(recent_failed_brain["c"] if recent_failed_brain else 0)
    lock_failures = int(recent_db_lock_failures["c"] if recent_db_lock_failures else 0)

    if lock_failures >= _AUTONOMY_DB_LOCK_FAILURE_LIMIT:
        return True, (
            "Autonomy backpressure: recent SQLite lock failures detected "
            f"({lock_failures} in {_AUTONOMY_BACKPRESSURE_LOOKBACK_MINUTES}m)"
        )
    if agent_backlog >= _AUTONOMY_PENDING_TASK_LIMIT:
        return True, f"Autonomy backpressure: agent task backlog elevated ({agent_backlog} pending/running)"
    if brain_backlog >= _AUTONOMY_PENDING_TASK_LIMIT:
        return True, f"Autonomy backpressure: brain task backlog elevated ({brain_backlog} pending/running)"
    if failed_agents >= _AUTONOMY_RECENT_FAILURE_LIMIT:
        return True, (
            "Autonomy backpressure: recent agent-task failures elevated "
            f"({failed_agents} in {_AUTONOMY_BACKPRESSURE_LOOKBACK_MINUTES}m)"
        )
    if failed_brain >= _AUTONOMY_RECENT_FAILURE_LIMIT:
        return True, (
            "Autonomy backpressure: recent brain-task failures elevated "
            f"({failed_brain} in {_AUTONOMY_BACKPRESSURE_LOOKBACK_MINUTES}m)"
        )
    return False, ""


def _defer_tracker_key(job_id: str) -> str:
    return f"forven:scheduler:deferring:{job_id}"


def _clear_user_priority_defer(job_id: str) -> None:
    kv_set(_defer_tracker_key(job_id), None)


def _should_defer_job_for_user_activity(job_id: str, now: datetime) -> tuple[bool, int]:
    """Return (should_defer, elapsed_seconds_since_first_defer)."""
    if job_id not in _DEFERRABLE_JOBS:
        return False, 0

    key = _defer_tracker_key(job_id)
    defer_since_raw = kv_get(key)
    defer_since = _parse_iso_datetime(str(defer_since_raw or "").strip())
    if defer_since is None:
        kv_set(key, now.isoformat())
        return True, 0

    elapsed = max(0, int((now - defer_since).total_seconds()))
    if elapsed < _USER_PRIORITY_MAX_DEFER_SECONDS:
        return True, elapsed

    _clear_user_priority_defer(job_id)
    return False, elapsed


def runtime_scheduler_overrides() -> dict[str, tuple[str, str]]:
    """Cadences controlled by the current throughput settings."""
    tuning = _load_runtime_scheduler_tuning()
    if not bool(tuning.get("throughput_auto_scheduler_control")):
        return {}

    return {
        "forven-strategy-creation": ("interval", _runtime_interval_expr(int(tuning["ideation_interval_minutes"]))),
        "forven-testing-cycle": ("interval", _runtime_interval_expr(int(tuning["testing_interval_minutes"]))),
        "forven-paper-graduation": ("interval", _runtime_interval_expr(int(tuning["graduation_interval_minutes"]))),
        "forven-scanner-signal": ("interval", _runtime_interval_expr(int(tuning["scanner_signal_interval_minutes"]))),
        "forven-scanner-hourly": ("interval", _runtime_interval_expr(int(tuning["scanner_execution_interval_minutes"]))),
    }


def _apply_runtime_scheduler_overrides() -> int:
    """Apply settings-driven scheduler cadence overrides to existing jobs."""
    overrides = runtime_scheduler_overrides()
    if not overrides:
        return 0
    updated = 0
    with get_db() as conn:
        for job_id, (schedule_type, schedule_expr) in overrides.items():
            # A disabled legacy job may be fenced by a new owner. Changing a
            # claimed due slot also prevents its worker from releasing it.
            row = conn.execute(
                """SELECT schedule_type, schedule_expr, timezone, next_run_at FROM scheduler_jobs
                   WHERE id=? AND enabled=1 AND COALESCE(TRIM(running_since),'')=''""",
                (job_id,),
            ).fetchone()
            if not row:
                continue
            current_type = str(row["schedule_type"] or "").strip().lower()
            current_expr = str(row["schedule_expr"] or "").strip()
            if current_type == schedule_type and current_expr == schedule_expr:
                continue
            timezone_name = str(row["timezone"] or "UTC")
            next_run = _compute_next_run(schedule_type, schedule_expr, timezone_name, job_id=job_id)
            cursor = conn.execute(
                """UPDATE scheduler_jobs SET schedule_type=?, schedule_expr=?, next_run_at=?
                   WHERE id=? AND enabled=1 AND COALESCE(TRIM(running_since),'')=''
                     AND next_run_at IS ? AND schedule_type=? AND schedule_expr=? AND timezone IS ?""",
                (schedule_type, schedule_expr, next_run, job_id, row["next_run_at"],
                 row["schedule_type"], row["schedule_expr"], row["timezone"]),
            )
            updated += cursor.rowcount
    if updated:
        log.info("Applied runtime scheduler cadence overrides for %d jobs", updated)
    return updated


def apply_runtime_scheduler_overrides() -> int:
    """Public wrapper so API/settings writes can force immediate cadence updates."""
    return _apply_runtime_scheduler_overrides()


def migrate_legacy_scanner_cadence() -> bool:
    """Upgrade only an idle, automatically managed legacy hourly scanner."""
    from forven.db import get_db_immediate, kv_read_scope

    job_id = "forven-scanner-hourly"
    with get_db_immediate() as conn, kv_read_scope(connection=conn):
        row = conn.execute(
            """SELECT timezone FROM scheduler_jobs WHERE id=? AND enabled=1
               AND lower(trim(schedule_type))='interval' AND trim(schedule_expr)='3600000'
               AND COALESCE(TRIM(running_since),'')=''""",
            (job_id,),
        ).fetchone()
        if not row:
            return False

        # An operator may intentionally use the former hourly default, either
        # through a manual schedule or via the managed execution interval.
        managed = runtime_scheduler_overrides().get(job_id)
        if managed is None or managed == ("interval", "3600000"):
            return False

        timezone_str = str(row["timezone"] or "UTC").strip() or "UTC"
        next_run = _compute_next_run("interval", "300000", timezone_str, job_id=job_id)
        conn.execute(
            "UPDATE scheduler_jobs SET schedule_expr = ?, next_run_at = ? WHERE id = ?",
            ("300000", next_run, job_id),
        )
    log.info("Migrated legacy scanner cadence from 60m to 5m (forven-scanner-hourly)")
    return True


def _collector_tick_ms() -> int:
    """The SLA collector's cadence from Settings -> Data (collector.tick_seconds)."""
    try:
        from forven.dataeng.collector import collector_settings

        return int(collector_settings()["tick_seconds"]) * 1000
    except Exception:
        return 120_000


def _add_sla_collector_job() -> None:
    _add_default_job(
        job_id=_DATA_SLA_COLLECTOR_JOB_ID,
        name="Data Collector (freshness SLA)",
        schedule_type="interval",
        schedule_expr=str(_collector_tick_ms()),
        command="data-sla-collector",
        timezone_str="UTC",
        payload={"kind": "data_sla_collect", "timeout_seconds": _DATA_SLA_COLLECT_TIMEOUT_SECONDS},
    )


def migrate_data_sla_collector() -> bool:
    """Named, idempotent migration to the SLA collector (Data Manager rebuild).

    Disables the jobs the collector replaced (OHLCV keep-alive, Data Engine
    catch-up, implied-vol collect), makes sure ``forven-data-sla-collector``
    exists, and updates the legacy default name of the Hyperliquid job, which now only snapshots funding
    (the collector refreshes the venue candles). Returns True when it changed
    anything; a second run changes nothing. Existing rows of the retired jobs
    stay disabled until reconcile_forven_jobs reaps them (they are no longer
    defaults); their dispatch branches are logged no-ops either way.
    """
    changed: list[str] = []
    with get_db() as conn:
        placeholders = ",".join("?" for _ in _RETIRED_DATA_JOB_IDS)
        for row in conn.execute(
            f"SELECT id FROM scheduler_jobs WHERE enabled = 1 AND id IN ({placeholders})",
            _RETIRED_DATA_JOB_IDS,
        ).fetchall():
            conn.execute("UPDATE scheduler_jobs SET enabled = 0 WHERE id = ?", (row["id"],))
            changed.append(f"disabled {row['id']}")
        hl_row = conn.execute(
            "SELECT name FROM scheduler_jobs WHERE id = ?", ("forven-data-hl-venue-collect",)
        ).fetchone()
        if hl_row is not None and hl_row["name"] == "Hyperliquid Venue Candle Collect":
            renamed = conn.execute(
                "UPDATE scheduler_jobs SET name = ? WHERE id = ? AND name = ?",
                (_HL_FUNDING_JOB_NAME, "forven-data-hl-venue-collect", hl_row["name"]),
            )
            if renamed.rowcount:
                changed.append("renamed forven-data-hl-venue-collect")
        has_collector = conn.execute(
            "SELECT 1 FROM scheduler_jobs WHERE id = ?", (_DATA_SLA_COLLECTOR_JOB_ID,)
        ).fetchone()
    if has_collector is None:
        _add_sla_collector_job()
        changed.append(f"added {_DATA_SLA_COLLECTOR_JOB_ID}")
    if changed:
        log.info("Migrated data jobs to the SLA collector: %s", "; ".join(changed))
    return bool(changed)


def _add_probation_watchdog_job() -> None:
    """Live probation watchdog, hourly. Finishes pending demotions and refreshes
    the ready list always; demotes, steps sizes, graduates and admits only as far
    as the probation automation switches allow."""
    _add_default_job(
        job_id=_PROBATION_WATCHDOG_JOB_ID,
        name="Live Strategy Monitoring",
        schedule_type="interval",
        schedule_expr="3600000",
        command="probation-watchdog",
        timezone_str="UTC",
        payload={"kind": "probation_tick"},
    )


def migrate_probation_watchdog() -> bool:
    """Add the probation watchdog on installs seeded before it existed."""
    with get_db() as conn:
        present = conn.execute(
            "SELECT name FROM scheduler_jobs WHERE id = ?", (_PROBATION_WATCHDOG_JOB_ID,)
        ).fetchone()
        if present is not None:
            if present[0] == "Live Probation Watchdog":
                conn.execute(
                    "UPDATE scheduler_jobs SET name=? WHERE id=? AND name=?",
                    ("Live Strategy Monitoring", _PROBATION_WATCHDOG_JOB_ID, present[0]),
                )
            return False
    _add_probation_watchdog_job()
    log.info("Added the %s scheduler job", _PROBATION_WATCHDOG_JOB_ID)
    return True


def _add_probation_cost_verify_job() -> None:
    """Read-only netted-cost verification for live probation trades, hourly."""
    _add_default_job(
        job_id=_PROBATION_COST_VERIFY_JOB_ID,
        name="Live Netted-Cost Verification",
        schedule_type="interval",
        schedule_expr="3600000",
        command="probation-cost-verify",
        timezone_str="UTC",
        payload={"kind": "probation_cost_verify"},
    )


def migrate_probation_cost_verify() -> bool:
    """Add the probation cost-verify job on installs seeded before it existed."""
    with get_db() as conn:
        present = conn.execute(
            "SELECT name FROM scheduler_jobs WHERE id = ?", (_PROBATION_COST_VERIFY_JOB_ID,)
        ).fetchone()
        if present is not None:
            if present[0] == "Probation Netted-Cost Verification":
                conn.execute(
                    "UPDATE scheduler_jobs SET name=? WHERE id=? AND name=?",
                    ("Live Netted-Cost Verification", _PROBATION_COST_VERIFY_JOB_ID, present[0]),
                )
            return False
    _add_probation_cost_verify_job()
    log.info("Added the %s scheduler job", _PROBATION_COST_VERIFY_JOB_ID)
    return True


def _ensure_live_replay_job() -> None:
    """Install independently so an upgrade preserves existing schedules and opt-outs."""
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM scheduler_jobs WHERE id=?", (_LIVE_REPLAY_JOB_ID,)).fetchone():
            return
    _add_default_job(
        job_id=_LIVE_REPLAY_JOB_ID,
        name="Live Engine Replays",
        schedule_type="interval",
        schedule_expr="120000",
        command="live-engine-replay",
        payload={"kind": "live_engine_replay"},
    )


def _ensure_live_attribution_job() -> None:
    """Preserve the operator's schedule and enabled flag, including on a reseed."""
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM scheduler_jobs WHERE id=?", (_LIVE_ATTRIBUTION_JOB_ID,)).fetchone():
            return
    _add_default_job(
        job_id=_LIVE_ATTRIBUTION_JOB_ID,
        name="Daily Live Attribution",
        schedule_type="interval",
        schedule_expr="86400000",
        command="live-attribution",
        payload={"kind": "live_attribution"},
    )


# Jobs with a long interval that must still run soon after they are first
# created. A plain interval job's first run is "now + interval", so the 30-day
# Binance Vision backfill never ran on a new install (or after any reseed)
# until a month later, and backtests needing OI / long-short / taker history
# from before the live collectors started saw empty columns and made no trades.
BV_BACKFILL_JOB_ID = "forven-data-bv-backfill"
# Earlier versions recorded bv_backfill_done_at even on failed and empty runs.
# Recheck the local coverage once on upgrade before starting a new rest period.
BV_BACKFILL_DONE_KV_KEY = "forven:data:bv_backfill_success_at"
BV_BACKFILL_REST_DAYS = 30
BV_BACKFILL_BUDGET_SECONDS = 20 * 60.0
BV_BACKFILL_INTERVAL_MS = "3600000"
_BV_BACKFILL_LEGACY_INTERVAL_MS = "2592000000"


def migrate_bv_backfill_cadence() -> bool:
    """Move the Binance Vision backfill from its old 30-day interval (one run
    that always hit the 30-minute timeout) to hourly resumable runs, and run it
    soon. Idempotent: only rewrites a row still on the legacy interval."""
    soon = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE scheduler_jobs SET schedule_expr = ?, next_run_at = ? WHERE id = ? AND schedule_expr = ?",
            (BV_BACKFILL_INTERVAL_MS, soon, BV_BACKFILL_JOB_ID, _BV_BACKFILL_LEGACY_INTERVAL_MS),
        )
        changed = bool(cur.rowcount)
    if changed:
        log.info("Binance Vision backfill now runs hourly until done; next run %s", soon)
    return changed


_FIRST_RUN_SOON_JOB_IDS: dict[str, float] = {
    "forven-data-bv-backfill": 10 * 60.0,
    _LIVE_ATTRIBUTION_JOB_ID: 5 * 60.0,
}


def _first_run_soon_at(job_id: str) -> str | None:
    delay = _FIRST_RUN_SOON_JOB_IDS.get(job_id)
    if delay is None:
        return None
    return (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()


def migrate_first_run_soon_jobs() -> int:
    """Bring forward the first run of a job in ``_FIRST_RUN_SOON_JOB_IDS``
    that has never run and is waiting out its long interval. Idempotent: once
    the job has run (last_run_at set) its schedule is left alone."""
    moved = 0
    now = datetime.now(timezone.utc)
    with get_db() as conn:
        for job_id, delay in _FIRST_RUN_SOON_JOB_IDS.items():
            row = conn.execute(
                "SELECT last_run_at, next_run_at FROM scheduler_jobs WHERE id = ? AND enabled = 1",
                (job_id,),
            ).fetchone()
            if row is None or row["last_run_at"]:
                continue
            soon = now + timedelta(seconds=delay)
            next_dt = _parse_job_next_run({"next_run_at": row["next_run_at"]})
            if next_dt is not None and next_dt <= soon:
                continue
            conn.execute(
                "UPDATE scheduler_jobs SET next_run_at = ? WHERE id = ?",
                (soon.isoformat(), job_id),
            )
            moved += 1
            log.info("Scheduled the first run of %s for %s", job_id, soon.isoformat())
    return moved


def _sync_data_collector_cadence() -> None:
    """Keep forven-data-sla-collector on collector.tick_seconds (Settings ->
    Data is the source of truth for its cadence)."""
    try:
        desired = str(_collector_tick_ms())
        with get_db() as conn:
            row = conn.execute(
                "SELECT schedule_type, schedule_expr FROM scheduler_jobs WHERE id = ?",
                (_DATA_SLA_COLLECTOR_JOB_ID,),
            ).fetchone()
            if row is not None and (row["schedule_type"] != "interval" or str(row["schedule_expr"]) != desired):
                conn.execute(
                    "UPDATE scheduler_jobs SET schedule_type = 'interval', schedule_expr = ? WHERE id = ?",
                    (desired, _DATA_SLA_COLLECTOR_JOB_ID),
                )
    except Exception as exc:
        log.debug("SLA collector cadence sync skipped: %s", exc)


def get_jobs() -> list[dict]:
    """Get all scheduler jobs."""
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM scheduler_jobs ORDER BY name").fetchall()
        return [dict(r) for r in rows]


def get_enabled_jobs() -> list[dict]:
    """Get all enabled scheduler jobs."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM scheduler_jobs WHERE enabled = 1 ORDER BY name"
        ).fetchall()
        return [dict(r) for r in rows]


def _parse_job_next_run(job: dict) -> datetime | None:
    """Parse ``next_run_at`` into an aware UTC datetime."""
    raw_next_run = job.get("next_run_at")
    if not raw_next_run:
        return None
    try:
        next_dt = datetime.fromisoformat(str(raw_next_run))
    except (TypeError, ValueError):
        return None
    if next_dt.tzinfo is None:
        next_dt = next_dt.replace(tzinfo=timezone.utc)
    return next_dt


def _get_due_jobs(jobs: list[dict], now: datetime) -> list[tuple[datetime, dict]]:
    """Return due jobs ordered by oldest scheduled run first.

    The scheduler table is ordered by name for UI readability. Execution needs a
    different order so overdue pipeline/scanner work is not starved behind
    alphabetically earlier maintenance jobs.
    """
    due_jobs: list[tuple[datetime, dict]] = []
    for job in jobs:
        next_dt = _parse_job_next_run(job)
        if next_dt is None or now < next_dt:
            continue
        due_jobs.append((next_dt, job))
    # At the same bar boundary the execution pass evaluates signals too.
    # Start it first so the signal-only job can share that work.
    due_jobs.sort(key=lambda item: (item[0], item[1].get("id") != "forven-scanner-hourly"))
    return due_jobs


def _preserve_unstarted_brain_slot(job: dict, due: datetime) -> None:
    """Give the still-queued task for this exact slot a pending window after restart."""
    from forven.db import QUEUE_REENTRY_PREFIX, get_db_immediate, record_queue_reentry

    instant = due.astimezone(timezone.utc).isoformat()
    with get_db_immediate() as conn:
        task = conn.execute(
            """SELECT t.id FROM kv r JOIN tasks t ON t.id=CASE WHEN json_valid(r.value) THEN
                   json_extract(r.value,'$.task_id') END
               JOIN scheduler_jobs j ON j.id=?
               WHERE r.key=? AND j.enabled=1 AND j.next_run_at=? AND j.payload IS ?
                 AND COALESCE(TRIM(j.running_since),'')=''
                 AND t.type='brain_invoke' AND t.status='pending' AND t.source='system'
                 AND t.claimed_at IS NULL AND t.completed_at IS NULL AND t.dismissed_at IS NULL
                 AND t.retry_at IS NULL AND COALESCE(t.retry_count,0)=0
                 AND t.error IS NULL AND t.result IS NULL
                 AND CASE WHEN json_valid(r.value) AND json_valid(t.payload) THEN
                       json_type(r.value,'$.task_id')='integer'
                       AND json_extract(r.value,'$.due_at')=?
                       AND json_extract(t.payload,'$.source')='scheduler'
                       AND json_extract(t.payload,'$.job_id')=j.id
                       AND json_extract(t.payload,'$.due_at')=?
                     END
                 AND NOT EXISTS (SELECT 1 FROM kv k WHERE k.key IN ('brain_checkpoint:'||t.id, ?||t.id))""",
            (job["id"], f"scheduler:brain_slot:{job['id']}", job["next_run_at"], job.get("payload"),
             instant, instant, QUEUE_REENTRY_PREFIX + "-"),
        ).fetchone()
        if task:
            record_queue_reentry(conn, -int(task["id"]))


def apply_startup_catchup(*, now: datetime | None = None) -> dict[str, int]:
    """Collapse missed scheduler cycles into a single catch-up run.

    Forven's lifecycle is "open the app → scheduler runs; close the app →
    scheduler stops" (no system services per the brain-only/no-background
    constraint). When the user reopens the app after hours or days, jobs
    that fire every minute would otherwise queue 60×N catch-up runs in
    rapid succession — flooding the agent queue, blowing the rate
    limiter, and producing useless duplicate work.

    Policy: for any enabled job whose ``next_run_at`` is in the past by
    more than one full cycle, we DO want it to run *once* on the first
    tick after open (so users don't see "your scanner hasn't fired in 4
    hours"), but we do NOT want it to run multiple times. We achieve
    this by leaving ``next_run_at`` alone if it's only slightly stale,
    and otherwise pulling it forward to a single tick before now — the
    next ``tick()`` will pick it up exactly once.

    Returns a count breakdown: ``{"total_jobs", "stale_jobs",
    "fast_forwarded"}``.
    """
    now = now or datetime.now(timezone.utc)
    one_minute = timedelta(minutes=1)
    summary = {"total_jobs": 0, "stale_jobs": 0, "fast_forwarded": 0}

    jobs = get_enabled_jobs()
    summary["total_jobs"] = len(jobs)

    for job in jobs:
        next_dt = _parse_job_next_run(job)
        if next_dt is None:
            continue
        # Only collapse if missed by >1 minute. A job that is 30s late is
        # just a slow tick — let it fire normally on the next pass.
        lateness = now - next_dt
        if lateness <= one_minute:
            continue
        summary["stale_jobs"] += 1
        if _scheduler_job_kind(job) == "brain_invoke":
            # The due instant is the idempotency key for a committed Brain
            # task. A restart can happen between enqueue and job completion.
            # The first tick's expiry sweep must leave unstarted work intact.
            _preserve_unstarted_brain_slot(job, next_dt)
            continue
        # Fast-forward to "now minus 1s" so the very next tick treats it
        # as freshly due. Original next_run_at gets discarded — we're
        # explicitly compressing the missed window.
        new_next_run = (now - timedelta(seconds=1)).isoformat()
        with get_db() as conn:
            changed = conn.execute(
                """UPDATE scheduler_jobs SET next_run_at=?
                   WHERE id=? AND enabled=1 AND next_run_at=? AND payload IS ?
                   AND COALESCE(TRIM(running_since),'')=''""",
                (new_next_run, job["id"], job["next_run_at"], job.get("payload")),
            ).rowcount
            if not changed:
                continue
        summary["fast_forwarded"] += 1
        log.info(
            "scheduler catch-up: collapsed %s missed cycles for %s (was %s late)",
            job.get("id"),
            job.get("id"),
            lateness,
        )
    if summary["fast_forwarded"]:
        log.warning(
            "Scheduler startup catch-up: %d job(s) had stale next_run_at — collapsed to one immediate run",
            summary["fast_forwarded"],
        )
    return summary


def add_job(
    job_id: str,
    name: str,
    schedule_type: str,
    schedule_expr: str,
    command: str,
    timezone_str: str = "UTC",
    payload: dict | None = None,
    *,
    replace_existing: bool = True,
) -> None:
    """Add a job, preserving the original row when installing defaults."""
    with get_db() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO scheduler_jobs
            (id, name, enabled, schedule_type, schedule_expr, timezone, command, payload, next_run_at)
            SELECT ?, ?, 1, ?, ?, ?, ?, ?, ?
            WHERE ? OR NOT EXISTS (SELECT 1 FROM scheduler_jobs WHERE id=?)""",
            (
                job_id, name, schedule_type, schedule_expr,
                timezone_str, command, json.dumps(payload) if payload else None,
                _first_run_soon_at(job_id)
                or _compute_next_run(schedule_type, schedule_expr, timezone_str, job_id=job_id),
                replace_existing, job_id,
            ),
        )


# A missing default must never reset existing jobs. The existence check lives
# in the INSERT so concurrent startup and reconciliation cannot race, and no
# INSERT trigger fires on an existing job owned by a different workflow.
_add_default_job = functools.partial(add_job, replace_existing=False)


def enable_job(job_id: str, enabled: bool = True):
    """Enable or disable a job."""
    with get_db() as conn:
        conn.execute(
            "UPDATE scheduler_jobs SET enabled = ? WHERE id = ?",
            (1 if enabled else 0, job_id),
        )


# LAG-2 / BAR-ALIGNED SCANS: the scanner jobs must fire just AFTER each bar closes, not
# at an arbitrary interval phase. A plain `now + interval` schedule drifts to whatever
# phase the job was last touched at, adding up to a full interval of latency between a
# bar close and the scan that acts on it — on top of the signal-bar-close fill this
# latency is pure entry/exit skew. Aligning the interval to wall-clock (UTC-epoch)
# multiples makes every scan land at :00/:05/:10…, and the :00 scan catches every bar
# close on every timeframe (all crypto bars are UTC-aligned). The small offset gives the
# venue time to publish the just-closed candle before we fetch.
_BAR_ALIGNED_JOB_KINDS = {
    "forven-scanner-hourly": "scanner_run",
    "forven-scanner-signal": "scanner_signal_run",
}
_BAR_ALIGNED_JOB_IDS = frozenset(_BAR_ALIGNED_JOB_KINDS)
_BAR_ALIGN_OFFSET_SECONDS = 20.0

# These background jobs must keep their cadence during long foreground work.
# The collector retains its configured interval without scanner bar alignment.
_POLL_DURING_DRAIN = {**_BAR_ALIGNED_JOB_KINDS, _DATA_SLA_COLLECTOR_JOB_ID: "data_sla_collect"}


def _compute_next_run(schedule_type: str, schedule_expr: str, tz: str = "UTC", *, job_id: str | None = None) -> str:
    """Compute the next run time for a job. Interval jobs in ``_BAR_ALIGNED_JOB_IDS``
    are aligned to wall-clock multiples of their interval (+ the candle-publication
    offset) instead of free-running from "now"."""
    import zoneinfo
    schedule_expr = (schedule_expr or "").strip()
    if not schedule_expr:
        raise ValueError("schedule_expr is required")

    now = datetime.now(zoneinfo.ZoneInfo(tz))

    if schedule_type == "cron":
        try:
            cron = croniter(schedule_expr, now)
        except Exception as e:
            raise ValueError(f"invalid cron expression '{schedule_expr}': {e}") from e
        next_dt = cron.get_next(datetime)
        return next_dt.isoformat()
    elif schedule_type == "interval":
        try:
            interval_ms = int(schedule_expr)
        except Exception as e:
            raise ValueError(f"invalid interval expression '{schedule_expr}' (ms integer required): {e}") from e
        if interval_ms <= 0:
            raise ValueError("interval must be a positive number of milliseconds")
        now_s = datetime.now(timezone.utc).timestamp()
        if job_id in _BAR_ALIGNED_JOB_IDS:
            step = interval_ms / 1000.0
            next_s = (math.floor((now_s - _BAR_ALIGN_OFFSET_SECONDS) / step) + 1) * step + _BAR_ALIGN_OFFSET_SECONDS
            if next_s <= now_s:  # float-edge guard: never schedule at/before now
                next_s += step
            return datetime.fromtimestamp(next_s, timezone.utc).isoformat()
        return datetime.fromtimestamp(now_s + interval_ms / 1000, timezone.utc).isoformat()
    else:
        raise ValueError(f"unsupported schedule_type '{schedule_type}'")


# SCHED-1: how far to push a failed job's next run. Without this an errored job
# (a bad schedule_expr/timezone, or a repeating execution error) reschedules to
# NOW and re-fires every ~30s scheduler tick, flooding logs/slots for the soak.
_JOB_ERROR_BACKOFF_SECONDS = 300.0


def _job_error_state(
    job_id: str, error: str, *, backoff_seconds: float = _JOB_ERROR_BACKOFF_SECONDS,
    unclaimed_due: str | None = None,
) -> None:
    """Mark a scheduler job as failed and back its next run off into the future
    (SCHED-1) so a persistently-failing job retries on a sane cadence instead of
    re-firing every scheduler tick."""
    next_run = (datetime.now(timezone.utc) + timedelta(seconds=max(0.0, backoff_seconds))).isoformat()
    _update_job_state(
        job_id, "error", error, next_run,
        keep_lock=_job_has_live_zombie_threads(str(job_id)),
        unclaimed_due=unclaimed_due,
    )


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _scheduler_job_payload(job: dict) -> dict:
    raw = job.get("payload")
    if isinstance(raw, dict):
        return raw
    try:
        payload = json.loads(raw or "null")
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _scheduler_job_kind(job: dict) -> str | None:
    kind = _scheduler_job_payload(job).get("kind")
    return str(kind) if kind else None


def _try_mark_job_running(
    job_id: str, now: datetime, stale_seconds: int = _JOB_RUNNING_STALE_SECONDS, *,
    expected_due: str | None = None,
) -> bool:
    """Atomic compare-and-set lock for scheduler jobs.

    A second scheduler can still have the old snapshot after a quick job
    finishes and releases its lock. Claim only the selected scheduled slot.
    """
    now_iso = now.isoformat()
    stale_cutoff_iso = (now - timedelta(seconds=stale_seconds)).isoformat()
    with get_db() as conn:
        # Claim the scheduled slot and check for a competing database job
        # atomically, including across scheduler processes. Leave a deferred
        # job due, without starting its timeout or disturbing a live worker.
        cursor = conn.execute(
            """UPDATE scheduler_jobs SET running_since = ?
            WHERE id = ? AND enabled = 1 AND (? IS NULL OR next_run_at = ?) AND (
                running_since IS NULL
                OR TRIM(running_since) = ''
                OR julianday(running_since) < julianday(?)
            ) AND (
                CASE WHEN json_valid(payload) THEN json_extract(payload, '$.kind')
                    IN ('db_backup', 'db_maintenance') END IS NOT 1
                OR NOT EXISTS (
                    SELECT 1 FROM scheduler_jobs peer
                    WHERE peer.id <> scheduler_jobs.id AND NULLIF(TRIM(peer.running_since), '') IS NOT NULL
                      AND CASE WHEN json_valid(peer.payload) THEN json_extract(peer.payload, '$.kind')
                          IN ('db_backup', 'db_maintenance') END
                )
            )""",
            (now_iso, job_id, expected_due, expected_due, stale_cutoff_iso),
        )
        acquired = int(cursor.rowcount or 0) > 0
        if acquired:
            # Check if this was a stale takeover so we can log it
            row = conn.execute(
                "SELECT running_since FROM scheduler_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if row and str(row["running_since"] or "") == now_iso:
                log.info("Acquired scheduler lock for %s", job_id)
        return acquired


def _update_job_state(
    job_id: str,
    status: str,
    error: str | None = None,
    next_run: str | None = None,
    *,
    keep_lock: bool = False,
    claimed_at: str | None = None,
    claimed_due: str | None = None,
    unclaimed_due: str | None = None,
) -> bool:
    """Update job state after execution.

    ``keep_lock=True`` (B-30) records the outcome but does NOT clear
    ``running_since`` — used when a timed-out job's worker thread is still
    alive, so the next due tick cannot start a duplicate. The lock is released
    by ``_reap_zombie_job_threads`` once the thread exits. Completion belongs
    to the original claim. Pre-claim skips can only advance an idle due row.
    """
    running_since_clause = "" if keep_lock else "running_since = NULL,"
    with get_db() as conn:
        updated = conn.execute(
            f"""UPDATE scheduler_jobs
            SET {running_since_clause} last_run_at = ?, last_status = ?, last_error = ?, next_run_at = ?
            WHERE id = ? AND (? IS NULL OR running_since = ?)
              AND (? IS NULL OR next_run_at = ?)
              AND (? IS NULL OR (enabled = 1 AND next_run_at = ? AND COALESCE(TRIM(running_since), '') = ''))""",
            (_now_iso(), status, error, next_run, job_id, claimed_at, claimed_at,
             claimed_due, claimed_due, unclaimed_due, unclaimed_due),
        )
        return updated.rowcount == 1


def _skip_due_job(
    job_id: str,
    *,
    status: str,
    reason: str,
    next_run: str,
    unclaimed_due: str | None = None,
) -> None:
    """Mark a due job as intentionally skipped and advance next_run.

    B-30: a zombie-held lock (timed-out worker thread still running) must
    survive skip paths (pause/saturation/backpressure) too — clearing it here
    would re-open the double-execution window.
    """
    _update_job_state(
        job_id, status, reason, next_run,
        keep_lock=_job_has_live_zombie_threads(str(job_id)), unclaimed_due=unclaimed_due,
    )


def _coerce_timeout_seconds(value: object, default: float) -> float:
    try:
        parsed = float(value)
        # Legacy payloads can contain "NaN" or "Infinity". Converting
        # either to a lock duration would abort the whole dispatch or sweep.
        if not math.isfinite(parsed) or parsed <= 0:
            return float(default)
        return parsed
    except Exception:
        return float(default)


def _coerce_data_manager_timeout_seconds(kind: str, value) -> float:
    return _coerce_timeout_seconds(value, _DATA_MANAGER_TIMEOUT_DEFAULTS[kind])


def _scanner_job_timeout_seconds(job: dict, payload: object) -> float:
    """Timeout for a scanner pass: an explicit payload value, else most of its slot.

    A flat 180 s on a 5-minute scan flagged half of a busy install's scans as
    failed though each finished and none overlapped (2026-10-29: median 176 s).
    A slower PC or a longer interval gets a proportionally longer limit; 180 s
    stays the floor.
    """
    explicit = payload.get("timeout_seconds") if isinstance(payload, dict) else None
    if explicit is not None:
        return _coerce_timeout_seconds(explicit, _SCANNER_JOB_TIMEOUT_SECONDS)
    timeout_seconds = float(_SCANNER_JOB_TIMEOUT_SECONDS)
    if str(job.get("schedule_type") or "").strip().lower() == "interval":
        interval_seconds = _coerce_timeout_seconds(job.get("schedule_expr"), 0.0) / 1000.0
        timeout_seconds = max(timeout_seconds, interval_seconds * 0.9)
    return timeout_seconds


def _job_running_stale_seconds(job: dict) -> int:
    """Compute stale-lock takeover window per job kind instead of global max."""
    payload = _scheduler_job_payload(job)
    kind = _scheduler_job_kind(job)
    timeout_seconds = 600.0

    if kind in {"scanner_run", "scanner_signal_run"}:
        timeout_seconds = _scanner_job_timeout_seconds(job, payload)
    elif kind == "probation_tick":
        timeout_seconds = _PROBATION_LIVE_TIMEOUT + _PROBATION_PAPER_TIMEOUT
    elif kind == "probation_cost_verify":
        timeout_seconds = _PROBATION_COST_VERIFY_TIMEOUT
    elif kind == "evolution_testing":
        # Dynamic timeout: scale with pipeline candidate count so the
        # testing step can drain the full backlog in a single pass.
        base_timeout = float(_EVOLUTION_TESTING_TIMEOUT_SECONDS)
        try:
            with get_db() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM strategies WHERE LOWER(TRIM(COALESCE(stage, ''))) IN ('quick_screen', 'gauntlet')"
                ).fetchone()
            candidate_count = int(row["c"]) if row else 0
            # ~45s per strategy with parallel backtests
            dynamic_timeout = max(base_timeout, base_timeout + candidate_count * 45)
            timeout_seconds = min(dynamic_timeout, 3600.0)  # Hard cap 1hr
        except Exception:
            timeout_seconds = base_timeout
    elif kind in {"param_optimization", "data_manager_backfill"}:
        timeout_seconds = 30 * 60
    elif kind in _DATA_MANAGER_TIMEOUT_DEFAULTS:
        timeout_seconds = _coerce_data_manager_timeout_seconds(
            kind,
            payload.get("timeout_seconds") if isinstance(payload, dict) else None,
        )
    elif kind == "strategy_creation":
        timeout_seconds = _STRATEGY_CREATION_TIMEOUT_SECONDS
    elif kind in {"gauntlet_step_loop", "live_engine_replay"}:
        timeout_seconds = 5 * 60
    elif kind in {
        "brain_invoke",
        "daily_learning",
        "evolution_graduation",
        "evolution_review",
        "risk_audit",
        "regime_update",
        "decay_tracker",
        "live_attribution",
        "slippage_monitor",
        "recalibrate",
        "decay_kill_switch",
        "reconcile_sweep",
        "market_data_collect",
        "overnight_summary",
        "weekly_funnel_report",
        "xs_momentum_paper_rebalance",
    }:
        timeout_seconds = 10 * 60

    return max(120, int(timeout_seconds) + 60)


def _job_hard_timeout_seconds(job: dict) -> float:
    """Return the scheduler await timeout for a due job.

    Delegates to ``_job_running_stale_seconds`` which already classifies every
    job kind with an appropriate budget.  We add a small headroom (5 s) so the
    hard timeout fires *after* the stale-lock window rather than racing it.
    """
    return float(_job_running_stale_seconds(job)) + 5.0


def _should_run_scheduler_job_in_background(job: dict) -> bool:
    """Return true for long jobs that must not block the due-job loop."""
    return _scheduler_job_kind(job) in _BACKGROUND_SCHEDULER_JOB_KINDS


# Universal safety net: no scheduler job lock may survive longer than this.
# INVARIANT: must be >= the LARGEST per-kind stale window plus the hard-timeout
# headroom. _job_running_stale_seconds caps evolution_testing's dynamic window
# at 3600s + 60s = 3660s and _job_hard_timeout_seconds adds 5s on top (3665s);
# the previous 3600s ceiling undercut that by ~65s, force-recovering the lock
# while the job was still legitimately inside its own budget. 3900s restores
# the invariant with margin.
_ABSOLUTE_MAX_RUNNING_SECONDS = 3900


def recover_stale_scheduler_job_locks(now: datetime | None = None) -> int:
    """Clear stale scheduler running_since locks so restarts recover promptly."""
    current = now or datetime.now(timezone.utc)
    recovered = 0

    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM scheduler_jobs WHERE running_since IS NOT NULL AND TRIM(running_since) != ''"
        ).fetchall()

        for row in rows:
            job = dict(row)
            job_id = str(row["id"])
            if job_id in _SCHEDULER_BACKGROUND_JOB_IDS:
                # A local background task owns this lock. Its per-job timeout
                # is responsible for clearing the row, so don't start a
                # duplicate run a few seconds before that timeout fires.
                # BACKSTOP: if the in-memory flag leaked (task crashed before its
                # finally, or never started) AND the lock is older than the absolute
                # max with no live task actually running it, force-recover — otherwise
                # the job (e.g. the gauntlet step-loop) is skipped forever and the
                # whole pipeline silently stalls.
                _bg_started = _parse_iso_datetime(str(row["running_since"] or "").strip())
                _bg_age = (current - _bg_started).total_seconds() if _bg_started else _ABSOLUTE_MAX_RUNNING_SECONDS + 1
                if _job_has_live_background_task(job_id) or _bg_age < _ABSOLUTE_MAX_RUNNING_SECONDS:
                    continue
                log.warning(
                    "Safety net: force-recovering BACKGROUND job %s — lock %.0fs old (>%ds) with no live task",
                    job_id, _bg_age, _ABSOLUTE_MAX_RUNNING_SECONDS,
                )
                _SCHEDULER_BACKGROUND_JOB_IDS.discard(job_id)
                # fall through to the running_since=NULL recovery below
            if _job_has_live_zombie_threads(job_id):
                # B-30: the job's timed-out worker thread is provably still
                # alive in this process. Recovering the lock now would allow a
                # duplicate run alongside it. The lock is released by the
                # thread's done_callback the moment it exits (and a restart
                # clears it via reset_scheduler_job_locks, with the thread
                # gone along with the process).
                log.warning(
                    "Skipping stale-lock recovery for %s — zombie worker thread still alive",
                    job_id,
                )
                continue
            running_since_raw = str(row["running_since"] or "").strip()
            started = _parse_iso_datetime(running_since_raw)
            if started is not None:
                age_seconds = (current - started).total_seconds()
                stale_seconds = _job_running_stale_seconds(job)
                # Safety net: if age exceeds 3x expected duration OR absolute max, force-recover
                if age_seconds < stale_seconds and age_seconds < _ABSOLUTE_MAX_RUNNING_SECONDS:
                    continue
                if age_seconds >= _ABSOLUTE_MAX_RUNNING_SECONDS:
                    log.warning(
                        "Safety net: force-recovering job %s stuck for %.0fs (absolute max %ds)",
                        row["id"], age_seconds, _ABSOLUTE_MAX_RUNNING_SECONDS,
                    )
            cursor = conn.execute(
                "UPDATE scheduler_jobs SET running_since = NULL WHERE id = ? AND running_since = ?",
                (row["id"], row["running_since"]),
            )
            if int(cursor.rowcount or 0) <= 0:
                continue
            recovered += 1
            log.warning(
                "Recovered stale scheduler job lock for %s (running_since=%s)",
                job_id,
                running_since_raw or "<invalid>",
            )

    return recovered


def reset_scheduler_job_locks() -> int:
    """Clear inherited running_since locks during fresh bot startup."""
    with get_db() as conn:
        cursor = conn.execute(
            "UPDATE scheduler_jobs SET running_since = NULL "
            "WHERE running_since IS NOT NULL AND TRIM(running_since) != ''"
        )
    return max(int(cursor.rowcount or 0), 0)


# Hard ceiling so a single hung job (e.g. LLM call that never returns)
# cannot stall the whole scheduler tick loop. Individual call sites can
# still pass a tighter timeout. Override via FORVEN_DEFAULT_SYNC_JOB_TIMEOUT_SECONDS.
_DEFAULT_SYNC_JOB_TIMEOUT_SECONDS = _coerce_timeout_seconds(
    os.environ.get("FORVEN_DEFAULT_SYNC_JOB_TIMEOUT_SECONDS"), 600.0,
)


async def _run_sync_job(fn, *args, timeout_seconds: float | None = None, **kwargs):
    """Run synchronous job logic in a worker thread to keep event loop responsive.

    All calls are bounded by a timeout. If the caller does not specify one,
    the module-level ceiling (_DEFAULT_SYNC_JOB_TIMEOUT_SECONDS) applies so a
    hung external call — most commonly an LLM or exchange request — cannot
    freeze the scheduler tick and by extension the whole 24/7 loop.

    Use a per-call executor instead of ``asyncio.to_thread``. ``wait_for`` can
    stop waiting, but Python cannot kill a running thread. When timed-out jobs
    share the event loop's default executor, a night of stuck external calls
    eventually consumes every default worker and starves unrelated queue
    processing. Isolating scheduler jobs keeps API fallback workers and DB
    heartbeats able to run even when a scheduled job is wedged.
    """
    if timeout_seconds is None:
        timeout_seconds = _DEFAULT_SYNC_JOB_TIMEOUT_SECONDS
    timeout = max(1.0, float(timeout_seconds))
    call = functools.partial(fn, *args, **kwargs)
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=1,
        thread_name_prefix="forven-scheduler-job",
    )
    # Submit directly (rather than loop.run_in_executor) so we hold the
    # concurrent.futures.Future: its done() reflects true THREAD liveness even
    # after the asyncio wrapper is cancelled, which the zombie tracking
    # (B-30) relies on to keep the scheduler lock while the thread runs on.
    cfut = executor.submit(call)
    try:
        return await asyncio.wait_for(asyncio.wrap_future(cfut), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        # Timed out (inner timeout) or cancelled (outer per-job hard timeout
        # cancelling this task): the worker thread may still be running —
        # register it so the lock is not released under it.
        _register_zombie_sync_job_thread(cfut)
        raise
    except (SystemExit, KeyboardInterrupt) as exc:
        raise RuntimeError(f"Scheduler job raised {type(exc).__name__}: {exc}") from exc
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def _run_regime_update_job() -> int:
    from forven.regime import TREND_DOWN, TREND_UP, RANGE_BOUND, HIGH_VOL, detect_regime

    regime_to_pot = {
        TREND_UP: "BULL",
        TREND_DOWN: "BEAR",
        RANGE_BOUND: "RANGE",
        HIGH_VOL: "VOLATILE",
    }
    updated = 0
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, symbol FROM strategies WHERE COALESCE(stage, status) = 'deployed' OR status = 'deployed'"
        ).fetchall()
        for row in rows:
            symbol = str(row["symbol"] or "").strip().upper()
            if not symbol:
                continue
            try:
                state = detect_regime(symbol)
                market_pot = regime_to_pot.get(state.regime)
                if not market_pot:
                    continue
                conn.execute(
                    "UPDATE strategies SET market_pot = ?, updated_at = ? WHERE id = ?",
                    (market_pot, _now_iso(), row["id"]),
                )
                updated += 1
            except Exception as exc:
                log.warning("Regime update failed for %s: %s", symbol, exc)
    return updated


def _enqueue_brain_job(job: dict, payload: dict) -> tuple[str, str | None]:
    """Commit the queue item and its due-slot receipt before returning to the scheduler."""
    from forven.db import kv_write_scope

    job_id = str(job["id"])
    due = job.get("_scheduled_due")
    message = {
        "source": "scheduler",
        "job_id": job_id,
        "job_name": job["name"],
        "message": payload.get("message", job["command"]),
        "channel": payload.get("channel"),
    }
    with kv_write_scope() as conn:
        if due:
            # Only the current scheduler owner may dispatch this slot. Manual
            # run-now invocations are independent, even with identical text.
            owned = conn.execute(
                "SELECT 1 FROM scheduler_jobs WHERE id=? AND enabled=1 AND next_run_at=? AND running_since=?",
                (job_id, due, job["running_since"]),
            ).fetchone()
            if not owned:
                return "error", "Scheduled Brain dispatch was superseded."
            if is_autonomy_paused():
                return "paused", "System in manual mode — autonomous jobs disabled"
            # Only the current slot can be recovered. Keep one receipt per
            # job, independent of task retention or a later cancellation.
            key = f"scheduler:brain_slot:{job_id}"
            scheduled = _parse_iso_datetime(due)
            if scheduled is None:
                return "error", "Scheduled Brain dispatch has no valid due instant."
            instant = scheduled.astimezone(timezone.utc).isoformat()
            if kv_get(key, {}).get("due_at") == instant:
                return "ok", None
            message["due_at"] = instant
        task_id = create_pending_task(conn, "brain_invoke", message, priority=0, source="system")
        if due:
            kv_set(key, {"due_at": instant, "task_id": task_id})
    return "ok", None


async def run_job(job: dict) -> tuple[str, str | None]:
    """Execute a single job. Returns (status, error)."""
    job_id = job["id"]
    job_name = job["name"]

    log.info("Running job: %s (%s)", job_name, job_id)
    log_activity("info", "scheduler", f"Running job: {job_name}")

    try:
        payload = json.loads(job.get("payload", "null") or "null")
        kind = payload.get("kind") if isinstance(payload, dict) else None

        # Brain invocation — queue a task with a specific message
        if kind == "brain_invoke":
            return _enqueue_brain_job(job, payload)

        # Scanner run — evaluate signals and optionally apply execution actions
        if kind == "scanner_run":
            from forven.scanner import run_scan
            timeout_seconds = _scanner_job_timeout_seconds(job, payload)
            await _run_sync_job(
                run_scan,
                execute_positions=bool(payload.get("execute_positions", True)),
                # The pass stops starting paper work at 80% of its limit and
                # leaves the rest for the next pass, so it ends inside the
                # limit instead of timing out with its thread still running.
                time_budget_seconds=timeout_seconds * _SCANNER_TIME_BUDGET_FRACTION,
                timeout_seconds=timeout_seconds,
            )
            return "ok", None

        # Explicit signal-only scanner pass
        if kind == "scanner_signal_run":
            from forven.scanner import run_signal_scan
            timeout_seconds = _scanner_job_timeout_seconds(job, payload)
            execution = job.get("_same_bar_execution")
            if execution is not None:
                # The execution pass publishes scanner_state (including the
                # full signal matrix) before returning. Never cancel it when
                # the signal job is cancelled. Keep the original time budget
                # for an independent signal pass if execution fails early.
                started = time.monotonic()
                done, _ = await asyncio.wait({execution}, timeout=timeout_seconds)
                if done and not execution.cancelled() and execution.exception() is None and execution.result():
                    log.info("Signal scan served by the execution scan for the same bar")
                    return "ok", None
                timeout_seconds -= time.monotonic() - started
                if timeout_seconds < 1:
                    raise asyncio.TimeoutError
            await _run_sync_job(
                run_signal_scan,
                timeout_seconds=timeout_seconds,
            )
            return "ok", None

        # Legacy fitness jobs are research diagnostics. Stage changes are
        # processed by the workflow and forward-evidence jobs.
        if kind == "fitness_eval":
            from forven.brain import run_strategy_review

            result = await _run_sync_job(run_strategy_review)
            log.info("Reviewed research fitness for %d candidates", len(result["candidates"]["all"]))
            return "ok", None

        # Post-market daily learning review
        if kind == "daily_learning":
            from forven.jobs.daily_learning import run_daily_learning
            await run_daily_learning()
            return "ok", None

        # Strategy creation - queue one idea-to-strategy task for the
        # strategy-developer when the daily budget and in-flight cap allow.
        if kind == "strategy_creation":
            from forven.strategy_creation import run_creation_cycle
            await _run_sync_job(run_creation_cycle, timeout_seconds=_STRATEGY_CREATION_TIMEOUT_SECONDS)
            return "ok", None

        if kind == "evolution_testing":
            from forven.evolution import run_testing_step
            # Dynamic timeout: scale with pipeline size for full-drain cycles
            base_timeout = float(_EVOLUTION_TESTING_TIMEOUT_SECONDS)
            try:
                with get_db() as conn:
                    _candidate_row = conn.execute(
                        "SELECT COUNT(*) AS c FROM strategies WHERE LOWER(TRIM(COALESCE(stage, ''))) IN ('quick_screen', 'gauntlet')"
                    ).fetchone()
                _candidate_count = int(_candidate_row["c"]) if _candidate_row else 0
                dynamic_timeout = max(base_timeout, base_timeout + _candidate_count * 45)
                timeout_seconds = min(dynamic_timeout, 3600.0)
            except Exception:
                timeout_seconds = base_timeout
            timeout_seconds = _coerce_timeout_seconds(
                payload.get("timeout_seconds"),
                timeout_seconds,
            )
            result = (
                await _run_sync_job(
                    run_testing_step,
                    timeout_seconds=timeout_seconds,
                )
            ) or {}
            if bool(result.get("assigned")):
                log.info(
                    "Evolution testing assigned strategy %s to simulation-agent (task=%s)",
                    result.get("strategy_id"),
                    result.get("task_id"),
                )
            else:
                log.info(
                    "Evolution testing made no assignment (reason=%s, candidates=%s)",
                    result.get("reason"),
                    result.get("candidate_count"),
                )
            return "ok", None

        if kind == "evolution_graduation":
            from forven.evolution import check_paper_graduation
            await _run_sync_job(check_paper_graduation)
            return "ok", None

        if kind == "evolution_review":
            from forven.evolution import run_weekly_review
            await _run_sync_job(run_weekly_review)
            return "ok", None

        if kind == "quant_skills_consolidation":
            from forven.quant_skills import run_consolidation
            await _run_sync_job(run_consolidation)
            return "ok", None

        # Parameter optimization — weekly grid search on deployed strategies
        if kind == "param_optimization":
            from forven.strategies.optimizer import optimize_all_deployed
            await _run_sync_job(optimize_all_deployed)
            return "ok", None

        # Risk audit — assign audit task to risk-manager
        if kind == "risk_audit":
            from forven.brain import assign_risk_audit
            await _run_sync_job(assign_risk_audit)
            return "ok", None

        if kind == "regime_update":
            updated = await _run_sync_job(_run_regime_update_job)
            log.info("Regime update job refreshed market_pot for %d deployed strategy rows", updated)
            return "ok", None

        # The portfolio allocator and funding-carry basket were retired
        # (2026-10-22). reconcile_forven_jobs reaps their job rows; one that
        # runs before that is a no-op.
        if kind in ("portfolio_allocation_refresh", "basket_funding_carry_tick"):
            return "ok", "portfolio layer retired"

        # Universe paper books were retired (2026-10-21). reconcile_forven_jobs
        # reaps the job row; one that runs before that is a no-op.
        if kind == "universe_books_tick":
            return "ok", "universe books retired"

        # Strategy decay tracker — auto-demote degraded paper/deployed strategies
        if kind == "decay_tracker":
            from forven.monitoring import run_decay_tracker
            result = await _run_sync_job(
                run_decay_tracker,
                window_hours=int(payload.get("window_hours", 72)),
                degradation_threshold=float(payload.get("degradation_threshold", 0.99)),
                min_trades=int(payload.get("min_trades", 1)),
            )

            demoted = result.get("demoted", [])
            if demoted:
                try:
                    from forven.bot import send_sync
                    lines = [
                        "DECAY TRACKER ALERT",
                        f"Auto-demoted {len(demoted)} strategy(s):",
                    ]
                    for item in demoted[:6]:
                        lines.append(
                            f"- {item['strategy_id']}: baseline Sharpe {item['baseline_sharpe']:.2f}, "
                            f"live72h {item['live_sharpe_72h']:.2f}, degradation {item['degradation']:.1%}"
                        )
                    await _run_sync_job(send_sync, "paper-trades", "\n".join(lines))
                except Exception:
                    pass

            # P4-5/P4-7: refresh the live-vs-paper drift snapshot so the
            # allocation-ramp freeze in policy._resolve_live_allocation_pct
            # (which reads kv 'paper_live_drift') has data to act on. Without
            # this refresh that safety is dead-by-starvation. Best-effort —
            # a drift-compute failure must never fail the decay job.
            try:
                from forven.monitoring import compute_paper_live_drift
                await _run_sync_job(compute_paper_live_drift)
            except Exception as exc:
                log.warning("decay_tracker: drift snapshot refresh failed: %s", exc)
            return "ok", None

        if kind in {"stale_triage", "orphan_type_scan"}:
            from forven.evolution import apply_triage, triage_candidates

            stale = kind == "stale_triage"
            days = int(payload.get("days", 7)) if stale else None
            candidates = await _run_sync_job(triage_candidates, days=days)
            apply = stale or payload.get("auto_demote") is True
            archived = failed = 0
            if apply:
                for candidate in candidates:
                    try:
                        changed = await _run_sync_job(apply_triage, candidate, actor="pipeline_sweep")
                        archived += int(changed)
                    except Exception as exc:
                        failed += 1
                        log.warning("%s failed for %s: %s", kind, candidate["id"], exc)
            if not stale and candidates:
                by_type: dict[str, int] = {}
                for candidate in candidates:
                    runtime = candidate["type"]
                    by_type[runtime] = by_type.get(runtime, 0) + 1
                log.warning("orphan_type_scan: unclaimed candidates by runtime type %s", by_type)
            log.info("%s: candidates=%d apply=%s archived=%d failed=%d", kind, len(candidates), apply, archived, failed)
            return "ok", None

        # Auto-intake — periodically register recently-modified custom strategy
        # files so newly dropped .py files appear without manual action.
        # Only registers files modified in the last 10 minutes to avoid
        # bulk-registering hundreds of old files after a DB reset.
        if kind == "auto_intake":
            from forven.strategies.intake import auto_intake_recent_files
            result = await _run_sync_job(auto_intake_recent_files, max_age_minutes=10)
            registered = result.get("registered", 0) if isinstance(result, dict) else 0
            if registered:
                log.info("Auto-intake: registered %d recently modified strategies", registered)
            return "ok", None

        # WAL checkpoint — keep the write-ahead log bounded so neither readers
        # nor writers pay ever-growing checkpoint latency (a contention source
        # that silently drops the best-effort heartbeat/state writes).
        if kind == "wal_checkpoint":
            from forven.db import checkpoint_wal
            _busy, log_pages, checkpointed = await _run_sync_job(checkpoint_wal, "PASSIVE")
            if checkpointed:
                log.info(
                    "WAL checkpoint: %d pages checkpointed (%d still in log)",
                    checkpointed, log_pages,
                )
            return "ok", None

        # Daily DB retention maintenance — prune aged rows (windows are
        # operator-configurable in pipeline settings) in bounded batches, then
        # checkpoint. VACUUM only when explicitly enabled (exclusive lock).
        if kind == "db_maintenance":
            from forven.maintenance import run_db_maintenance
            raw_settings = kv_get("forven:pipeline:settings", {}) or {}
            settings = raw_settings if isinstance(raw_settings, dict) else {}
            vacuum = bool(payload.get("vacuum")) or bool(settings.get("maintenance_vacuum_enabled"))
            await _run_sync_job(
                run_db_maintenance, settings, vacuum=vacuum, scheduled=True, timeout_seconds=600.0
            )
            return "ok", None

        # Daily managed DB snapshot (HARDEN-DATA-OPS). backup_db uses SQLite's
        # online backup API, so this is safe against the live writer; retention
        # for the "scheduled" reason keeps a week of dailies without touching
        # pre-migration or operator snapshots, and a global byte ceiling bounds
        # the snapshot directory across every reason.
        if kind == "db_backup":
            from forven.backups import InsufficientBackupSpace, RemoteBackupError, create_managed_db_backup
            try:
                target = await _run_sync_job(
                    create_managed_db_backup, "scheduled", timeout_seconds=600.0
                )
            except InsufficientBackupSpace as exc:
                # SKIPPED, not crashed: the snapshot is refused precisely so the
                # volume holding the live DB keeps enough room to write. Surfaced
                # as a job error so it shows up in the jobs UI — a silent skip
                # here is how you discover a month later that you have no backups.
                log.error("Scheduled DB backup skipped — %s", exc)
                return "error", str(exc)
            except RemoteBackupError as exc:
                log.error("Scheduled DB backup failed: %s", exc)
                return "error", str(exc)
            log.info("Scheduled DB backup verified: %s", os.path.basename(target))
            if _after_backup is not None:
                _after_backup()
            return "ok", None

        # The capital-slot dedupe sweep was removed with slot competition
        # (2026-10); reconcile_forven_jobs reaps its row, and a row still present
        # runs as a logged no-op.
        if kind == "capital_slot_dedupe":
            log.info("Scheduler job %s (capital_slot_dedupe) is retired; skipping", job_id)
            return "ok", None

        # Paper pool (2026-10 gate plan): retire paper strategies whose forward
        # record is clearly losing, idle or contradicts their backtest, then fill
        # free paper slots from the evidence-ranked queue. Idempotent.
        if kind == "paper_pool_tick":
            from forven.evolution import paper_pool_tick

            result = await _run_sync_job(paper_pool_tick, timeout_seconds=300.0)
            if isinstance(result, dict) and (result.get("retired") or result.get("admitted")):
                log.info(
                    "paper_pool_tick: retired %d, offered slots to %d",
                    len(result.get("retired") or []),
                    len(result.get("admitted") or []),
                )
            return "ok", None

        # Slippage monitor — audit signal vs fill quality
        if kind == "slippage_monitor":
            from forven.monitoring import run_slippage_monitor
            await _run_sync_job(
                run_slippage_monitor,
                lookback_hours=int(payload.get("lookback_hours", 168)),
                max_trades=int(payload.get("max_trades", 2000)),
            )
            return "ok", None

        # Execution-quality watchdog — nightly expected-vs-actual fill skew
        # aggregated per strategy against its modeled cost budget
        if kind == "exec_quality_watchdog":
            from forven.monitoring import run_execution_quality_watchdog
            result = await _run_sync_job(
                run_execution_quality_watchdog,
                lookback_days=int(payload.get("lookback_days", 30)),
                min_trades=int(payload.get("min_trades", 5)),
            )
            flagged = int(result.get("flagged_count") or 0) if isinstance(result, dict) else 0
            return "ok", (f"{flagged} strategy bucket(s) over cost budget" if flagged else None)

        # Live-graduation recommender — daily paper→live candidate scan; queues
        # operator approvals only (arming stays in the typed GO-LIVE flow) and
        # no-ops unless live_graduation_recommender_enabled is set
        # Live probation watchdog (forven.probation): demotions, size steps,
        # graduation and admission, as far as the automation switches allow.
        if kind == "probation_tick":
            from forven.probation import check_live_records, refresh_paper_candidates

            # One scheduler claim spans both workers, including a timed-out
            # thread. Never let the large paper pass hold the due-job drain.
            result = await _run_sync_job(check_live_records, timeout_seconds=_PROBATION_LIVE_TIMEOUT)
            log.info("Live checks complete, starting paper readiness review")
            await _run_sync_job(refresh_paper_candidates, result, timeout_seconds=_PROBATION_PAPER_TIMEOUT)
            parts = [f"{len(result.get(key) or [])} {key}" for key in ("started", "stepped", "graduated", "demoting", "demoted") if result.get(key)]
            return "ok", (", ".join(parts) if parts else f"{len(result.get('ready') or [])} ready for live review")

        # Read-only netted-cost verification for closed live probation trades.
        if kind == "probation_cost_verify":
            from forven.notifications import emit_notification
            from forven.probation import review_pending_costs

            kwargs: dict[str, object] = {"notify": emit_notification}
            if isinstance(payload, dict) and payload.get("max_strategies") is not None:
                kwargs["max_strategies"] = int(payload["max_strategies"])
            result = await _run_sync_job(
                review_pending_costs,
                timeout_seconds=_PROBATION_COST_VERIFY_TIMEOUT,
                **kwargs,
            )
            if isinstance(result, dict):
                checked = int(result.get("checked_strategies", 0) or 0)
                verified = int(result.get("verified_trades", 0) or 0)
                held = int(result.get("held_trades", 0) or 0)
                skipped = int(result.get("skipped_stale", 0) or 0)
                errors = int(result.get("errors", 0) or 0)
                if verified or held or skipped or errors:
                    note = f"{verified} verified, {held} held, {skipped} stale, {errors} error(s)"
                    log.info("Probation cost verification (%d strategies): %s", checked, note)
                    return ("error" if errors else "ok"), note
                return "ok", f"{checked} checked, no changes"
            return "error", "Probation cost verification returned no summary"

        if kind == "live_engine_replay":
            replay = _replay_live_engine
            if replay is None:
                return "error", "Live engine replay is not registered in this runtime"
            count = await _run_sync_job(replay, timeout_seconds=300)
            return "ok", f"{count} live engine replays completed"

        if kind == "live_attribution":
            refresh = _refresh_live_attribution
            if refresh is None:
                return "error", "Live attribution is not registered in this runtime"
            summary = await _run_sync_job(refresh)
            overall = summary["overall"]
            return "ok", (
                f"{overall['count']} reconciled live closes, "
                f"{overall['incomplete_or_unreconciled']} excluded"
            )

        if kind == "live_graduation_scan":
            from forven.live_graduation import run_live_graduation_scan
            result = await _run_sync_job(run_live_graduation_scan)
            if not isinstance(result, dict):
                return "ok", "recommender disabled"
            queued = len(result.get("queued") or [])
            return "ok", (
                f"{queued} graduation recommendation(s) queued" if queued
                else f"{result.get('eligible', 0)} eligible of {result.get('scanned', 0)} scanned"
            )

        if kind == "recalibrate":
            try:
                from forven.recalibrator import check_and_recalibrate
                results = await _run_sync_job(check_and_recalibrate)
                result_summary = ", ".join(
                    (
                        f"{asset}:{result.get('status')}"
                        for asset, result in results.items()
                        if isinstance(result, dict)
                    )
                )
                log.info("Recalibration job ran: %s", result_summary or "no changes")
                return "ok", None
            except Exception as e:
                log.error("Recalibration job failed: %s", e)
                return "error", str(e)

        # Testnet end-to-end execution harness — proves the full LIVE order
        # lifecycle (open -> stop mirror -> trailing tighten -> close) against
        # HL testnet, exchange-truth asserted per leg. Skips cleanly off-testnet.
        if kind == "testnet_execution_harness":
            from forven.testnet_harness import run_testnet_execution_harness
            result = await _run_sync_job(
                run_testnet_execution_harness,
                asset=payload.get("asset"),
                notional_usd=payload.get("notional_usd"),
            )
            status = str(result.get("status")) if isinstance(result, dict) else "unknown"
            if status == "failed":
                log.error("Testnet execution harness FAILED — see kv forven:testnet_harness:last_run")
                return "error", "testnet execution harness failed"
            log.info("Testnet execution harness: %s", status)
            return "ok", None

        # Propr strategy mirror — copy roster strategies' trades onto the Propr
        # challenge account (PROPR-2). Observer-only: never touches live/paper
        # execution; no-ops in microseconds while the toggle/roster are off.
        if kind == "propr_mirror_tick":
            from forven.propr_mirror import mirror_tick
            from forven.propr_runs import scheduler_result

            return scheduler_result(await _run_sync_job(mirror_tick))

        # Regime gate MTM follow-up — back-fill mark-to-market on gate ledger
        # events whose 48h horizon has passed (REGIME-GATE-1 prove-it loop).
        if kind == "regime_gate_mtm":
            from forven.regime_gate import evaluate_pending_mtm
            result = await _run_sync_job(evaluate_pending_mtm)
            if isinstance(result, dict):
                log.info(
                    "Regime gate MTM follow-up: %s evaluated, %s pending",
                    result.get("evaluated"), result.get("pending"),
                )
            return "ok", None

        # Ghost container scan — detect strategies with missing/broken containers
        if kind == "ghost_container_scan":
            from forven.db import run_daily_ghost_detection
            ghost_count, ghosts = await _run_sync_job(run_daily_ghost_detection)
            if ghost_count:
                log.warning("Ghost container scan found %d likely ghost(s)", ghost_count)
            return "ok", None

        # Decay kill-switch — immediate execution pause on threshold breach
        if kind == "decay_kill_switch":
            from forven.monitoring import run_decay_kill_switch
            result = await _run_sync_job(run_decay_kill_switch)
            triggered = result.get("triggered_count", 0) if isinstance(result, dict) else 0
            if triggered:
                log.warning("Decay kill-switch triggered for %d strategies", triggered)
            return "ok", None

        # Pending close reconciliation sweep
        if kind == "reconcile_sweep":
            from forven.scanner import sweep_pending_close_reconcile
            result = await _run_sync_job(sweep_pending_close_reconcile)
            resolved = result.get("resolved_count", 0) if isinstance(result, dict) else 0
            if resolved:
                log.info("Reconcile sweep resolved %d pending trades", resolved)
            return "ok", None

        # Source reconciliation — out-of-band cross-venue price-divergence precompute
        # that feeds the cache-only promotion gate (forven.policy). Never runs inside
        # a promotion write txn, so it is free to fetch the live venue here.
        if kind == "source_reconciliation":
            from forven.source_reconciliation import run_source_reconciliation_job
            result = await _run_sync_job(
                run_source_reconciliation_job,
                live_venue=str(payload.get("live_venue", "hyperliquid")),
                lookback_bars=int(payload.get("lookback_bars", 500)),
            )
            if isinstance(result, dict):
                log.info(
                    "Source reconciliation: %d pairs (%d ok, %d insufficient, %d errors)",
                    result.get("pairs", 0), result.get("ok", 0),
                    result.get("insufficient", 0), result.get("errors", 0),
                )
            return "ok", None

        # Market data collection — funding rates, OI, mark price
        if kind == "market_data_collect":
            from forven.market_data_collector import collect_current_snapshot
            result = await _run_sync_job(collect_current_snapshot)
            stored = result.get("stored", 0) if isinstance(result, dict) else 0
            if stored:
                log.info("Market data collector stored %d data points", stored)
            return "ok", None

        # Funding history reconciliation — self-heals historical funding coverage
        # so fresh installs converge without operator CLI invocations.
        if kind == "funding_history_reconcile":
            from forven.market_data_collector import DEFAULT_FUNDING_TARGET_DAYS, reconcile_funding_history
            target_days = int(payload.get("target_days") or DEFAULT_FUNDING_TARGET_DAYS)
            result = await _run_sync_job(reconcile_funding_history, target_days=target_days)
            backfilled = result.get("backfilled", 0) if isinstance(result, dict) else 0
            if backfilled:
                log.info("Funding history reconciliation backfilled %d asset(s)", backfilled)
            return "ok", None

        # SLA collector — one tick of the freshness queue: refresh the most
        # overdue series (all streams it owns) within the per-venue request
        # budget, stopping 30 s before this job's timeout.
        if kind == "data_sla_collect":
            from forven.dataeng.collector import TICK_TIMEOUT_MARGIN_SECONDS, run_tick

            timeout = _coerce_data_manager_timeout_seconds("data_sla_collect", payload.get("timeout_seconds"))
            await _run_sync_job(
                run_tick,
                deadline_seconds=max(5.0, timeout - TICK_TIMEOUT_MARGIN_SECONDS),
                timeout_seconds=timeout,
            )
            return "ok", None

        # Jobs the SLA collector replaced (OHLCV keep-alive, Data Engine
        # catch-up, implied-vol collect). migrate_data_sla_collector disables
        # them; a row still enabled on a half-migrated database is a no-op.
        if kind in _RETIRED_DATA_JOB_KINDS:
            log.info(
                "Scheduler job %s (%s) is retired: the SLA collector (%s) does its work; skipping",
                job_id, kind, _DATA_SLA_COLLECTOR_JOB_ID,
            )
            return "ok", None

        # DataManager — OI collection
        if kind == "data_manager_collect_oi":
            from forven.data_manager import data_manager
            result = await _run_sync_job(
                data_manager.collect_oi,
                timeout_seconds=_coerce_timeout_seconds(
                    payload.get("timeout_seconds"),
                    _DATA_MANAGER_TIMEOUT_DEFAULTS["data_manager_collect_oi"],
                ),
            )
            return "ok", None

        # DataManager — Funding rate collection
        if kind == "data_manager_collect_funding":
            from forven.data_manager import data_manager
            result = await _run_sync_job(
                data_manager.collect_funding,
                timeout_seconds=_coerce_timeout_seconds(
                    payload.get("timeout_seconds"),
                    _DATA_MANAGER_TIMEOUT_DEFAULTS["data_manager_collect_funding"],
                ),
            )
            return "ok", None

        # DataManager — Binance Vision bulk backfill
        if kind == "data_manager_backfill":
            from forven.data_manager import data_manager

            # The full download (years of daily OI / long-short / taker files
            # for every symbol) takes hours, far past the job timeout. Each run
            # works for a time budget, stops between symbols, and the next
            # hourly run resumes (days already on disk are skipped). Once a
            # run gets through every symbol the job rests for 30 days.
            done_at = _parse_iso_datetime(str(kv_get(BV_BACKFILL_DONE_KV_KEY, "") or ""))
            if done_at is not None:
                elapsed = datetime.now(timezone.utc) - done_at
                if timedelta(0) <= elapsed < timedelta(days=BV_BACKFILL_REST_DAYS):
                    return "ok", None
            budget = float(payload.get("budget_seconds") or BV_BACKFILL_BUDGET_SECONDS)
            stop = threading.Event()

            # Run fast monthly archives (funding + basis) across all symbols
            # FIRST so slow daily OI/metrics downloads (~10 min/symbol) can
            # never starve multi-year funding history.
            def _staged_bulk_backfill() -> dict:
                timer = threading.Timer(budget, stop.set)
                timer.daemon = True
                timer.start()
                try:
                    fast = data_manager.backfill(streams=("funding", "basis"), cancel_event=stop) or {}
                    slow = (
                        data_manager.backfill(streams=("ohlcv", "oi"), cancel_event=stop) or {}
                        if not stop.is_set()
                        else {"cancelled": True}
                    )
                finally:
                    timer.cancel()
                merged: dict = {}
                for sym in set(fast) | set(slow):
                    f_val = fast.get(sym)
                    s_val = slow.get(sym)
                    if isinstance(f_val, dict) or isinstance(s_val, dict):
                        merged[sym] = {
                            **(f_val if isinstance(f_val, dict) else {}),
                            **(s_val if isinstance(s_val, dict) else {}),
                        }
                    else:
                        merged[sym] = s_val if s_val is not None else f_val
                return merged

            result = await _run_sync_job(_staged_bulk_backfill, timeout_seconds=30 * 60)
            errors = [
                f"{symbol}: {key}: {value}"
                for symbol, streams in (result or {}).items()
                if isinstance(streams, dict)
                for key, value in streams.items()
                if key.endswith("_error") and value
            ]
            if errors:
                return "error", "; ".join(errors)[:2000]
            if (result or {}).get("cancelled"):
                log.info("Binance Vision backfill paused after its time budget; the next run resumes")
            elif result:
                kv_set(BV_BACKFILL_DONE_KV_KEY, datetime.now(timezone.utc).isoformat())
                log.info("Binance Vision backfill finished for every symbol")
            return "ok", None

        # DataManager — Long/Short Ratio collection
        if kind == "data_manager_collect_lsr":
            from forven.data_manager import data_manager
            await _run_sync_job(
                data_manager.collect_lsr,
                timeout_seconds=_coerce_timeout_seconds(
                    payload.get("timeout_seconds"),
                    _DATA_MANAGER_TIMEOUT_DEFAULTS["data_manager_collect_lsr"],
                ),
            )
            return "ok", None

        # DataManager — Taker Buy/Sell Volume collection
        if kind == "data_manager_collect_taker":
            from forven.data_manager import data_manager
            await _run_sync_job(
                data_manager.collect_taker_volume,
                timeout_seconds=_coerce_timeout_seconds(
                    payload.get("timeout_seconds"),
                    _DATA_MANAGER_TIMEOUT_DEFAULTS["data_manager_collect_taker"],
                ),
            )
            return "ok", None

        # DataManager — Liquidation data collection
        if kind == "data_manager_collect_liquidation":
            from forven.data_manager import data_manager
            await _run_sync_job(
                data_manager.collect_liquidations,
                timeout_seconds=_coerce_timeout_seconds(
                    payload.get("timeout_seconds"),
                    _DATA_MANAGER_TIMEOUT_DEFAULTS["data_manager_collect_liquidation"],
                ),
            )
            return "ok", None

        # DataManager — premium-index basis collection (perp basis vs index)
        if kind == "data_manager_collect_basis":
            from forven.data_manager import data_manager
            await _run_sync_job(
                data_manager.collect_basis,
                timeout_seconds=_coerce_timeout_seconds(
                    payload.get("timeout_seconds"),
                    _DATA_MANAGER_TIMEOUT_DEFAULTS["data_manager_collect_basis"],
                ),
            )
            return "ok", None

        # Hyperliquid funding snapshot (PORT-HLFUND-1): one info call captures
        # every HL perp's current hourly funding into the lake. It stays a fixed hourly job because a
        # missed hour can never be fetched later; the venue candles this job
        # used to collect are refreshed by the SLA collector.
        if kind == "hl_venue_collect":
            from forven.dataeng.venue import collect_hl_funding_snapshot

            await _run_sync_job(
                collect_hl_funding_snapshot,
                timeout_seconds=_coerce_timeout_seconds(
                    payload.get("timeout_seconds"),
                    _DATA_MANAGER_TIMEOUT_DEFAULTS["hl_venue_collect"],
                ),
            )
            return "ok", None

        # DataManager — Fear & Greed Index collection
        if kind == "data_manager_collect_fng":
            from forven.data_manager import data_manager
            await _run_sync_job(
                data_manager.collect_fear_greed,
                timeout_seconds=_coerce_timeout_seconds(
                    payload.get("timeout_seconds"),
                    _DATA_MANAGER_TIMEOUT_DEFAULTS["data_manager_collect_fng"],
                ),
            )
            return "ok", None

        # DataManager — Macro indicators collection (yfinance)
        if kind == "data_manager_collect_macro":
            from forven.data_manager import data_manager
            await _run_sync_job(
                data_manager.collect_macro,
                timeout_seconds=_coerce_timeout_seconds(
                    payload.get("timeout_seconds"),
                    _DATA_MANAGER_TIMEOUT_DEFAULTS["data_manager_collect_macro"],
                ),
            )
            return "ok", None

        # DataManager — BTC Dominance collection
        if kind == "data_manager_collect_btcdom":
            from forven.data_manager import data_manager
            await _run_sync_job(
                data_manager.collect_btc_dominance,
                timeout_seconds=_coerce_timeout_seconds(
                    payload.get("timeout_seconds"),
                    _DATA_MANAGER_TIMEOUT_DEFAULTS["data_manager_collect_btcdom"],
                ),
            )
            return "ok", None

        # Gauntlet step loop — advance every non-terminal gauntlet workflow
        # by one step. Without this, workflows created at quick_screen
        # promotion sit in `pending` forever because the only other caller
        # of `resume_workflow` is the manual HTTP router.
        if kind == "gauntlet_step_loop":
            from forven.data import DATA_DIR
            from forven.db import get_db_best_effort
            from forven.gauntlet.engine import tick_active_gauntlet_workflows
            from forven.gauntlet.portfolio_fit import peer_replays
            from forven.paper_revalidation import start_pass
            from forven.policy import valid_paper_replay_tests
            from forven.source_reconciliation import divergence_key
            from forven.strategies.concurrency import try_replay_slot
            from forven.strategies.registry import discover as register_strategies

            # Recheck only existing paper allocations. Discovery, SQLite waits
            # and compute stay off the scanner and scheduler event loop.
            # A dropped completion leaves a claimed replay behind. Allow this
            # background thread to wait out short writes on busy upgrades.
            start_pass(
                functools.partial(get_db_best_effort, timeout_seconds=5.0),
                DATA_DIR, divergence_key, valid_paper_replay_tests, register_strategies,
                replay_slot=try_replay_slot, peer_replays=peer_replays, scheduled=bool(job.get("_scheduled_due")),
            )
            # max_workflows: cover the full 50-slot gauntlet WIP cap so every active
            # workflow is eligible each tick (FIFO), not just the oldest 20.
            max_workflows = (
                int(payload.get("max_workflows", 50)) if isinstance(payload, dict) else 50
            )
            # max_steps_per_workflow: advance several steps per visit. With 1, a
            # ~12-step candidate needed ~12 ticks (~24 min) of pure scheduling latency
            # before any real compute, because each cheap step (quick_screen / gate /
            # timeframe_sweep / apply_optimized_defaults / confirmation) costs a full
            # tick. The deadline below + FIFO ordering bound any single workflow's
            # share of a tick, so advancing a few cheap steps at once is safe.
            max_steps_per_workflow = (
                int(payload.get("max_steps_per_workflow", 4)) if isinstance(payload, dict) else 4
            )
            # Self-limit the tick to a wall-clock budget BELOW the 300s job timeout
            # (50s margin), so a slow late-claimed step can't overrun the timeout and
            # leave an orphaned worker thread holding the job lock.
            _step_timeout = 300
            report = await _run_sync_job(
                tick_active_gauntlet_workflows,
                max_workflows=max_workflows,
                max_steps_per_workflow=max_steps_per_workflow,
                deadline_seconds=max(60.0, float(_step_timeout) - 50.0),
                timeout_seconds=_step_timeout,
            )
            if isinstance(report, dict) and report.get("ok") is False:
                failed = [entry["sweep"] for entry in report.get("errors", []) if entry.get("sweep")]
                detail = ", ".join(failed) or "workflow processing"
                return "error", f"Gauntlet tick failed during {detail}. Check the scheduler logs."
            return "ok", None

        # Phantom recovery sweep — headless counterpart to the read-triggered
        # inline recovery. Finds strategies stuck in gauntlet/backtesting with no
        # canonical backtest and schedules recovery. Without this an autonomous
        # (no-UI) deployment never recovers a phantom because the only other
        # trigger is a strategy-row READ. Idempotent + bounded (single-worker
        # replay executor), dedup enforced inside schedule_inline_phantom_recovery.
        if kind == "phantom_sweep":
            from forven.phantom_recovery import run_phantom_recovery_sweep
            limit = int(payload.get("limit", 5)) if isinstance(payload, dict) else 5
            await _run_sync_job(run_phantom_recovery_sweep, limit=limit, timeout_seconds=120)
            return "ok", None

        # Weekly funnel report (digest)
        if kind == "weekly_funnel_report":
            from forven.jobs.weekly_funnel_report import run_weekly_funnel_report_job
            from forven.notifications import emit_notification
            days = int(payload.get("days", 7)) if isinstance(payload, dict) else 7

            def _weekly_funnel_report() -> None:
                with get_db() as conn:
                    run_weekly_funnel_report_job(conn, emit_notification, days)

            await _run_sync_job(_weekly_funnel_report)
            return "ok", None

        # Paper-only Cross-Sectional Volatility-Adjusted Momentum daily rebalance
        if kind == "xs_momentum_paper_rebalance":
            from forven.xs_momentum_paper import rebalance_xs_momentum_paper

            res = await _run_sync_job(rebalance_xs_momentum_paper, timeout_seconds=120)
            if not (isinstance(res, dict) and res.get("ok")):
                return "error", str((res or {}).get("error") or "xs_momentum_paper_rebalance failed")
            return "ok", None

        # Overnight Pipeline Summary
        if kind == "overnight_summary":
            from forven.jobs.overnight_summary import run_overnight_summary_job
            lookback = int(payload.get("lookback_hours", 12)) if isinstance(payload, dict) else 12
            await _run_sync_job(run_overnight_summary_job, lookback)
            return "ok", None

        error = f"Unknown scheduler job kind: {kind or '<missing>'}"
        log.error("Job %s rejected: %s", job_name, error)
        return "error", error

    except asyncio.TimeoutError:
        log.error("Job %s timed out", job_name)
        return "error", "Job execution timed out"
    except Exception as e:
        log.error("Job %s error: %s", job_name, e)
        return "error", str(e)


_PENDING_EXPIRY_MINUTES = 120  # Cancel pending tasks older than 2 hours
_BRAIN_QUEUE_MAX_PENDING = 15  # Default soft cap on pending brain_invoke tasks
_BRAIN_QUEUE_PRUNE_GRACE_MINUTES = 10  # Don't prune brain_invoke rows younger than this
_BRAIN_QUEUE_HARD_CEILING = 200  # Absolute cap — prune oldest regardless once exceeded


def _brain_queue_soft_cap() -> int:
    """Operator-tunable soft cap on the pending brain_invoke queue (default 15)."""
    try:
        settings = kv_get("forven:settings")
        if isinstance(settings, dict):
            raw = settings.get("brain_queue_max_pending")
            if raw is not None:
                return max(1, int(raw))
    except Exception:
        pass
    return _BRAIN_QUEUE_MAX_PENDING


def _expire_old_pending_tasks() -> None:
    """Cancel stale pending tasks and prune excess brain callbacks."""
    from forven.db import QUEUE_REENTRY_PREFIX, agent_enabled

    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=_PENDING_EXPIRY_MINUTES)).isoformat()
    try:
        soft_cap = _brain_queue_soft_cap()
        with get_db() as conn:
            # A long wait for an approval or an offline restart is not time
            # spent waiting for a worker. Use indexed, short-lived markers
            # so the next tick cannot immediately cancel freshly queued work.
            conn.execute(
                "DELETE FROM kv WHERE key GLOB ? AND (datetime(updated_at) IS NULL OR datetime(updated_at) < datetime(?))",
                (QUEUE_REENTRY_PREFIX + "*", cutoff),
            )
            brain_prefix = QUEUE_REENTRY_PREFIX + "-"
            # Expire old pending agent tasks. A task with retry_at set is under
            # MANAGED retry/backoff (rate-limit, transient, or missing-creds wait)
            # and is intentionally pending until its scheduled time — it must NOT
            # be reaped as "stuck", or long-backoff retries die at the 2h cutoff.
            result = conn.execute(
                "UPDATE agent_tasks SET status='cancelled', error='Expired: pending too long', completed_at=? "
                "WHERE status='pending' AND retry_at IS NULL AND datetime(created_at) < datetime(?) "
                "AND NOT EXISTS (SELECT 1 FROM kv WHERE key=? || agent_tasks.id) "
                "AND NOT EXISTS (SELECT 1 FROM agents a WHERE a.id=agent_tasks.agent_id AND a.enabled=0)",
                (datetime.now(timezone.utc).isoformat(), cutoff, QUEUE_REENTRY_PREFIX),
            )
            expired_agents = max(int(result.rowcount or 0), 0)

            # A paused Brain is not stuck. Leave its pending evidence intact
            # until it is enabled again, including during queue pruning.
            brain_active = agent_enabled(conn, "brain")
            result2 = conn.execute(
                "UPDATE tasks SET status='cancelled', error='Expired: pending too long', completed_at=? "
                "WHERE status='pending' AND retry_at IS NULL AND datetime(created_at) < datetime(?) "
                "AND NOT EXISTS (SELECT 1 FROM kv WHERE key=? || tasks.id) "
                "AND (? OR type<>'brain_invoke')",
                (datetime.now(timezone.utc).isoformat(), cutoff, brain_prefix, brain_active),
            )
            if not brain_active:
                return
            expired_brain = max(int(result2.rowcount or 0), 0)

            # Prune excess brain_invoke queue. A catch-up burst on app reopen can
            # briefly push the pending count over the soft cap with DISTINCT routine
            # + operator dispatches; silently cancelling the oldest (the previous
            # behaviour) dropped real, not-yet-run work. So prune carefully:
            #   1. Only rows past a short GRACE window (let a fresh burst drain).
            #   2. Only coalesce generic pings. An operator request, a callback,
            #      a review and a managed retry each own distinct work.
            #   3. An absolute HARD ceiling still prunes oldest-regardless so
            #      excluding routines can never grow the queue without bound.
            grace_cutoff = (
                datetime.now(timezone.utc) - timedelta(minutes=_BRAIN_QUEUE_PRUNE_GRACE_MINUTES)
            ).isoformat()
            pending_count = conn.execute(
                "SELECT COUNT(*) as c FROM tasks WHERE type='brain_invoke' AND status='pending'"
            ).fetchone()["c"]
            pruned_brain = 0
            if pending_count > soft_cap:
                excess = pending_count - soft_cap
                generic = conn.execute(
                    "UPDATE tasks SET status='cancelled', completed_at=?, error='Pruned: brain queue overflow (generic ping)' "
                    "WHERE id IN ("
                    "  SELECT id FROM tasks WHERE type='brain_invoke' AND status='pending' "
                    "    AND datetime(created_at) < datetime(?) AND retry_at IS NULL "
                    "    AND NOT EXISTS (SELECT 1 FROM kv WHERE key=? || tasks.id AND datetime(updated_at)>=datetime(?)) "
                    "    AND COALESCE(source,'system')='system' "
                    "    AND CASE WHEN json_valid(payload) THEN "
                    "      COALESCE(json_extract(payload, '$.routine_id'), '') = '' "
                    "      AND COALESCE(json_extract(payload, '$.job_id'), '') = '' "
                    "      AND (json_extract(payload, '$.source') = 'keepalive' OR ("
                    "        COALESCE(json_extract(payload, '$.source'), '') = '' "
                    "        AND COALESCE(json_extract(payload, '$.message'), '') = '')) "
                    "    END "
                    "  ORDER BY priority ASC, created_at ASC LIMIT ?"
                    ")",
                    (datetime.now(timezone.utc).isoformat(), grace_cutoff, brain_prefix, grace_cutoff, excess),
                )
                pruned_brain += max(int(generic.rowcount or 0), 0)
            # Hard-ceiling backstop: a genuinely runaway queue is pruned oldest-first
            # regardless of routine_id so it cannot grow unbounded.
            hard_pending = conn.execute(
                "SELECT COUNT(*) as c FROM tasks WHERE type='brain_invoke' AND status='pending'"
            ).fetchone()["c"]
            if hard_pending > _BRAIN_QUEUE_HARD_CEILING:
                overflow = hard_pending - _BRAIN_QUEUE_HARD_CEILING
                hard = conn.execute(
                    "UPDATE tasks SET status='cancelled', completed_at=?, error='Pruned: brain queue hard ceiling' "
                    "WHERE id IN ("
                    "  SELECT id FROM tasks WHERE type='brain_invoke' AND status='pending' "
                    "  ORDER BY priority ASC, created_at ASC LIMIT ?"
                    ")",
                    (datetime.now(timezone.utc).isoformat(), overflow),
                )
                pruned_brain += max(int(hard.rowcount or 0), 0)
            if pruned_brain:
                log.warning(
                    "Brain queue prune: cancelled %d brain_invoke task(s) (pending was %d, soft cap %d)",
                    pruned_brain, pending_count, soft_cap,
                )
                # A separate kv_set would wait on our own uncommitted UPDATE.
                conn.execute(
                    "INSERT INTO kv(key, value, updated_at) VALUES ('brain_queue_pruned_total', ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = CAST(kv.value AS INTEGER) + excluded.value, "
                    "updated_at = excluded.updated_at",
                    (pruned_brain, datetime.now(timezone.utc).isoformat()),
                )
            expired_brain += pruned_brain

            if expired_agents or expired_brain:
                log.info("Task expiration: %d agent tasks, %d brain tasks cancelled", expired_agents, expired_brain)
    except Exception as e:
        log.error("Task expiration error: %s", e)


async def _execute_claimed_scheduler_job(job: dict) -> bool:
    """Run a job after its DB lock has been acquired and persist completion."""
    from forven.async_utils import contain_process_exit
    job_id = str(job.get("id"))
    _per_job_timeout = _job_hard_timeout_seconds(job)
    dispatched = False

    async def dispatch() -> tuple[str, str | None]:
        nonlocal dispatched
        dispatched = True
        return await run_job(job)

    context_token = _CURRENT_SCHEDULER_JOB_ID.set(job_id)
    try:
        if job.get("_scheduled_due") and is_autonomy_paused():
            status, error = "paused", "System in manual mode — autonomous jobs disabled"
        else:
            status, error = await asyncio.wait_for(
                contain_process_exit(dispatch()), timeout=_per_job_timeout,
            )
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is None or current.cancelling():
            # A tick watchdog can interrupt the await after the job has
            # already acted. Retire that slot, even if its worker has just
            # finished. A job cancelled before dispatch remains due.
            if dispatched and job.get("running_since") and job.get("_scheduled_due"):
                try:
                    _finish_claimed_scheduler_job(
                        job, "error", "Job cancelled after dispatch. Check the outcome before retrying.",
                    )
                except Exception:
                    log.exception("Failed to record cancellation of scheduled job %s", job_id)
            raise
        # Awaiting an independently cancelled dependency also raises
        # CancelledError. Only cancellation of the loop itself means stop.
        log.error("Scheduler job %s lost a cancelled dependency", job_id)
        status, error = "error", "A job dependency was cancelled before completion."
    except asyncio.TimeoutError:
        log.error(
            "Job %s exceeded per-job hard timeout (%.0fs) — marking error",
            job_id, _per_job_timeout,
        )
        status, error = "error", f"Hard timeout exceeded ({_per_job_timeout:.0f}s)"
    except Exception as e:
        log.error("Scheduler run_job failed for %s: %s", job_id, e)
        status, error = "error", str(e)
    finally:
        _CURRENT_SCHEDULER_JOB_ID.reset(context_token)

    return _finish_claimed_scheduler_job(job, status, error)


def _finish_claimed_scheduler_job(job: dict, status: str, error: str | None) -> bool:
    """Commit the attempt against its original claim before allowing a later run."""
    job_id = str(job.get("id"))
    # B-30: a timed-out sync job's worker thread cannot be killed and may still
    # be running. Releasing running_since now would let the next due tick start
    # a duplicate (chronic double-execution of e.g. the gauntlet step loop).
    # Keep the lock; _reap_zombie_job_threads releases it when the thread exits.
    claimed_at = job.get("running_since")
    zombie_held = status == "error" and _job_has_live_zombie_threads(job_id)
    if zombie_held:
        log.error(
            "Job %s stopped awaiting a worker thread that is still running — keeping "
            "the scheduler lock to prevent double-execution (released when the "
            "thread exits)",
            job_id,
        )

    schedule_error = False
    try:
        next_run_str = _compute_next_run(
            job["schedule_type"], job["schedule_expr"],
            job.get("timezone", "UTC"), job_id=str(job.get("id") or ""),
        )
    except Exception as e:
        # Fallback: schedule next run at a reasonable interval so the job
        # doesn't get stuck with no next_run.
        log.error("Scheduler schedule compute failed for %s: %s — using fallback interval", job_id, e)
        try:
            fallback_seconds = _job_running_stale_seconds(job)
            next_run_str = (datetime.now(timezone.utc) + timedelta(seconds=fallback_seconds)).isoformat()
        except Exception:
            next_run_str = (datetime.now(timezone.utc) + timedelta(seconds=3600)).isoformat()
        schedule_error = True
        status, error = "error", f"scheduler next-run error: {e}"

    claimed_due = job.get("_scheduled_due")
    updated = _update_job_state(
        job_id, status, error, next_run_str, keep_lock=zombie_held,
        claimed_at=claimed_at, claimed_due=claimed_due,
    )
    if zombie_held:
        _release_job_lock_after_worker_exit(job_id, claimed_at)
    if not updated:
        if claimed_at and claimed_due and not zombie_held:
            # A schedule edit replaces the due slot while its worker still
            # owns the lock. Release just that lock when the worker exits.
            with get_db() as conn:
                conn.execute(
                    """UPDATE scheduler_jobs SET running_since=NULL
                       WHERE id=? AND running_since=? AND next_run_at IS NOT ?""",
                    (job_id, claimed_at, claimed_due),
                )
        log.info("Discarding completion from a superseded scheduler claim for %s", job_id)
        return False
    if schedule_error:
        return False
    _record_scheduler_tick_progress()
    if job_id in _DEFERRABLE_JOBS:
        _clear_user_priority_defer(job_id)
    return status == "ok"


async def _execute_background_scheduler_job(job: dict) -> bool:
    job_id = str(job.get("id"))
    try:
        return await _execute_claimed_scheduler_job(job)
    finally:
        _SCHEDULER_BACKGROUND_JOB_IDS.discard(job_id)


def _start_background_scheduler_job(job: dict) -> asyncio.Task[bool] | None:
    job_id = str(job.get("id"))
    if not job_id:
        return None
    if job_id in _SCHEDULER_BACKGROUND_JOB_IDS:
        return None
    _SCHEDULER_BACKGROUND_JOB_IDS.add(job_id)
    task = asyncio.create_task(
        _execute_background_scheduler_job(dict(job)),
        name=f"forven-scheduler-job:{job_id}",
    )
    _SCHEDULER_BACKGROUND_TASKS.add(task)

    def _discard_background_task(done_task: asyncio.Task) -> None:
        _SCHEDULER_BACKGROUND_TASKS.discard(done_task)
        try:
            done_task.result()
        except asyncio.CancelledError:
            # Cancellation before the coroutine's first step skips its
            # finally block. A restarted scheduler must be able to claim it.
            if not _job_has_live_background_task(job_id):
                _SCHEDULER_BACKGROUND_JOB_IDS.discard(job_id)
            log.info("Background scheduler job %s was cancelled", job_id)
        except Exception as exc:
            log.error("Background scheduler job %s crashed: %s", job_id, exc)

    task.add_done_callback(_discard_background_task)
    return task


async def tick(*, scanner_poll_seconds: float = 30.0) -> None:
    """Check all enabled jobs and run any that are due."""
    _record_scheduler_tick_progress(started=True)
    _apply_runtime_scheduler_overrides()
    _sync_data_collector_cadence()
    runtime_task_timeouts = _load_runtime_task_timeout_settings()
    now = datetime.now(timezone.utc)
    recovered_job_locks = recover_stale_scheduler_job_locks(now=now)
    if recovered_job_locks:
        log.warning("Scheduler recovered %d stale job lock(s)", recovered_job_locks)
    timed_out_tasks = reap_long_running_agent_tasks(runtime_task_timeouts["agent_task_timeout_minutes"])
    if timed_out_tasks:
        log.warning("Scheduler task reaper marked %d long-running agent task(s) as failed", timed_out_tasks)
    try:
        recovered = recover_stale_running_tasks(stale_minutes=runtime_task_timeouts["stale_recovery_minutes"])
        total_recovered = sum(recovered.values())
        if total_recovered:
            log.warning("Stale recovery: %s", recovered)
    except Exception as e:
        log.error("Stale recovery error: %s", e)
    # Previously this only ran at API startup, so a gauntlet step crashed
    # mid-run stayed `running` until the next restart — claim_next_step()
    # then refused to advance the workflow, and the gauntlet appeared
    # permanently stuck. Running it every tick ensures dead steps get
    # transitioned to blocked_runtime (retryable) within one stale window.
    try:
        from forven.gauntlet.engine import recover_stale_running_steps

        gauntlet_stale = recover_stale_running_steps(
            stale_after_minutes=int(runtime_task_timeouts.get("gauntlet_stale_minutes", 30))
        )
        if gauntlet_stale.get("blocked_runtime"):
            log.warning(
                "Gauntlet stale recovery: %d step(s) marked blocked_runtime",
                gauntlet_stale["blocked_runtime"],
            )
    except Exception as e:
        log.error("Gauntlet stale recovery error: %s", e)
    _expire_old_pending_tasks()
    try:
        from forven.control_plane.approvals import expire_overdue_approvals

        expired = expire_overdue_approvals()
        if expired:
            log.info("Expired %d overdue approval(s)", expired)
    except Exception as exc:
        log.warning("Approval-expiry sweep failed: %s", exc)
    jobs = get_enabled_jobs()
    # Keep foreground mutations such as paper pool changes in order. The
    # Propr mirror uses a separate profile lock for scheduled and manual runs.
    # While awaiting one, recheck the scanners and SLA collector. Fresh polls
    # supersede the original snapshot, even for disabled or completed jobs.
    refreshed = asyncio.Event()
    poller = asyncio.create_task(
        _poll_during_drain(scanner_poll_seconds, refreshed), name="forven-scheduler-scan-poll",
    )
    try:
        await _dispatch_due_jobs(jobs, now, refreshed)
    finally:
        poller.cancel()
        await asyncio.gather(poller, return_exceptions=True)


async def _poll_during_drain(interval_seconds: float, refreshed: asyncio.Event) -> None:
    while True:
        await asyncio.sleep(interval_seconds)
        refreshed.set()
        try:
            due_candidates = [
                job for job in get_enabled_jobs()
                if job["id"] in _POLL_DURING_DRAIN
                and _scheduler_job_kind(job) == _POLL_DURING_DRAIN[job["id"]]
            ]
            await _dispatch_due_jobs(due_candidates, datetime.now(timezone.utc))
        except Exception:
            log.exception("Background job poll failed during scheduler drain; retrying next interval")


async def _dispatch_due_jobs(
    jobs: list[dict], now: datetime, refreshed: asyncio.Event | None = None,
) -> None:
    user_active = is_user_active()
    # Local to one dispatch. Never join a prior bar, a different cadence,
    # a manual scan or an execution job claimed by another scheduler.
    scans: dict[tuple[datetime, str], asyncio.Task[bool]] = {}
    for next_dt, job in _get_due_jobs(jobs, now):
        if refreshed is not None and refreshed.is_set() and job["id"] in _POLL_DURING_DRAIN:
            continue
        _record_scheduler_tick_progress()
        # A pause must not release an active background job's DB claim.
        if str(job.get("id")) in _SCHEDULER_BACKGROUND_JOB_IDS:
            continue
        # Preserve the exact stored timestamp, including legacy ISO formatting.
        due = job.get("next_run_at")
        if is_autonomy_paused():
            try:
                next_run_str = _compute_next_run(
                    job["schedule_type"],
                    job["schedule_expr"],
                    job.get("timezone", "UTC"),
                    job_id=str(job.get("id") or ""),
                )
            except Exception as e:
                msg = f"scheduler next-run error: {e}"
                log.error("Scheduler schedule compute failed for %s: %s", job.get("id"), msg)
                _job_error_state(job["id"], msg, unclaimed_due=due)
                continue
            _skip_due_job(
                str(job["id"]),
                status="paused",
                reason="System in manual mode — autonomous jobs disabled",
                next_run=next_run_str,
                unclaimed_due=due,
            )
            continue
        if job.get("id") in _GENERATION_JOB_IDS and is_generation_paused():
            try:
                next_run_str = _compute_next_run(
                    job["schedule_type"],
                    job["schedule_expr"],
                    job.get("timezone", "UTC"),
                    job_id=str(job.get("id") or ""),
                )
            except Exception as e:
                msg = f"scheduler next-run error: {e}"
                log.error("Scheduler schedule compute failed for %s: %s", job.get("id"), msg)
                _job_error_state(job["id"], msg, unclaimed_due=due)
                continue
            _skip_due_job(
                str(job["id"]),
                status="paused",
                reason="Strategy generation paused by operator",
                next_run=next_run_str,
                unclaimed_due=due,
            )
            log.info(
                "Skipping generation job %s because strategy generation is paused",
                job.get("id"),
            )
            continue
        if job.get("id") in _AUTONOMY_BACKPRESSURE_JOB_IDS:
            try:
                backpressure_active, backpressure_reason = _autonomy_backpressure_status()
            except Exception as exc:
                log.warning("Autonomy backpressure check failed: %s", exc)
                backpressure_active, backpressure_reason = False, ""
            if backpressure_active:
                try:
                    next_run_str = _compute_next_run(
                        job["schedule_type"],
                        job["schedule_expr"],
                        job.get("timezone", "UTC"),
                        job_id=str(job.get("id") or ""),
                    )
                except Exception as e:
                    log.error("Scheduler schedule compute failed for %s: %s", job.get("id"), e)
                    _job_error_state(job["id"], str(e), unclaimed_due=due)
                    continue
                _skip_due_job(
                    str(job["id"]),
                    status="backpressure",
                    reason=backpressure_reason,
                    next_run=next_run_str,
                    unclaimed_due=due,
                )
                log.warning(
                    "Skipping autonomous job %s — %s",
                    job.get("id"),
                    backpressure_reason,
                )
                continue
        # Pipeline saturation gate — stop creating new strategies when
        # the pipeline has too many active containers. Testing still runs
        # to drain the backlog.
        if job.get("id") in _PIPELINE_INTAKE_JOB_IDS:
            try:
                from forven.lab_features import is_pipeline_saturated
                saturated, active_count, sat_reason = is_pipeline_saturated()
                if saturated:
                    try:
                        next_run_str = _compute_next_run(
                            job["schedule_type"],
                            job["schedule_expr"],
                            job.get("timezone", "UTC"),
                            job_id=str(job.get("id") or ""),
                        )
                    except Exception as e:
                        log.error("Scheduler schedule compute failed for %s: %s", job.get("id"), e)
                        _job_error_state(job["id"], str(e), unclaimed_due=due)
                        continue
                    _skip_due_job(
                        str(job["id"]),
                        status="saturated",
                        reason=sat_reason,
                        next_run=next_run_str,
                        unclaimed_due=due,
                    )
                    log.warning(
                        "Skipping intake job %s — %s",
                        job.get("id"),
                        sat_reason,
                    )
                    continue
            except Exception as exc:
                log.warning("Pipeline saturation check failed: %s", exc)
        # Defer non-critical jobs while user is actively running tests
        if user_active and job.get("id") in _DEFERRABLE_JOBS:
            should_defer, elapsed = _should_defer_job_for_user_activity(job["id"], now)
            if should_defer:
                log.info(
                    "Deferring job %s — user active (%ds/%ds priority window)",
                    job.get("id"),
                    elapsed,
                    _USER_PRIORITY_MAX_DEFER_SECONDS,
                )
                continue
        elif job.get("id") in _DEFERRABLE_JOBS:
            _clear_user_priority_defer(job["id"])
        if _job_has_live_zombie_threads(str(job.get("id"))):
            # B-30: a previous run's worker thread is still alive — claiming
            # (even via the stale takeover in _try_mark_job_running) would
            # double-execute the job against its own zombie.
            log.warning(
                "Skipping due job %s — previous run's worker thread is still alive",
                job.get("id"),
            )
            continue
        if _should_run_scheduler_job_in_background(job) and str(job.get("id") or "") in _SCHEDULER_BACKGROUND_JOB_IDS:
            continue
        if not _try_mark_job_running(
            job["id"],
            now,
            stale_seconds=_job_running_stale_seconds(job),
            expected_due=due,
        ):
            continue
        job = {**job, "running_since": now.isoformat(), "_scheduled_due": due}

        if _should_run_scheduler_job_in_background(job):
            aligned = (job.get("schedule_type") == "interval" and job["id"] in _BAR_ALIGNED_JOB_IDS
                       and _scheduler_job_kind(job) == _BAR_ALIGNED_JOB_KINDS[job["id"]])
            slot = (next_dt, str(job.get("schedule_expr")))
            if aligned and job["id"] == "forven-scanner-signal" and slot in scans:
                job = {**job, "_same_bar_execution": scans[slot]}
            task = _start_background_scheduler_job(job)
            if task:
                if aligned and job["id"] == "forven-scanner-hourly":
                    scans[slot] = task
                log.info("Started long scheduler job %s in background", job.get("id"))
                _record_scheduler_tick_progress()
            continue

        await _execute_claimed_scheduler_job(job)


def _log_resolved_config_snapshot():
    """P0-5: Emit resolved runtime config at startup for audit trail."""
    try:
        settings = kv_get("forven:settings", {})
        pipeline_thresholds = kv_get("forven:pipeline_thresholds", {})
        pipeline_settings = kv_get("forven:pipeline:settings", {})
        runtime_task_timeouts = _load_runtime_task_timeout_settings()

        snapshot = {
            "forven_settings": settings if isinstance(settings, dict) else {},
            "pipeline_thresholds": pipeline_thresholds if isinstance(pipeline_thresholds, dict) else {},
            "pipeline_settings": pipeline_settings if isinstance(pipeline_settings, dict) else {},
            "scheduler_constants": {
                "agent_task_timeout_minutes": runtime_task_timeouts["agent_task_timeout_minutes"],
                "evolution_testing_timeout_seconds": _EVOLUTION_TESTING_TIMEOUT_SECONDS,
                "job_running_stale_seconds": _JOB_RUNNING_STALE_SECONDS,
                "stale_recovery_minutes": runtime_task_timeouts["stale_recovery_minutes"],
                "scanner_job_timeout_seconds": _SCANNER_JOB_TIMEOUT_SECONDS,
            },
            "timestamp": _now_iso(),
        }
        log.info("Resolved runtime config snapshot: %s", json.dumps(snapshot, default=str))
        log_activity("info", "scheduler", "Startup config snapshot", snapshot)
    except Exception as exc:
        log.warning("Failed to log config snapshot at startup: %s", exc)


def _verify_signal_execution_cadence():
    """P4-1: Verify signal/execution intervals at startup and log cadence configuration."""
    try:
        runtime_task_timeouts = _load_runtime_task_timeout_settings()
        with get_db() as conn:
            scanner_job = conn.execute(
                "SELECT schedule_type, schedule_expr FROM scheduler_jobs WHERE id = 'forven-scanner-hourly'"
            ).fetchone()
        scanner_schedule = dict(scanner_job) if scanner_job else {"schedule_type": "unknown", "schedule_expr": "unknown"}

        log.info(
            "P4-1 Cadence verification: scanner=%s/%s, agent_timeout=%dmin, evolution_timeout=%ds",
            scanner_schedule.get("schedule_type"), scanner_schedule.get("schedule_expr"),
            runtime_task_timeouts["agent_task_timeout_minutes"], _EVOLUTION_TESTING_TIMEOUT_SECONDS,
        )
        log_activity("info", "scheduler", "Cadence verification at startup", {
            "scanner_schedule": scanner_schedule,
            "agent_task_timeout_minutes": runtime_task_timeouts["agent_task_timeout_minutes"],
            "evolution_testing_timeout_seconds": _EVOLUTION_TESTING_TIMEOUT_SECONDS,
        })
    except Exception as exc:
        log.warning("Cadence verification failed: %s", exc)


_SCHEDULER_CIRCUIT_BREAKER_ALERT = 5
_SCHEDULER_CIRCUIT_BREAKER_REINIT = 20
_SCHEDULER_CIRCUIT_BREAKER_TERMINATE = 50

# Self-watchdog: a tick that wedges (deadlocks on a lock, hangs on a never-
# returning await) would otherwise stall the whole loop silently with no
# recovery — this no-bot deployment has nothing else to restart it. Bounding
# each tick turns a hang into a TimeoutError that feeds the circuit breaker
# (which escalates to reinit/terminate -> watchdog restart). Set above the
# largest in-tick job timeout (600s) so legitimate heavy ticks
# never trip it; only a genuine wedge does.
_SCHEDULER_TICK_WATCHDOG_SECONDS = 900.0


# In-process scheduler liveness timestamp. Updated on every tick BEFORE the
# best-effort KV heartbeat writes, so it is recorded even when those writes are
# silently dropped under SQLite contention. health_monitor reads this in-process
# (same process as the loop) as a liveness fallback so a dropped heartbeat can't
# falsely flip the scheduler RED while the loop is actually fine — the root of
# the "the app does not seem to be moving" misperception.
_LAST_TICK_AT: datetime | None = None


def get_last_tick_at() -> datetime | None:
    """Most recent scheduler tick time, tracked in-process (never dropped)."""
    return _LAST_TICK_AT


def _gauntlet_worker_sample(checked_at: str) -> dict[str, object]:
    """Sample in the scheduler process. API workers have independent pools."""
    try:
        from forven.gauntlet.worker import runtime_status

        active = runtime_status()["active_steps"]
    except Exception:
        # A missing measurement must not prevent the heartbeat from landing.
        log.debug("Gauntlet worker count unavailable", exc_info=True)
        active = None
    return {"active": active, "checked_at": checked_at}


def _record_scheduler_tick_success() -> None:
    """Write scheduler progress heartbeat for watchdog consumption."""
    global _LAST_TICK_AT
    now = datetime.now(timezone.utc)
    _LAST_TICK_AT = now
    try:
        now_iso = now.isoformat()
        kv_set_many_best_effort({
            "scheduler:last_successful_tick": now_iso,
            "scheduler:gauntlet_workers": _gauntlet_worker_sample(now_iso),
            "scheduler:last_progress_at": now_iso,
            "scheduler:consecutive_errors": "0",
        })
    except Exception as exc:
        log.warning("Failed to record scheduler tick success: %s", exc)


def _record_scheduler_tick_progress(*, started: bool = False) -> None:
    """Emit an in-flight heartbeat while the due queue is still draining."""
    global _LAST_TICK_AT
    now = datetime.now(timezone.utc)
    _LAST_TICK_AT = now
    try:
        now_iso = now.isoformat()
        sample = {
            "scheduler:last_progress_at": now_iso,
            "scheduler:gauntlet_workers": _gauntlet_worker_sample(now_iso),
        }
        if started:
            sample["scheduler:last_tick_started"] = now_iso
        kv_set_many_best_effort(sample)
    except Exception as exc:
        log.warning("Failed to record scheduler tick progress: %s", exc)


def _record_scheduler_tick_failure(error: Exception) -> int:
    """Increment consecutive error counter and return new count."""
    try:
        raw = kv_get("scheduler:consecutive_errors", "0")
        count = int(raw if raw is not None else 0) + 1
        now_iso = datetime.now(timezone.utc).isoformat()
        kv_set_many_best_effort({
            "scheduler:consecutive_errors": str(count),
            "scheduler:last_error": str(error)[:500],
            "scheduler:last_error_at": now_iso,
            "scheduler:last_progress_at": now_iso,
        })
        return count
    except Exception as exc:
        log.warning("Failed to record scheduler tick failure: %s", exc)
        return 1


def _scheduler_sleep_seconds(max_seconds: float) -> float:
    """Sleep up to ``max_seconds``, waking on time for the next bar-aligned scanner job
    instead of adding up to ``max_seconds`` of poll jitter after a bar close."""
    cap = max(1.0, float(max_seconds))
    try:
        placeholders = ",".join("?" for _ in _BAR_ALIGNED_JOB_IDS)
        with get_db() as conn:
            row = conn.execute(
                f"SELECT MIN(next_run_at) AS soonest FROM scheduler_jobs "
                f"WHERE enabled = 1 AND running_since IS NULL AND next_run_at IS NOT NULL "
                f"AND id IN ({placeholders})",
                tuple(sorted(_BAR_ALIGNED_JOB_IDS)),
            ).fetchone()
        raw = row["soonest"] if row else None
        if not raw:
            return cap
        target = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        delta = (target - datetime.now(timezone.utc)).total_seconds()
        if delta <= 0:
            # Already due (e.g., skipped for backoff); avoid spinning in a tight loop.
            return cap
        return min(cap, max(1.0, delta + 0.1))
    except Exception:
        return cap


async def run_scheduler_loop(interval_seconds: int = 30):
    """Main scheduler loop — checks jobs every interval."""
    await asyncio.to_thread(init_runtime_db, worker=True)
    _log_resolved_config_snapshot()
    _verify_signal_execution_cadence()
    # App-open catch-up: collapse missed cycles into a single run. Forven
    # is a Tauri sidecar (no background daemon), so re-opening the app
    # after a long pause would otherwise queue dozens of catch-up runs.
    try:
        # API bootstrap can precede the runtime owner clearing inherited locks.
        # An unreadable timer on one of those rows must be repaired here too.
        _restore_missing_job_timers()
        catchup = apply_startup_catchup()
        if catchup.get("fast_forwarded"):
            log.info("Startup catch-up summary: %s", catchup)
    except Exception as exc:
        log.warning("Startup catch-up failed (continuing without): %s", exc)
    log.info("Scheduler started (interval: %ds)", interval_seconds)
    consecutive_errors = 0

    while True:
        try:
            # Watchdog-bounded: a wedged tick raises asyncio.TimeoutError (an
            # Exception subclass) which flows into the circuit-breaker handler
            # below, so the loop self-recovers instead of hanging forever.
            await asyncio.wait_for(tick(scanner_poll_seconds=interval_seconds), timeout=_SCHEDULER_TICK_WATCHDOG_SECONDS)
            consecutive_errors = 0
            _record_scheduler_tick_success()
        except Exception as e:
            consecutive_errors += 1
            _record_scheduler_tick_failure(e)
            if isinstance(e, asyncio.TimeoutError):
                log.error(
                    "Scheduler tick wedged (>%.0fs) (#%d) — aborted by watchdog",
                    _SCHEDULER_TICK_WATCHDOG_SECONDS, consecutive_errors,
                )
            else:
                log.error("Scheduler tick error (#%d): %s", consecutive_errors, e)

            if consecutive_errors >= _SCHEDULER_CIRCUIT_BREAKER_TERMINATE:
                from forven.config import is_beta_build

                beta = is_beta_build()
                log.critical(
                    "Scheduler circuit breaker: %d consecutive failures — %s",
                    consecutive_errors,
                    "recovering in-process (packaged build)" if beta else "requesting graceful shutdown",
                )
                try:
                    from forven.notifications import emit_notification
                    emit_notification(
                        "scheduler_circuit_breaker",
                        severity="critical",
                        source="scheduler",
                        title="CRITICAL: Scheduler circuit breaker tripped",
                        summary=(
                            f"{consecutive_errors} consecutive tick failures. Last error: {e}. "
                            + ("Recovering in-process (no external supervisor in packaged build)."
                               if beta else "Process will restart via watchdog.")
                        ),
                        channel_name="alerts",
                        dedupe_key="scheduler_circuit_breaker",
                    )
                except Exception as _notify_exc:
                    log.error("Failed to emit scheduler circuit breaker alert: %s", _notify_exc)

                if beta:
                    # Packaged Tauri build: there is NO external supervisor that
                    # would respawn the sidecar, and on Windows SIGTERM delivery is
                    # best-effort — self-terminating here would take the whole
                    # backend down until the user reopens the app (every scheduled
                    # job, the autonomous loop, paper scanning all stop). Instead
                    # self-heal IN-PROCESS: reinit the DB, reset the breaker, back
                    # off, and keep ticking. The 900s tick watchdog still bounds any
                    # single wedged tick, so this cannot hot-spin.
                    try:
                        await asyncio.to_thread(init_runtime_db)
                    except Exception as reinit_err:
                        log.error("DB reinit during circuit-breaker recovery failed: %s", reinit_err)
                        raise
                    consecutive_errors = 0
                    await asyncio.sleep(min(interval_seconds * 4, 120))
                    continue

                # Dev/launcher build: start_all.ps1 / watchdog.ps1 respawn the
                # process. Send SIGTERM to ourselves so uvicorn runs the FastAPI
                # lifespan shutdown (releasing locks, flushing WAL, closing DB)
                # before the process exits. Bare sys.exit(1) here would only kill
                # this task, leaving the rest of the process half-dead.
                import signal
                try:
                    signal.raise_signal(signal.SIGTERM)
                except (AttributeError, ValueError, OSError) as sig_exc:
                    # Windows pre-3.8 / oddball envs: fall back to hard exit.
                    log.warning("raise_signal(SIGTERM) failed (%s); falling back to sys.exit(1)", sig_exc)
                    import sys
                    sys.exit(1)
                # Stop iterating so we don't keep ticking after the request.
                return

            elif consecutive_errors >= _SCHEDULER_CIRCUIT_BREAKER_REINIT:
                log.error("Scheduler circuit breaker: %d failures — reinitializing DB", consecutive_errors)
                try:
                    await asyncio.to_thread(init_runtime_db)
                except Exception as reinit_err:
                    log.error("DB reinit failed: %s", reinit_err)
                    raise

            elif consecutive_errors >= _SCHEDULER_CIRCUIT_BREAKER_ALERT:
                log.error("Scheduler circuit breaker: %d consecutive failures — alerting", consecutive_errors)
                try:
                    from forven.notifications import emit_notification
                    emit_notification(
                        "scheduler_degraded",
                        severity="critical",
                        source="scheduler",
                        title="Scheduler degraded",
                        summary=f"{consecutive_errors} consecutive tick failures. Error: {e}",
                        channel_name="alerts",
                        dedupe_key="scheduler_degraded",
                    )
                except Exception as _notify_exc:
                    log.error("Failed to emit scheduler degraded alert: %s", _notify_exc)

        await asyncio.sleep(await asyncio.to_thread(_scheduler_sleep_seconds, float(interval_seconds)))


def _restore_missing_job_timers() -> None:
    """Repair unset or unreadable timers without claiming overdue jobs."""
    with get_db() as conn:
        rows = conn.execute(
            """SELECT id, schedule_type, schedule_expr, timezone, next_run_at FROM scheduler_jobs
               WHERE enabled=1 AND COALESCE(TRIM(running_since),'')=''"""
        ).fetchall()
        for row in rows:
            if _parse_job_next_run(dict(row)) is not None:
                continue
            try:
                due = _compute_next_run(
                    row["schedule_type"], row["schedule_expr"], row["timezone"] or "UTC", job_id=row["id"],
                )
            except (ValueError, KeyError, OverflowError, OSError) as exc:
                log.warning("Cannot restore scheduler timer for %s: %s", row["id"], exc)
                continue
            conn.execute(
                """UPDATE scheduler_jobs SET next_run_at=?
                   WHERE id=? AND enabled=1 AND COALESCE(TRIM(running_since),'')=''
                     AND next_run_at IS ? AND schedule_type=? AND schedule_expr=? AND timezone IS ?""",
                (due, row["id"], row["next_run_at"], row["schedule_type"], row["schedule_expr"], row["timezone"]),
            )


def seed_forven_jobs() -> None:
    """Install missing defaults without resetting existing schedules or worker claims."""
    init_runtime_db(worker=True)
    default_openai_model = get_default_model_for_provider("openai")
    tuning = _load_runtime_scheduler_tuning()
    auto_cadence = bool(tuning.get("throughput_auto_scheduler_control"))

    # (Daily Coding Cycle retired — its schedule is no longer computed/registered.)
    testing_schedule_expr = (
        _runtime_interval_expr(int(tuning["testing_interval_minutes"]))
        if auto_cadence
        else "3600000"
    )
    scanner_signal_schedule_expr = _runtime_interval_expr(int(tuning["scanner_signal_interval_minutes"]))
    scanner_execution_schedule_expr = _runtime_interval_expr(int(tuning["scanner_execution_interval_minutes"]))

    # 1. Strategy creation — the strategy-developer writes an idea and builds
    # strategies from it. The cadence follows the ideation throughput setting;
    # the daily budget and in-flight cap (research settings) bound the volume.
    _add_default_job(
        job_id="forven-strategy-creation",
        name="Strategy Creation",
        schedule_type="interval",
        schedule_expr=_runtime_interval_expr(int(tuning["ideation_interval_minutes"])),
        command="strategy-creation",
        timezone_str="UTC",
        payload={"kind": "strategy_creation"},
    )

    # 1.5. Daily Coding Cycle — RETIRED. The autonomous code-modification path
    # (an unsupervised agent patching the live trading codebase) is intentionally
    # not registered: a mature system fixes its own code through the normal
    # human / Claude-Code dev workflow (PRs + review + tests). Agents still
    # surface defects via request_fix -> the operator bug-triage queue.

    # 2. Testing & Validation Check — Every 1 hour (Simulation Agent)
    _add_default_job(
        job_id="forven-testing-cycle",
        name="Validation Cycle",
        schedule_type="interval",
        schedule_expr=testing_schedule_expr,
        command="testing-cycle",
        timezone_str="UTC",
        payload={
            "kind": "evolution_testing",
            "provider": "openai",
            "model": default_openai_model,
        },
    )

    # 3. Paper Graduation Eval — Hourly (Risk Manager)
    _add_default_job(
        job_id="forven-paper-graduation",
        name="Graduation Check",
        schedule_type="cron",
        schedule_expr="0 * * * *",
        command="paper-eval",
        timezone_str="UTC",
        payload={
            "kind": "evolution_graduation",
            "provider": "openai",
            "model": default_openai_model,
        },
    )

    # 3.2 Risk Audit — every 2 hours
    _add_default_job(
        job_id="forven-risk-audit",
        name="Risk Audit Cycle",
        schedule_type="interval",
        schedule_expr="7200000",
        command="risk-audit",
        timezone_str="UTC",
        payload={
            "kind": "risk_audit",
            "provider": "openai",
            "model": default_openai_model,
        },
    )

    # 3.5. Decay Tracker — Every 1 hour (auto-demotion for >30% Sharpe decay)
    _add_default_job(
        job_id="forven-decay-tracker",
        name="Strategy Decay Tracker",
        schedule_type="interval",
        schedule_expr="3600000",
        command="decay-tracker",
        timezone_str="UTC",
        payload={
            "kind": "decay_tracker",
            "window_hours": 72,
            "degradation_threshold": 0.30,
            "min_trades": 5,
        },
    )

    # 4. Weekly Post-Mortem & Pruning — Sunday at 6 PM
    _add_default_job(
        job_id="forven-weekly-review",
        name="Weekly Review & Pruning",
        schedule_type="cron",
        schedule_expr="0 18 * * 0",
        command="weekly-review",
        timezone_str="America/Halifax",
        payload={
            "kind": "evolution_review",
            "provider": "openai",
            "model": default_openai_model,
        },
    )

    # 4b. Quant Skills Consolidation — Sunday at 7 PM (after weekly review)
    _add_default_job(
        job_id="forven-quant-skills-consolidation",
        name="Quant Skills Consolidation",
        schedule_type="cron",
        schedule_expr="0 19 * * 0",
        command="quant-skills-consolidation",
        timezone_str="America/Halifax",
        payload={
            "kind": "quant_skills_consolidation",
        },
    )

    # 4b-2. Weekly Param Re-Optimization — Sunday 8 PM, after weekly review/consolidation.
    # Re-optimizes already-deployed strategies' parameters via optimize_all_deployed. The
    # dispatch handler (kind == "param_optimization") existed but was never seeded, so this
    # documented weekly autonomy never ran on its own.
    _add_default_job(
        job_id="forven-param-optimization",
        name="Weekly Param Re-Optimization",
        schedule_type="cron",
        schedule_expr="0 20 * * 0",
        command="param-optimization",
        timezone_str="America/Halifax",
        payload={
            "kind": "param_optimization",
        },
    )

    # 4c. Stale Quick-Screen Triage — Daily janitor
    _add_default_job(
        job_id="forven-stale-triage",
        name="Stale Quick-Screen Triage",
        schedule_type="interval",
        schedule_expr="86400000",  # 24h in ms
        command="stale-triage",
        timezone_str="UTC",
        payload={"kind": "stale_triage", "days": 7},
    )

    # 4c2. Auto-Intake — Periodic scan for newly dropped custom strategy files.
    # Runs every 5 minutes so new .py files in custom/ are picked up quickly.
    _add_default_job(
        job_id="forven-auto-intake",
        name="Auto Strategy Intake",
        schedule_type="interval",
        schedule_expr="300000",  # 5 min in ms
        command="auto-intake",
        timezone_str="UTC",
        payload={"kind": "auto_intake"},
    )

    # 4c3. WAL Checkpoint — every 30 min, keep the write-ahead log bounded.
    # checkpoint_wal previously had ZERO callers, so the WAL grew until lock
    # waits started dropping heartbeats. PASSIVE never blocks writers.
    _add_default_job(
        job_id="forven-wal-checkpoint",
        name="WAL Checkpoint",
        schedule_type="interval",
        schedule_expr="1800000",  # 30 min in ms
        command="wal-checkpoint",
        timezone_str="UTC",
        payload={"kind": "wal_checkpoint"},
    )

    # 4c4. DB Retention Maintenance — daily prune of aged backtest trash,
    # activity_log, scanner_signal_results, and gate_rejections (windows are
    # operator-tunable in Settings), then a WAL checkpoint. Bounded-batch deletes
    # keep the write lock short. Runs in the early-morning local maintenance window.
    _add_default_job(
        job_id="forven-db-maintenance",
        name="DB Retention Maintenance",
        schedule_type="cron",
        schedule_expr="0 5 * * *",  # daily 05:00
        command="db-maintenance",
        timezone_str="America/Halifax",
        payload={"kind": "db_maintenance"},
    )

    # 4c4b. Daily DB Backup — HARDEN-DATA-OPS: there was NO periodic snapshot of
    # the SQLite file holding every trade, position, verdict and equity record;
    # the only copies were ad-hoc ones taken by destructive operator scripts.
    # Runs 20 minutes before the retention prune so the day's snapshot predates
    # any deletion. Uses the online backup API (no exclusive lock).
    _add_default_job(
        job_id="forven-db-backup",
        name="Daily Database Backup",
        schedule_type="cron",
        schedule_expr="40 4 * * *",  # daily 04:40, ahead of db-maintenance at 05:00
        command="db-backup",
        timezone_str="America/Halifax",
        payload={"kind": "db_backup"},
    )

    # 4c6. Paper pool — hourly: retire clearly-losing/idle paper strategies and
    # admit waiting door-passers into free paper slots (forven.paper_pool).
    _add_default_job(
        job_id="forven-paper-pool-tick",
        name="Paper Pool: Retire and Admit",
        schedule_type="interval",
        schedule_expr="3600000",  # 1h in ms
        command="paper-pool-tick",
        timezone_str="UTC",
        payload={"kind": "paper_pool_tick"},
    )

    # 4d. Orphan Runtime-Type Scan — Daily detection of unregistered strategy types.
    # Reports (but does not auto-demote by default) strategies whose `type` is
    # neither a known param family nor a registered class. These are typically
    # LLM-fabricated type names that cannot be optimized or traded.
    _add_default_job(
        job_id="forven-orphan-type-scan",
        name="Orphan Runtime-Type Scan",
        schedule_type="interval",
        schedule_expr="86400000",  # 24h in ms
        command="orphan-type-scan",
        timezone_str="UTC",
        payload={"kind": "orphan_type_scan", "auto_demote": False},
    )

    # 4e. Testnet Execution Harness — daily end-to-end proof of the LIVE order
    # lifecycle against Hyperliquid testnet (open -> stop mirror -> trailing
    # tighten -> close -> no residuals, exchange truth asserted per leg).
    # Skips cleanly when the configured network is not testnet, sim is active,
    # or the kill switch is on. Report: kv forven:testnet_harness:last_run.
    _add_default_job(
        job_id="forven-testnet-harness",
        name="Testnet Execution Harness",
        schedule_type="cron",
        schedule_expr="30 5 * * *",  # daily 05:30, after DB maintenance
        command="testnet-harness",
        timezone_str="America/Halifax",
        payload={"kind": "testnet_execution_harness"},
    )

    # PROPR-1: the strategy-mirror observer exists only while the hidden Propr
    # flag is on. An enabled mirror still checks outstanding positions and
    # protective orders when the roster has been emptied.
    if _propr_on():
        _add_default_job(
            job_id="forven-propr-mirror",
            name="Propr Strategy Mirror",
            schedule_type="interval",
            schedule_expr="60000",  # 60s in ms
            command="propr-mirror",
            timezone_str="UTC",
            payload={"kind": "propr_mirror_tick"},
        )

    # 5. Regime + Market Pot refresh — every 4 hours
    _add_default_job(
        job_id="forven-regime-update",
        name="Regime Detection Update",
        schedule_type="interval",
        schedule_expr="14400000",
        command="sentiment-update",
        timezone_str="UTC",
        payload={
            "kind": "regime_update",
            "provider": "openai",
            "model": default_openai_model,
        },
    )

    # 5.1. Regime gate MTM follow-up — every 30 minutes. Stamps blocked (or
    # would-have-blocked) entries with the return they'd have made ~48h later,
    # so the Risk page's gate panel proves the gate with data, not faith.
    _add_default_job(
        job_id="forven-regime-gate-mtm",
        name="Regime Gate MTM Follow-Up",
        schedule_type="interval",
        schedule_expr="1800000",
        command="regime-gate-mtm",
        timezone_str="UTC",
        payload={"kind": "regime_gate_mtm"},
    )

    # 5.5. Execution Slippage Monitor — Every 30 minutes
    _add_default_job(
        job_id="forven-slippage-monitor",
        name="Execution Slippage Monitor",
        schedule_type="interval",
        schedule_expr="1800000",
        command="slippage-monitor",
        timezone_str="UTC",
        payload={
            "kind": "slippage_monitor",
            "lookback_hours": 168,
            "max_trades": 2000,
        },
    )

    # 5.5b. Execution-Quality Watchdog — nightly: flags strategies whose realized
    # expected-vs-actual fill skew exceeds their modeled cost budget
    _add_default_job(
        job_id="forven-exec-quality-watchdog",
        name="Execution Quality Watchdog",
        schedule_type="cron",
        schedule_expr="30 6 * * *",
        command="exec-quality-watchdog",
        timezone_str="UTC",
        payload={
            "kind": "exec_quality_watchdog",
            "lookback_days": 30,
            "min_trades": 5,
        },
    )

    # 5.5c. Live-Graduation Recommender — daily paper→live candidate scan.
    # Recommendation-only (operator approval + typed GO-LIVE arming stay in
    # charge); the job no-ops unless live_graduation_recommender_enabled is set.
    _add_default_job(
        job_id="forven-live-graduation-scan",
        name="Live Graduation Recommender",
        schedule_type="cron",
        schedule_expr="45 6 * * *",
        command="live-graduation-scan",
        timezone_str="UTC",
        payload={"kind": "live_graduation_scan"},
    )

    # 5.5d. Live probation watchdog — hourly.
    _add_probation_watchdog_job()

    # 5.5e. Read-only netted-cost verification for live probation trades — hourly.
    _add_probation_cost_verify_job()
    _ensure_live_attribution_job()
    _ensure_live_replay_job()

    # 5.6. Adaptive regime recalibration — Every 30 minutes
    _add_default_job(
        job_id="forven-recalibration",
        name="Adaptive Regime Recalibration",
        schedule_type="interval",
        schedule_expr="1800000",
        command="recalibrate",
        timezone_str="UTC",
        payload={"kind": "recalibrate"},
    )

    # 6. Live Scanner Signal Worker (signal-only)
    _add_default_job(
        job_id="forven-scanner-signal",
        name="Live Scanner Signal Worker",
        schedule_type="interval",
        schedule_expr=scanner_signal_schedule_expr,
        command="scanner-signal",
        timezone_str="UTC",
        payload={"kind": "scanner_signal_run"},
    )

    # 6.5 Live Scanner Execution Worker (positions/actions)
    _add_default_job(
        job_id="forven-scanner-hourly",
        name="Live Scanner Execution Worker",
        schedule_type="interval",
        schedule_expr=scanner_execution_schedule_expr,
        command="scanner",
        timezone_str="UTC",
        payload={"kind": "scanner_run", "execute_positions": True},
    )

    # 8. Daily Learning & Post-Mortem — 8 AM
    _add_default_job(
        job_id="forven-daily-learning",
        name="Daily Learning & Post-Mortem",
        schedule_type="cron",
        schedule_expr="0 8 * * *",
        command="daily-learning",
        timezone_str="America/Halifax",
        payload={
            "kind": "daily_learning",
            "provider": "openai",
            "model": default_openai_model,
        },
    )

    # 9. Decay kill-switch — Hourly, runs alongside decay tracker
    _add_default_job(
        job_id="forven-decay-kill-switch",
        name="Decay Kill-Switch",
        schedule_type="interval",
        schedule_expr="3600000",
        command="decay-kill-switch",
        timezone_str="UTC",
        payload={"kind": "decay_kill_switch"},
    )

    # 10. Pending close reconciliation sweep — Every 15 minutes
    _add_default_job(
        job_id="forven-reconcile-sweep",
        name="Pending Close Reconcile Sweep",
        schedule_type="interval",
        schedule_expr="900000",
        command="reconcile-sweep",
        timezone_str="UTC",
        payload={"kind": "reconcile_sweep"},
    )

    # 10b. Source reconciliation — cross-venue price-divergence precompute (every 4h).
    # Feeds the cache-only divergence promotion gate; the gate stays fail-open when
    # this has not yet run, so the cadence is non-critical.
    _add_default_job(
        job_id="forven-source-reconciliation",
        name="Source Reconciliation Sweep",
        schedule_type="interval",
        schedule_expr="14400000",
        command="source-reconcile",
        timezone_str="UTC",
        payload={"kind": "source_reconciliation", "live_venue": "hyperliquid", "lookback_bars": 500},
    )

    # 11. Market data collector — Every 15 minutes (funding rates, OI, mark price)
    _add_default_job(
        job_id="forven-market-data-collect",
        name="Market Data Collector",
        schedule_type="interval",
        schedule_expr="900000",
        command="market-data-collect",
        timezone_str="UTC",
        payload={"kind": "market_data_collect"},
    )

    # 11b. Funding history reconciliation — Every 6 hours. Self-heals historical
    # funding coverage for all scanned assets (2y target), so a fresh install or
    # factory reset converges to full coverage without any operator action.
    _add_default_job(
        job_id="forven-funding-history-reconcile",
        name="Funding History Reconciliation",
        schedule_type="interval",
        schedule_expr="21600000",
        command="funding-history-reconcile",
        timezone_str="UTC",
        payload={"kind": "funding_history_reconcile"},
    )

    # 12. SLA collector — every collector.tick_seconds (Settings -> Data; 2 min
    # by default). One freshness queue replaces the OHLCV keep-alive and the
    # Data Engine catch-up: it refreshes the most overdue series first (lag vs
    # the consumer tier's allowance), within a per-venue request budget, and
    # keeps the funding/OI/basis/long-short/taker files current (the stream
    # jobs below only discover newly active symbols).
    _add_sla_collector_job()

    # 13. DataManager OI collection — Every 1 hour
    _add_default_job(
        job_id="forven-data-oi-collect",
        name="DataManager OI Collect",
        schedule_type="interval",
        schedule_expr="3600000",
        command="data-oi-collect",
        timezone_str="UTC",
        payload={"kind": "data_manager_collect_oi", "timeout_seconds": 180},
    )

    # 14. DataManager Funding rate collection — Every 8 hours
    _add_default_job(
        job_id="forven-data-funding-collect",
        name="DataManager Funding Collect",
        schedule_type="interval",
        schedule_expr="28800000",
        command="data-funding-collect",
        timezone_str="UTC",
        payload={"kind": "data_manager_collect_funding", "timeout_seconds": 180},
    )

    # 14c. Phantom recovery sweep — every 10 minutes. Headless counterpart to the
    # read-triggered inline recovery: finds strategies stuck in gauntlet/backtesting
    # with no canonical backtest result and schedules recovery so an autonomous
    # (no-UI) deployment doesn't strand phantoms forever. Bounded + idempotent.
    _add_default_job(
        job_id="forven-phantom-sweep",
        name="Phantom Recovery Sweep",
        schedule_type="interval",
        schedule_expr="600000",
        command="phantom-sweep",
        timezone_str="UTC",
        payload={"kind": "phantom_sweep", "limit": 5},
    )

    # 15. DataManager Binance Vision backfill — deep history, resumable hourly runs
    _add_default_job(
        job_id="forven-data-bv-backfill",
        name="Binance Vision Bulk Backfill",
        schedule_type="interval",
        # Hourly: each run downloads for a time budget and the next resumes;
        # once every symbol is done the job rests for BV_BACKFILL_REST_DAYS.
        schedule_expr=BV_BACKFILL_INTERVAL_MS,
        command="data-bv-backfill",
        timezone_str="UTC",
        payload={"kind": "data_manager_backfill"},
    )

    # 16. Overnight Pipeline Summary — 7 AM daily
    _add_default_job(
        job_id="forven-overnight-summary",
        name="Overnight Pipeline Summary",
        schedule_type="cron",
        schedule_expr="0 7 * * *",
        command="overnight-summary",
        timezone_str="America/Halifax",
        payload={"kind": "overnight_summary", "lookback_hours": 12},
    )

    # 16b. Weekly funnel report — Monday 8 AM: registered, archived untestable,
    # reached gauntlet/paper/live, paper pool, forward trades, live-ready.
    _add_default_job(
        job_id="forven-weekly-funnel-report",
        name="Weekly Funnel Report",
        schedule_type="cron",
        schedule_expr="0 8 * * 1",
        command="weekly-funnel-report",
        timezone_str="America/Halifax",
        payload={"kind": "weekly_funnel_report", "days": 7},
    )

    # 16c. Paper-only Cross-Sectional Momentum book — daily at 00:05 UTC.
    _add_default_job(
        job_id="forven-xs-momentum-paper",
        name="XS-VolMom Paper Rebalance",
        schedule_type="cron",
        schedule_expr="5 0 * * *",
        command="xs-momentum-paper-rebalance",
        timezone_str="UTC",
        payload={"kind": "xs_momentum_paper_rebalance"},
    )

    # 17. Derivatives: Long/Short Ratio — every 1 hour
    _add_default_job(
        job_id="forven-data-lsr-collect",
        name="DataManager Long/Short Ratio Collect",
        schedule_type="interval",
        schedule_expr="3600000",
        command="data-lsr-collect",
        timezone_str="UTC",
        payload={"kind": "data_manager_collect_lsr", "timeout_seconds": 120},
    )

    # 18. Derivatives: Taker Buy/Sell Volume — every 1 hour
    _add_default_job(
        job_id="forven-data-taker-collect",
        name="DataManager Taker Volume Collect",
        schedule_type="interval",
        schedule_expr="3600000",
        command="data-taker-collect",
        timezone_str="UTC",
        payload={"kind": "data_manager_collect_taker", "timeout_seconds": 120},
    )

    # 19. Derivatives: Liquidation Data — every 1 hour
    _add_default_job(
        job_id="forven-data-liquidation-collect",
        name="DataManager Liquidation Collect",
        schedule_type="interval",
        schedule_expr="3600000",
        command="data-liquidation-collect",
        timezone_str="UTC",
        payload={"kind": "data_manager_collect_liquidation", "timeout_seconds": 120},
    )

    # 20. Sentiment: Fear & Greed Index — every 24 hours
    _add_default_job(
        job_id="forven-data-fng-collect",
        name="DataManager Fear & Greed Collect",
        schedule_type="interval",
        schedule_expr="86400000",
        command="data-fng-collect",
        timezone_str="UTC",
        payload={"kind": "data_manager_collect_fng", "timeout_seconds": 120},
    )

    # 21. Macro: VIX, DXY, Treasury, SPY, sector ETFs — every 24 hours
    _add_default_job(
        job_id="forven-data-macro-collect",
        name="DataManager Macro Collect",
        schedule_type="interval",
        schedule_expr="86400000",
        command="data-macro-collect",
        timezone_str="UTC",
        payload={"kind": "data_manager_collect_macro", "timeout_seconds": 180},
    )

    # 22. Macro: BTC Dominance — every 4 hours
    _add_default_job(
        job_id="forven-data-btcdom-collect",
        name="DataManager BTC Dominance Collect",
        schedule_type="interval",
        schedule_expr="14400000",
        command="data-btcdom-collect",
        timezone_str="UTC",
        payload={"kind": "data_manager_collect_btcdom", "timeout_seconds": 120},
    )

    # 22b. Perp basis (premium index) — hourly, crypto-native strategy stream
    _add_default_job(
        job_id="forven-data-basis-collect",
        name="DataManager Basis Collect",
        schedule_type="interval",
        schedule_expr="3600000",
        command="data-basis-collect",
        timezone_str="UTC",
        payload={"kind": "data_manager_collect_basis", "timeout_seconds": 120},
    )

    # 22d. Hyperliquid funding snapshot — hourly (a missed hour can never be
    # fetched later). The Hyperliquid venue candles of the traded set are kept
    # current by the SLA collector; the job id is kept for existing installs.
    _add_default_job(
        job_id="forven-data-hl-venue-collect",
        name=_HL_FUNDING_JOB_NAME,
        schedule_type="interval",
        schedule_expr="3600000",
        command="data-hl-venue-collect",
        timezone_str="UTC",
        payload={"kind": "hl_venue_collect", "timeout_seconds": 180},
    )

    # 26. Gauntlet workflow advancer — every 2 min. Without this, gauntlet
    # workflows created at quick_screen promotion sit `pending` forever:
    # the only other caller of resume_workflow is the manual HTTP router.
    # This was the primary silent killer behind "system seems to be hanging
    # and not doing continuous work" surfaced in the 2026-04-25 audit.
    _add_default_job(
        job_id="forven-gauntlet-step-loop",
        name="Gauntlet Workflow Advancer",
        schedule_type="interval",
        schedule_expr=_runtime_interval_expr(
            int(tuning["gauntlet_step_loop_interval_minutes"])
        ),
        command="gauntlet-step-loop",
        timezone_str="UTC",
        payload={
            "kind": "gauntlet_step_loop",
            "max_workflows": int(tuning["gauntlet_step_loop_max_workflows"]),
        },
    )
    # A scheduler-state reset clears timers but retains job definitions.
    _restore_missing_job_timers()
    log.info("Seeded Forven Continuous Learning jobs")


def reconcile_forven_jobs() -> dict[str, int]:
    """Remove known retired built-ins and restore missing defaults.

    Legacy Juddex-prefixed scheduler rows were created by older builds before
    the Forven rename. Leaving them enabled makes the same workflow run twice.

    Returns:
        {"removed": <count>, "added": <count>}
    """
    removed = 0
    # Apply targeted migrations before checking for any missing defaults.
    migrate_data_sla_collector()
    migrate_probation_watchdog()
    migrate_probation_cost_verify()
    _ensure_live_attribution_job()
    _ensure_live_replay_job()
    # Expected ids are dynamic — the Propr mirror job counts as a default only
    # while its flag is on, so disabling it reaps the job here and re-enabling
    # restores it via the reseed below. Retired jobs (portfolio allocator,
    # funding-carry basket, universe books) are reaped the same way.
    expected_ids = _default_job_ids()
    retired_ids = _RETIRED_DEFAULT_JOB_IDS | (_PROPR_JOB_IDS - expected_ids)
    known_ids = _DEFAULT_JOB_IDS | _PROPR_JOB_IDS | _RETIRED_DEFAULT_JOB_IDS
    legacy_ids = {"juddex-" + job_id.removeprefix("forven-") for job_id in known_ids}
    with get_db() as conn:
        existing = {row["id"] for row in conn.execute("SELECT id FROM scheduler_jobs")}
        stale_jobs = sorted(existing & (retired_ids | legacy_ids))
        if stale_jobs:
            conn.execute(
                f"DELETE FROM scheduler_jobs WHERE id IN ({','.join('?' for _ in stale_jobs)})",
                stale_jobs,
            )
            removed = len(stale_jobs)

    with get_db() as conn:
        current_ids = {row["id"] for row in conn.execute("SELECT id FROM scheduler_jobs")}
    missing = expected_ids.difference(current_ids)

    if missing:
        seed_forven_jobs()
        added = len(missing)
    else:
        _restore_missing_job_timers()
        added = 0

    # Bring forward the first Binance Vision backfill on installs where it
    # was scheduled a month out and never ran.
    migrate_bv_backfill_cadence()
    migrate_first_run_soon_jobs()

    return {"removed": removed, "added": added}


def ensure_monitoring_jobs() -> int:
    """Ensure critical monitoring jobs exist on older installs."""
    init_runtime_db(worker=True)
    existing_ids = {j["id"] for j in get_jobs()}
    added = 0

    if "forven-decay-tracker" not in existing_ids:
        _add_default_job(
            job_id="forven-decay-tracker",
            name="Strategy Decay Tracker",
            schedule_type="interval",
            schedule_expr="3600000",
            command="decay-tracker",
            timezone_str="UTC",
            payload={
                "kind": "decay_tracker",
                "window_hours": 72,
                "degradation_threshold": 0.30,
                "min_trades": 5,
            },
        )
        added += 1

    if "forven-slippage-monitor" not in existing_ids:
        _add_default_job(
            job_id="forven-slippage-monitor",
            name="Execution Slippage Monitor",
            schedule_type="interval",
            schedule_expr="1800000",
            command="slippage-monitor",
            timezone_str="UTC",
            payload={
                "kind": "slippage_monitor",
                "lookback_hours": 168,
                "max_trades": 2000,
            },
        )
        added += 1
    if "forven-exec-quality-watchdog" not in existing_ids:
        _add_default_job(
            job_id="forven-exec-quality-watchdog",
            name="Execution Quality Watchdog",
            schedule_type="cron",
            schedule_expr="30 6 * * *",
            command="exec-quality-watchdog",
            timezone_str="UTC",
            payload={
                "kind": "exec_quality_watchdog",
                "lookback_days": 30,
                "min_trades": 5,
            },
        )
        added += 1
    if "forven-recalibration" not in existing_ids:
        _add_default_job(
            job_id="forven-recalibration",
            name="Adaptive Regime Recalibration",
            schedule_type="interval",
            schedule_expr="1800000",
            command="recalibrate",
            timezone_str="UTC",
            payload={"kind": "recalibrate"},
        )
        added += 1
    if "forven-scanner-signal" not in existing_ids:
        tuning = _load_runtime_scheduler_tuning()
        _add_default_job(
            job_id="forven-scanner-signal",
            name="Live Scanner Signal Worker",
            schedule_type="interval",
            schedule_expr=_runtime_interval_expr(int(tuning["scanner_signal_interval_minutes"])),
            command="scanner-signal",
            timezone_str="UTC",
            payload={"kind": "scanner_signal_run"},
        )
        added += 1

    if added:
        log.info("Ensured monitoring jobs: +%d", added)
    return added


def migrate_data_manager_jobs() -> int:
    """Update legacy DataManager job payloads/timeouts in-place.

    Older installs seeded these jobs before native scheduler handlers existed,
    so their last_error fields may still reflect the obsolete shell-command path.
    """
    updated = 0
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, payload, last_status, last_error FROM scheduler_jobs WHERE id IN (%s)"
            % ",".join("?" for _ in _DATA_MANAGER_JOB_PAYLOAD_DEFAULTS),
            tuple(_DATA_MANAGER_JOB_PAYLOAD_DEFAULTS.keys()),
        ).fetchall()
        for row in rows:
            job_id = str(row["id"])
            desired = dict(_DATA_MANAGER_JOB_PAYLOAD_DEFAULTS[job_id])
            raw_payload = row["payload"]
            try:
                current_payload = json.loads(raw_payload) if isinstance(raw_payload, str) and raw_payload else {}
            except Exception:
                current_payload = {}
            if not isinstance(current_payload, dict):
                current_payload = {}

            merged_payload = {**desired, **current_payload}
            # Enforce the current runtime defaults on known hardening keys.
            for key, value in desired.items():
                merged_payload[key] = value

            stale_shell_error = "is not recognized as an internal or external command" in str(row["last_error"] or "")
            next_status = None if stale_shell_error else row["last_status"]
            next_error = None if stale_shell_error else row["last_error"]

            if merged_payload != current_payload or stale_shell_error:
                conn.execute(
                    "UPDATE scheduler_jobs SET payload = ?, last_status = ?, last_error = ? WHERE id = ?",
                    (json.dumps(merged_payload), next_status, next_error, job_id),
                )
                updated += 1
    if updated:
        log.info("Migrated %d DataManager scheduler job payload(s)", updated)
    return updated


def migrate_from_openclaw():
    """Import scheduler jobs from OpenClaw — but replace with Forven equivalents."""
    from rich.console import Console
    console = Console()

    init_runtime_db()

    # Delete any old OpenClaw jobs
    with get_db() as conn:
        conn.execute("DELETE FROM scheduler_jobs")

    # Seed proper Forven jobs
    seed_forven_jobs()

    jobs = get_jobs()
    for j in jobs:
        console.print(f"  [green]{j['name']}[/green] ({j['schedule_type']}: {j['schedule_expr']})")

    console.print(f"\n[bold green]Created {len(jobs)} Forven scheduler jobs[/bold green]")
