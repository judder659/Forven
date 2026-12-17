"""Database maintenance: retention pruning + WAL checkpoint + VACUUM.

The forven DB grows unbounded — backtest_results (~133K rows / ~940MB),
activity_log (~555K rows), scanner_signal_results and gate_rejections all
accumulate forever. A large single-writer WAL DB amplifies lock contention,
which silently drops the best-effort heartbeats/state writes and makes the
autonomous loop *look* dead. These helpers prune aged rows in bounded batches
(each its own short write txn so they never hold the write lock long), then
checkpoint the WAL. Retention windows are operator-configurable via the
pipeline settings (see ``RETENTION_SETTING_KEYS``) so nothing is hardcoded.

VACUUM (which rewrites the whole file and takes an exclusive lock) is opt-in
and not run on the routine schedule, since locking a multi-GB DB while the app
is live would stall it. Pruning alone frees pages for reuse and bounds growth;
run :func:`vacuum_db` manually to reclaim file size after a large prune.
"""
from __future__ import annotations

import json
import logging
import math
import shutil
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from forven.db import (
    _is_likely_rate_limit_error,
    _is_likely_transient_provider_error,
    checkpoint_wal,
    get_db,
    get_db_best_effort,
    kv_get,
)
from forven.result_artifacts import (
    GIB,
    MAX_MOVES,
    RETENTION_ENABLED,
    RETENTION_MARKER,
    STORAGE_DEFAULTS,
    archived_result,
    compress_recovered,
    existing_artifact_keys,
    pending_references,
    quarantine_expired,
    removed_result_key,
    result_artifact_candidate_ids,
    storage_settings,
)

log = logging.getLogger("forven.maintenance")

DEFAULT_RETENTION_ARCHIVED_RESULT_ARTIFACTS_DAYS = STORAGE_DEFAULTS["retention_archived_result_artifacts_days"]
DEFAULT_RESULTS_ARTIFACTS_MAX_GB = STORAGE_DEFAULTS["results_artifacts_max_gb"]
DEFAULT_RESULTS_MIN_FREE_DISK_GB = STORAGE_DEFAULTS["results_min_free_disk_gb"]
DEFAULT_RESULT_ARTIFACT_MIN_AGE_SECONDS = 3600

# Operator-configurable retention windows (days). Keys live in the pipeline
# settings payload so they surface in Settings. 0 disables pruning for that table.
DEFAULT_RETENTION_DAYS: dict[str, int] = {
    "retention_backtest_trash_days": 14,
    "retention_activity_log_days": 90,
    "retention_scanner_results_days": 30,
    "retention_gate_rejections_days": 30,
    # Agent heartbeats are ~half of all activity_log writes (~23k rows/day) and
    # have no audit value beyond liveness debugging — prune them aggressively so
    # the log table doesn't regrow the multi-GB bloat the 2026-06 reset cleared.
    "retention_heartbeat_days": 2,
    # SOAK-2: the notifications table grows every alert/entry/exit and was the one
    # growth table not covered by the age prune — bound it so a week-long soak
    # can't bloat it unbounded. 60d keeps plenty of operator history.
    "retention_notifications_days": 60,
    # Backstop window for agent-run children (transcripts, tool-call audit
    # rows, truncation blobs). Parent-linked rows are cascade-deleted with
    # their run; this age prune catches chat (CHAT:)/deepdive (DD:) keys that
    # have no queue-row parent, plus any legacy orphans.
    "retention_agent_transcript_days": 45,
    # HARDEN-DATA-OPS (unbounded-growth-tables-no-retention): the last two
    # append-only tables with no age prune at all.
    #
    # market_data_history (~486k rows, ~1.1k/day) is the funding/OI series the
    # enrichment reads. 900d, NOT something tighter: ensure_funding_history
    # backfills to DEFAULT_FUNDING_TARGET_DAYS (730), so any window at or below
    # that turns the prune into a treadmill — the reconcile job re-downloads
    # exactly what maintenance deleted, every single day. _RETENTION_FLOOR_DAYS
    # enforces the margin even if an operator dials this down in Settings.
    "retention_market_data_history_days": 900,
    # strategy_events (~24k rows) is the stage/ownership audit trail (it is what
    # the out-of-band-stage-write tripwire writes into). Small and genuinely
    # useful, so it gets a long window rather than an aggressive one — this is
    # a growth bound, not a cleanup.
    "retention_strategy_events_days": 365,
}
RETENTION_SETTING_KEYS = tuple(DEFAULT_RETENTION_DAYS.keys())

# Hard floors (days) applied AFTER the operator's setting is read. A window
# shorter than the history the pipeline rebuilds from does not save space — it
# just makes the collector re-download the same rows forever. 0 (disabled) is
# still honoured; the floor only clamps a nonzero-but-too-short window.
_RETENTION_FLOOR_DAYS: dict[str, int] = {
    "retention_market_data_history_days": 760,  # > DEFAULT_FUNDING_TARGET_DAYS (730)
}

# Queue-row (agent_tasks/tasks) terminal-row retention, in HOURS. This is a
# separate, generous knob from the day-based table windows above because the
# task queues recycle quickly and the recovery loop in
# ``db.recover_stale_running_tasks`` re-pends *aged* ``failed`` rows that carry a
# transient/rate-limit error (no upper time bound). To never race that loop:
#   * definitively-terminal rows (done/completed/cancelled) prune at this window,
#   * ``failed`` rows prune at a strictly LONGER window AND only when their error
#     is NOT one recovery would re-queue,
#   * ``interrupted`` (re-pended on app restart) rows are NEVER pruned.
# Set to 0 to disable terminal queue-row pruning entirely.
#
# 720h (30 days): agent-task rows now anchor the per-round run transcripts
# (agent_task_messages) — they ARE the operator's run history, and 72h made
# "what did the agents do last week" unanswerable. Override with the
# ``failed_retention_hours`` pipeline setting.
DEFAULT_FAILED_RETENTION_HOURS = 720
# ``failed`` rows get a window this many times the terminal window so we stay well
# clear of the recovery loop's staleness threshold (caps at 240 min / 4h).
_FAILED_WINDOW_MULTIPLIER = 4

# Whitelisted (table, timestamp_column) pairs for the generic age-based prune.
# Table/column names cannot be SQL-parameterized, so the whitelist prevents any
# injection and documents exactly what the maintenance job is allowed to touch.
# Each settings key maps to one or more (table, ts_column) pairs.
_AGE_PRUNE_TABLES: dict[str, tuple[tuple[str, str], ...]] = {
    "retention_activity_log_days": (("activity_log", "created_at"),),
    "retention_scanner_results_days": (("scanner_signal_results", "ts"),),
    "retention_gate_rejections_days": (("gate_rejections", "created_at"),),
    "retention_notifications_days": (("notifications", "created_at"),),
    "retention_agent_transcript_days": (
        ("agent_task_messages", "created_at"),
        ("task_audit_log", "created_at"),
        ("tool_truncations", "created_at"),
    ),
    # market_data_history stores an ISO-8601 `timestamp` alongside the
    # `timestamp_ms` uniqueness key; the ISO column is what datetime() can compare.
    "retention_market_data_history_days": (("market_data_history", "timestamp"),),
    "retention_strategy_events_days": (("strategy_events", "created_at"),),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _resolve_retention(settings: dict | None = None) -> dict[str, int]:
    """Resolve retention windows from pipeline settings, falling back to defaults."""
    if settings is None:
        raw = kv_get("forven:pipeline:settings", {}) or {}
        settings = raw if isinstance(raw, dict) else {}
    resolved: dict[str, int] = {}
    for key, default in DEFAULT_RETENTION_DAYS.items():
        try:
            value = int(settings.get(key, default))
        except (TypeError, ValueError, OverflowError):
            value = default
        value = max(0, value)
        floor = _RETENTION_FLOOR_DAYS.get(key)
        if floor and value:  # 0 stays 0 — that means "pruning disabled"
            value = max(value, floor)
        resolved[key] = value
    return resolved


def _result_storage_settings(settings: dict | None = None) -> dict[str, int | bool]:
    if settings is None:
        try:
            settings = kv_get("forven:pipeline:settings", {})
        except Exception:
            # Optional chart caches must not cause a genuine backtest to fail.
            settings = {}
    return storage_settings(settings)


def has_disk_headroom_for_chart_artifacts(
    target_dir: str | Path, settings: dict | None = None, *, required_bytes: int = 0,
) -> bool:
    """Skip an optional chart if writing it would cross the free-space floor."""
    floor = _result_storage_settings(settings)["results_min_free_disk_gb"]
    if floor == 0:
        return True
    try:
        return shutil.disk_usage(target_dir).free >= floor * GIB + max(0, required_bytes)
    except OSError:
        # Availability is unknown. The chart can be reconstructed on request.
        return False


def _resolve_results_dir(results_dir: Path | None = None) -> Path:
    if results_dir is not None:
        return Path(results_dir)
    from forven.config import FORVEN_HOME, repo_results_dir

    # Match the writer: a packaged install may only have a profile directory.
    target = repo_results_dir()
    profile = FORVEN_HOME / "data" / "results"
    if not target.exists() and not target.is_symlink() and profile.is_dir():
        return profile
    return target


def _resolve_result_storage_settings(settings: dict | None = None) -> tuple[int, int]:
    values = _result_storage_settings(settings)
    return values["results_artifacts_max_gb"], values["retention_archived_result_artifacts_days"]


def prune_result_artifacts(
    max_total_gb: float = DEFAULT_RESULTS_ARTIFACTS_MAX_GB,
    archived_chart_days: int = DEFAULT_RETENTION_ARCHIVED_RESULT_ARTIFACTS_DAYS,
    *,
    results_dir: Path | None = None,
    min_age_seconds: int = DEFAULT_RESULT_ARTIFACT_MIN_AGE_SECONDS,
    max_files: int = MAX_MOVES,
    _only_expired: bool = False,
    _scheduled: bool = False,
) -> int:
    """Move eligible result caches to private recovery storage, never erase them.

    An isolated stale backtest chart, an expired trash entry or a chart for an
    archived/rejected strategy can age out. A separate soft size target retires
    trash before archived charts and other archived data. Zero disables the
    corresponding limit. Protected evidence can keep the folder above target.
    """
    try:
        if isinstance(max_total_gb, bool) or not math.isfinite(max_total_gb) or max_total_gb < 0:
            return 0
        if any(type(value) is not int or value < 0 for value in (archived_chart_days, min_age_seconds, max_files)):
            return 0
        with get_db_best_effort() as conn:
            moved = quarantine_expired(
                conn, _resolve_results_dir(results_dir), budget=int(max_total_gb * GIB),
                archived_days=archived_chart_days, minimum_age=min_age_seconds,
                only_expired=_only_expired, limit=max_files, scheduled=_scheduled,
            )
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError) as exc:
        # A missing table, unreadable directory or concurrent writer is not
        # evidence that the files are unreferenced. Retry on a future pass.
        log.warning("Result storage maintenance deferred: %s", exc)
        return 0
    if moved:
        compress_recovered(moved)
        log.info("Moved %d result files to private recovery storage", len(moved))
    return len(moved)


def prune_trashed_backtest_results(
    retention_days: int, *, batch: int = 500, max_batches: int = 400, _defer_files: bool = False,
) -> int:
    """Hard-delete trashed backtest_results older than ``retention_days``.

    A result is "trashed" when it is tombstoned in backtest_result_trash or has
    its own ``deleted_at`` set. Pinned results (referenced by
    ``strategies.pinned_backtest_id``) and one-shot held-back test records are
    preserved. Removing a held-back record would grant a second draw from
    the same period and reset the family's usage. Deletes in bounded
    batches, each its own short transaction, so the write lock is never held
    long enough to starve the daemon/scheduler. Returns rows deleted.
    """
    if retention_days <= 0 or batch <= 0:
        return 0
    cutoff = (_now() - timedelta(days=retention_days)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    # Normal ticks usually have no expired trash. Avoid inventorying a large
    # result directory or reserving the writer when there is no work to do.
    with get_db() as conn:
        due = conn.execute(
            """SELECT EXISTS(SELECT 1 FROM backtest_results
                             WHERE deleted_at IS NOT NULL AND datetime(deleted_at) < datetime(?))
                      OR EXISTS(SELECT 1 FROM backtest_result_trash WHERE datetime(deleted_at) < datetime(?))""",
            (cutoff, cutoff),
        ).fetchone()[0]
    if not due:
        return 0
    known_files = existing_artifact_keys(_resolve_results_dir())
    deleted_total = 0
    after = 0
    eligible = """
        SELECT br.rowid, br.result_id, br.result_type, br.strategy_id,
               json_extract(br.config_json,'$.job_id'), s.status, s.stage
        FROM backtest_results br
        JOIN strategies s ON s.id = br.strategy_id
        LEFT JOIN backtest_result_trash t ON t.result_id = br.result_id
        WHERE {selection} AND (t.result_id IS NOT NULL OR br.deleted_at IS NOT NULL)
          AND LOWER(TRIM(br.result_type)) <> 'holdout'
          AND datetime(COALESCE(t.deleted_at, br.deleted_at, br.created_at)) < datetime(?)
          AND br.result_id NOT IN (
              SELECT pinned_backtest_id FROM strategies
              WHERE pinned_backtest_id IS NOT NULL
          )
          AND CASE WHEN json_valid(br.config_json) THEN
              json_type(br.config_json)='object'
              AND lower(trim(coalesce(json_extract(br.config_json,'$.status'),'')))
              IN ('','success','succeeded','completed','done','error','failed','canceled','cancelled') END
          AND CASE WHEN json_valid(br.metrics_json) THEN
              json_type(br.metrics_json)='object'
              AND lower(trim(coalesce(json_extract(br.metrics_json,'$.status'),'')))
              IN ('','success','succeeded','completed','done','error','failed','canceled','cancelled') END
        ORDER BY br.rowid LIMIT ?
        """
    for _ in range(max_batches):
        with get_db() as conn:
            candidates = conn.execute(
                eligible.format(selection="br.rowid > ?"), (after, cutoff, int(batch)),
            ).fetchall()
            if not candidates:
                break
            after = candidates[-1][0]
            # Admission, pins and pending references can change while scanning.
            # Revalidate only the selected rowids inside the writer transaction.
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                eligible.format(selection="br.rowid IN (SELECT value FROM json_each(?))"),
                (json.dumps([row[0] for row in candidates]), cutoff, int(batch)),
            ).fetchall()
            pending, busy = pending_references(conn)
            expired = []
            markers = []
            for _, rid, kind, strategy, job, status, stage in rows:
                aliases = result_artifact_candidate_ids(rid, {"job_id": job}, kind)
                if strategy in busy or any(key.casefold() in pending for key in aliases):
                    continue
                expired.append((rid,))
                can_move = archived_result(kind, status, stage)
                for key in aliases:
                    if key in known_files:
                        markers.append((removed_result_key(key), RETENTION_MARKER if can_move else "true"))
            # A missing local row can also mean an external result. Never
            # resurrect a peer's trashed run during unrelated local maintenance.
            conn.executemany(
                """INSERT INTO kv (key,value) VALUES (?,?)
                   ON CONFLICT(key) DO UPDATE SET value='true' WHERE excluded.value='true'""",
                markers,
            )
            conn.executemany("DELETE FROM backtest_results WHERE result_id=?", expired)
            conn.executemany("DELETE FROM backtest_result_trash WHERE result_id=?", expired)
        deleted_total += len(expired)
        if len(candidates) < batch:
            break
        time.sleep(0.025)
    if deleted_total:
        log.info("Pruned %d trashed backtest_results (retention=%dd)", deleted_total, retention_days)
        if known_files and not _defer_files:
            prune_result_artifacts(_only_expired=True)
    return deleted_total


def prune_table_by_age(
    table: str, ts_column: str, retention_days: int, *, batch: int = 1000, max_batches: int = 1000
) -> int:
    """Generic bounded-batch age prune for an append-only log table.

    ``table``/``ts_column`` MUST come from the :data:`_AGE_PRUNE_TABLES`
    whitelist (enforced by the caller) since they are interpolated into SQL.
    """
    if (table, ts_column) not in {pair for tables in _AGE_PRUNE_TABLES.values() for pair in tables}:
        raise ValueError("Unknown retention table or timestamp")
    return _prune_expired(table, ts_column, retention_days, batch, max_batches)


def _prune_expired(
    table: str, column: str, days: int, batch: int, max_batches: int, *, heartbeat: bool = False,
) -> int:
    """Walk rowids once, without reserving SQLite's writer for the age scan."""
    if days <= 0 or batch <= 0:
        return 0
    cutoff = (_now() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    predicate = f"datetime({column}) < datetime(?)"
    if heartbeat:
        predicate += " AND level = 'heartbeat'"
    deleted = 0
    after = None
    for _ in range(max_batches):
        with get_db() as conn:
            # A timestamp can use Z, a numeric offset or a space separator.
            # Keep datetime() semantics but seek past all previously examined rows.
            lower = "" if after is None else "rowid > ? AND "
            args = () if after is None else (after,)
            ids = [row[0] for row in conn.execute(
                f"SELECT rowid FROM {table} NOT INDEXED WHERE {lower}{predicate} ORDER BY rowid LIMIT ?",
                (*args, cutoff, batch),
            )]
            if not ids:
                break
            after = ids[-1]
            # Recheck mutable fields under the write lock, by primary key only.
            # json_each also works on SQLite builds with a 999-variable limit.
            deleted += conn.execute(
                f"DELETE FROM {table} WHERE rowid IN (SELECT value FROM json_each(?)) AND {predicate}",
                (json.dumps(ids), cutoff),
            ).rowcount
        if len(ids) < batch:
            break
        # SQLite gives no priority to a waiting risk writer over our next batch.
        time.sleep(0.025)
    if deleted:
        log.info("Pruned %d rows from %s (retention=%dd)", deleted, table, days)
    return deleted


def prune_heartbeat_rows(retention_days: int, *, batch: int = 1000, max_batches: int = 1000) -> int:
    """Apply the shorter heartbeat window only to rows still marked as heartbeats."""
    return _prune_expired("activity_log", "created_at", retention_days, batch, max_batches, heartbeat=True)


def _resolve_failed_retention_hours(settings: dict | None = None) -> int:
    """Resolve the terminal queue-row retention window (hours) from settings."""
    if settings is None:
        raw = kv_get("forven:pipeline:settings", {}) or {}
        settings = raw if isinstance(raw, dict) else {}
    try:
        value = int(settings.get("failed_retention_hours", DEFAULT_FAILED_RETENTION_HOURS))
    except (TypeError, ValueError):
        value = DEFAULT_FAILED_RETENTION_HOURS
    return max(0, value)


# Per-table terminal-row prune rules. ``ts_column`` is the completion timestamp.
# Only DEFINITIVELY terminal statuses are eligible; ``failed`` is handled
# separately (longer window + recovery-aware filter) and ``interrupted`` is never
# touched. Table names are a fixed whitelist (interpolated into SQL, never user
# input). ``agent_tasks`` has an AFTER-DELETE FTS trigger (handled by SQLite);
# ``tasks`` has no triggers.
_TERMINAL_TASK_TABLES: tuple[tuple[str, str], ...] = (
    ("agent_tasks", "completed_at"),
    ("tasks", "completed_at"),
)
# ``reviewed`` is ``done`` after the Brain has read the result
# (brain.mark_agent_tasks_reviewed). The Brain reviews nearly every finished
# task within a cycle, so leaving it out kept almost every completed run
# forever: on one two-month-old install agent_tasks was 927 MB (plus 298 MB of
# search index) while the 30-day window only ever applied to the few runs the
# Brain had not read.
_DEFINITIVE_TERMINAL_STATUSES = ("done", "completed", "reviewed", "cancelled")

# Child tables keyed by the run's display id (T…/B…). Cascade-deleted with
# their parent queue row so pruning a run never strands transcript/audit
# fragments (pre-cascade, these tables accumulated orphans forever while the
# runs they described were already gone).
_TASK_CHILD_TABLES: tuple[tuple[str, str], ...] = (
    ("agent_task_messages", "task_display_id"),
    ("task_audit_log", "task_id"),
    ("tool_truncations", "task_display_id"),
)


def _display_ids_for_prune(table: str, rows: list, ids: set[str]) -> list[str]:
    """Display ids (T…/B…) for the queue rows about to be deleted."""
    display_ids: list[str] = []
    for row in rows:
        if str(row["id"]) not in ids:
            continue
        if table == "agent_tasks":
            display_id = str(row["display_id"] or "").strip() if "display_id" in row.keys() else ""
            if not display_id:
                display_id = f"T{int(row['id']):05d}"
        else:  # tasks (brain_invoke) — the worker keys audit rows as B%04d
            display_id = f"B{int(row['id']):04d}"
        display_ids.append(display_id)
    return display_ids


def _prune_terminal_rows(
    table: str,
    ts_column: str,
    cutoff: str,
    *,
    statuses: tuple[str, ...],
    batch: int,
    max_batches: int,
    failed_recovery_safe: bool = False,
) -> int:
    """Bounded-batch delete terminal queue rows older than ``cutoff``.

    ``failed_recovery_safe`` excludes rows whose persisted error matches the
    recovery loop's re-queue predicate, so we never delete what
    ``recover_stale_running_tasks`` would re-pend. Each batch is its own short
    write txn so the queue write lock is never held long.
    """
    status_ph = ",".join("?" for _ in statuses)
    select_cols = "id, error, display_id" if table == "agent_tasks" else "id, error"
    deleted_total = 0
    # Page forward by ``id`` so recovery-protected ``failed`` rows we deliberately
    # skip don't block progress (a fixed LIMIT window would re-fetch them forever).
    last_id = -1
    for _ in range(max_batches):
        with get_db() as conn:
            rows = conn.execute(
                f"""
                SELECT {select_cols} FROM {table}
                WHERE status IN ({status_ph})
                  AND {ts_column} IS NOT NULL
                  AND datetime({ts_column}) < datetime(?)
                  AND id > ?
                ORDER BY id
                LIMIT ?
                """,
                (*statuses, cutoff, last_id, int(batch)),
            ).fetchall()
            if not rows:
                break
            last_id = int(rows[-1]["id"])
            if failed_recovery_safe:
                ids = [
                    str(r["id"])
                    for r in rows
                    if not (
                        _is_likely_rate_limit_error(r["error"])
                        or _is_likely_transient_provider_error(r["error"])
                    )
                ]
            else:
                ids = [str(r["id"]) for r in rows]
            if ids:
                # Cascade the run's transcript/audit/truncation children first
                # so they never outlive their parent as unreachable orphans.
                display_ids = _display_ids_for_prune(table, rows, set(ids))
                if display_ids:
                    did_ph = ",".join("?" for _ in display_ids)
                    for child_table, child_col in _TASK_CHILD_TABLES:
                        try:
                            conn.execute(
                                f"DELETE FROM {child_table} WHERE {child_col} IN ({did_ph})",
                                display_ids,
                            )
                        except sqlite3.OperationalError:
                            pass  # older schema without the child table
                id_ph = ",".join("?" for _ in ids)
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE id IN ({id_ph})",
                    ids,
                )
                deleted_total += cur.rowcount or 0
        if len(rows) < batch:
            break
        time.sleep(0.025)
    return deleted_total


def prune_terminal_task_rows(
    failed_retention_hours: int,
    *,
    batch: int = 500,
    max_batches: int = 400,
) -> int:
    """Hard-delete aged terminal queue rows from agent_tasks/tasks.

    Definitively-terminal rows (``done``/``completed``/``cancelled``) prune at
    ``failed_retention_hours``; ``failed`` rows prune at a strictly longer window
    AND only when their error is not one the recovery loop would re-queue.
    ``interrupted``/in-flight rows are never touched. ``<= 0`` disables it.
    """
    if failed_retention_hours <= 0:
        return 0
    now = _now()
    terminal_cutoff = (now - timedelta(hours=failed_retention_hours)).strftime(
        "%Y-%m-%dT%H:%M:%S+00:00"
    )
    failed_cutoff = (
        now - timedelta(hours=failed_retention_hours * _FAILED_WINDOW_MULTIPLIER)
    ).strftime("%Y-%m-%dT%H:%M:%S+00:00")

    deleted_total = 0
    for table, ts_column in _TERMINAL_TASK_TABLES:
        try:
            deleted_total += _prune_terminal_rows(
                table,
                ts_column,
                terminal_cutoff,
                statuses=_DEFINITIVE_TERMINAL_STATUSES,
                batch=batch,
                max_batches=max_batches,
            )
            deleted_total += _prune_terminal_rows(
                table,
                ts_column,
                failed_cutoff,
                statuses=("failed",),
                batch=batch,
                max_batches=max_batches,
                failed_recovery_safe=True,
            )
        except sqlite3.OperationalError as exc:
            # A missing table/column on an older schema must not abort the job.
            log.warning("maintenance: skipping terminal prune for %s (%s)", table, exc)
    if deleted_total:
        log.info(
            "Pruned %d terminal queue rows (retention=%dh, failed=%dh)",
            deleted_total,
            failed_retention_hours,
            failed_retention_hours * _FAILED_WINDOW_MULTIPLIER,
        )
    return deleted_total


# A task in one of these states never runs again, so the checkpoint its run
# saved (the whole conversation, rewritten after every tool round) can never
# be resumed. ``failed`` and ``interrupted`` are left out: recovery re-queues
# those, and a checkpoint that says a tool call was in flight is what stops
# that call from being replayed.
_FINISHED_CHECKPOINT_STATUSES = ("done", "completed", "reviewed", "cancelled")
_AGENT_CHECKPOINT_PREFIX = "agent_checkpoint:"
_CANDLE_SNAPSHOT_PREFIX = "market:candles:"
# A candle snapshot is rewritten every time its coin and interval are fetched.
# One that has gone a week without a write belongs to a pair nothing scans any
# more.
CANDLE_SNAPSHOT_MAX_AGE_DAYS = 7


def _prefix_range(prefix: str) -> tuple[str, str]:
    """Key bounds for a prefix scan that can use the kv primary key (SQLite's
    LIKE is case-insensitive by default and cannot)."""
    return prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1)


def prune_finished_agent_checkpoints(*, batch: int = 500, max_batches: int = 200) -> int:
    """Delete saved agent checkpoints whose task has finished or no longer exists.

    A blocked run can be resumed from its checkpoint, so those are kept, as
    are the checkpoints of failed, interrupted, queued and running tasks. The
    rest were never removed: one install held 12,207 of them (413 MB), 90% for
    tasks that could not run again.
    """
    low, high = _prefix_range(_AGENT_CHECKPOINT_PREFIX)
    status_ph = ",".join("?" for _ in _FINISHED_CHECKPOINT_STATUSES)
    deleted_total = 0
    for _ in range(max_batches):
        with get_db() as conn:
            cur = conn.execute(
                f"""
                DELETE FROM kv WHERE key IN (
                    SELECT k.key FROM kv k
                    LEFT JOIN agent_tasks t ON t.id = CAST(substr(k.key, ?) AS INTEGER)
                    WHERE k.key >= ? AND k.key < ?
                      AND (t.id IS NULL OR t.status IN ({status_ph}))
                    LIMIT ?
                )
                """,
                (len(_AGENT_CHECKPOINT_PREFIX) + 1, low, high, *_FINISHED_CHECKPOINT_STATUSES, int(batch)),
            )
            deleted = cur.rowcount or 0
        deleted_total += deleted
        if deleted < batch:
            break
        time.sleep(0)
    if deleted_total:
        log.info("Pruned %d agent checkpoints of finished tasks", deleted_total)
    return deleted_total


def prune_stale_candle_snapshots(max_age_days: int = CANDLE_SNAPSHOT_MAX_AGE_DAYS) -> int:
    """Delete shared candle snapshots that nothing has refreshed for a week.

    They are a cache (forven.market_cache): a reader that finds none fetches
    the candles and writes a new one. ``<= 0`` disables it.
    """
    if max_age_days <= 0:
        return 0
    low, high = _prefix_range(_CANDLE_SNAPSHOT_PREFIX)
    cutoff = (_now() - timedelta(days=max_age_days)).isoformat()
    with get_db() as conn:
        cur = conn.execute(
            "DELETE FROM kv WHERE key >= ? AND key < ? "
            "AND updated_at IS NOT NULL AND datetime(updated_at) < datetime(?)",
            (low, high, cutoff),
        )
        deleted = cur.rowcount or 0
    if deleted:
        log.info("Pruned %d candle snapshots not refreshed in %d days", deleted, max_age_days)
    return deleted


def run_db_maintenance(
    settings: dict | None = None, *, vacuum: bool = False, scheduled: bool = False,
) -> dict:
    """Prune aged rows across all retention-managed tables, then checkpoint WAL.

    Safe to run while the app is live: pruning is batched (short txns) and the
    WAL checkpoint is PASSIVE. VACUUM is opt-in only (``vacuum=True``) because it
    takes an exclusive lock on the whole file.
    """
    retention = _resolve_retention(settings)
    summary: dict[str, int] = {}

    summary["backtest_results"] = prune_trashed_backtest_results(
        retention["retention_backtest_trash_days"], _defer_files=True,
    )
    # Direct callers may request a one-off sweep by passing artifact limits.
    # Saved numbers alone never authorize automatic changes on upgrade.
    one_off = (
        not scheduled and isinstance(settings, dict) and RETENTION_ENABLED not in settings
        and ("results_artifacts_max_gb" in settings or "retention_archived_result_artifacts_days" in settings)
    )
    storage = _result_storage_settings(settings)
    summary["result_artifacts_removed"] = 0
    if one_off or storage[RETENTION_ENABLED] is True:
        max_artifacts_gb, archived_chart_days = _resolve_result_storage_settings(storage)
        summary["result_artifacts_removed"] = prune_result_artifacts(
            max_artifacts_gb, archived_chart_days, _scheduled=scheduled or settings is None,
        )
    for setting_key, tables in _AGE_PRUNE_TABLES.items():
        for table, ts_column in tables:
            try:
                summary[table] = prune_table_by_age(table, ts_column, retention[setting_key])
            except sqlite3.OperationalError as exc:
                # A missing table on an older schema must not abort the whole job.
                log.warning("maintenance: skipping %s (%s)", table, exc)
                summary[table] = 0

    try:
        summary["heartbeat_rows"] = prune_heartbeat_rows(retention["retention_heartbeat_days"])
    except sqlite3.OperationalError as exc:
        log.warning("maintenance: skipping heartbeat prune (%s)", exc)
        summary["heartbeat_rows"] = 0

    # Prune aged, definitively-terminal queue rows (agent_tasks/tasks). Recovery
    # never re-pends what we delete here; ``interrupted`` rows are left intact.
    summary["terminal_task_rows"] = prune_terminal_task_rows(
        _resolve_failed_retention_hours(settings)
    )

    # Key-value rows nothing can read again: checkpoints of finished agent
    # tasks and candle snapshots of pairs no longer scanned.
    for name, prune in (
        ("agent_checkpoints", prune_finished_agent_checkpoints),
        ("candle_snapshots", prune_stale_candle_snapshots),
    ):
        try:
            summary[name] = prune()
        except sqlite3.OperationalError as exc:
            log.warning("maintenance: skipping %s prune (%s)", name, exc)
            summary[name] = 0

    # GO-LIVE-1 hygiene: reap live notional ceilings still held by terminal
    # (or deleted) strategies — dormant live arming must not outlive its owner.
    try:
        from forven.exchange.risk import revoke_dead_strategy_ceilings

        summary["stale_live_ceilings_revoked"] = len(revoke_dead_strategy_ceilings())
    except Exception:
        log.exception("maintenance: stale live-ceiling reap failed")
        summary["stale_live_ceilings_revoked"] = 0

    try:
        busy, log_pages, checkpointed = checkpoint_wal("PASSIVE")
        summary["wal_checkpointed_pages"] = checkpointed
    except Exception:
        log.exception("maintenance: WAL checkpoint failed")

    if vacuum and any(summary.get(k, 0) for k in ("backtest_results", "activity_log")):
        try:
            summary["vacuumed"] = 1 if vacuum_db() else 0
        except Exception:
            log.exception("maintenance: VACUUM failed")
            summary["vacuumed"] = 0

    log.info("DB maintenance complete: %s", summary)
    return summary


def vacuum_db() -> bool:
    """Reclaim file space by rewriting the database (exclusive lock).

    Heavy on a multi-GB DB — call manually after a large prune, not on the
    routine schedule. Runs in autocommit mode (VACUUM cannot run inside a txn).
    """
    # Resolve the path at call time via the config module so test-home patches
    # (which rebind forven.config.FORVEN_DB) cover this too — a by-value import
    # captured at module load would VACUUM the live production DB from a test.
    import forven.config as _cfg

    conn = sqlite3.connect(str(_cfg.FORVEN_DB), timeout=120, isolation_level=None)
    try:
        conn.execute("VACUUM")
    finally:
        conn.close()
    log.info("VACUUM complete")
    return True
