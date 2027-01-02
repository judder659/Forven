import json
import logging
import math
import sqlite3

from datetime import datetime, timedelta, timezone
from fastapi import HTTPException

from forven import api_core as core
from forven.db import _now, get_db
from forven.job_history import BACKTEST_JOB_ID, TASK_BUCKET, TASK_JOB_ID, TASK_UPDATED_AT

log = logging.getLogger("forven.api_domains.jobs")

# Jobs stuck in "running" longer than this are auto-failed.
_STALE_JOB_TIMEOUT_MINUTES = 15
# One millisecond in Julian days with margin for floating-point subtraction.
_ADJACENT_JULIAN_BUCKET_RANGE = 1.5 / 86_400_000


def _normalize_job_status(raw: object) -> str:
    value = str(raw or "").strip().lower()
    if value in {"running", "queued", "pending", "succeeded", "failed", "cancelled"}:
        return value
    if value in {"done", "completed", "complete", "success"}:
        return "succeeded"
    if value in {"error", "errored", "failed_permanent"}:
        return "failed"
    return "pending"


def _job_metadata(raw: str | bytes | None) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _job_time(value: object) -> float:
    timestamp = core._to_datetime_sort_key(value)
    return timestamp if math.isfinite(timestamp) else 0.0


def _maybe_expire_stale_job(
    conn: sqlite3.Connection, result_id: str, cfg: dict, created_at: str,
) -> tuple[str, dict]:
    """Do not let a stale polling snapshot overwrite a heartbeat or a real result."""
    try:
        submitted = cfg.get("heartbeat_at") or cfg.get("submitted_at") or created_at or ""
        ts = datetime.fromisoformat(str(submitted).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age_minutes = (datetime.now(timezone.utc) - ts).total_seconds() / 60.0
        if age_minutes < _STALE_JOB_TIMEOUT_MINUTES:
            return "running", cfg

        row = conn.execute(
            "SELECT config_json, result_type FROM backtest_results WHERE result_id=?", (result_id,)
        ).fetchone()
        if not row:
            return "cancelled", cfg
        current = json.loads(row["config_json"] or "{}")
        if current != cfg:
            return _normalize_job_status(current.get("status", "succeeded")), current

        # Queued manual work has no heartbeat until a worker claims it. A
        # surviving executor can still run it after an earlier backtest finishes.
        if cfg.get("status") == "queued" and cfg.get("background_submit"):
            from forven.gauntlet.worker import owner_is_alive

            if owner_is_alive(cfg):
                return "queued", cfg

        # An optimizer has its own (usually longer) deadline. Merely opening
        # the job status page must not cancel an otherwise healthy worker.
        if row["result_type"] == "optimization":
            from forven.gauntlet.tasks import _async_result_max_age_minutes
            from forven.gauntlet.worker import owner_is_alive

            if age_minutes < _async_result_max_age_minutes() and owner_is_alive(cfg):
                return "running", cfg

        failed = {
            **cfg, "status": "failed", "completed_at": _now(),
            "error": f"No job progress for {int(age_minutes)} minutes. Check the worker before retrying.",
        }
        changed = conn.execute(
            """UPDATE backtest_results SET config_json=? WHERE result_id=? AND config_json IS ?
               AND NULLIF(TRIM(deleted_at), '') IS NULL
               AND NOT EXISTS (SELECT 1 FROM backtest_result_trash t WHERE t.result_id=backtest_results.result_id)""",
            (json.dumps(failed), result_id, row["config_json"]),
        )
        if changed.rowcount:
            log.warning("Retired stale job %s after %.1f minutes without progress", result_id, age_minutes)
            return "failed", failed
        latest = conn.execute("SELECT config_json FROM backtest_results WHERE result_id=?", (result_id,)).fetchone()
        if not latest:
            return "cancelled", cfg
        current = json.loads(latest["config_json"] or "{}")
        return _normalize_job_status(current.get("status", "succeeded")), current
    except Exception as exc:
        log.debug("Stale job check failed for %s: %s", result_id, exc)
        return "running", cfg


def _get_job_from_sqlite(job_id: str) -> dict | None:
    """Fast single-job lookup from SQLite only (no ChromaDB)."""
    if job_id.startswith("dj-"):
        from forven.portfolio.research import job_status

        return job_status(job_id)
    # 1. Check tasks table
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT id, type, payload, status, created_at, completed_at, error "
                f"FROM tasks WHERE {TASK_JOB_ID} = ? ORDER BY id DESC LIMIT 1",
                (job_id,),
            ).fetchone()
            if row:
                payload = _job_metadata(row["payload"])
                return {
                    "id": job_id,
                    "type": str(row["type"] or "job"),
                    "status": _normalize_job_status(row["status"]),
                    "created_at": str(row["created_at"] or _now()),
                    "updated_at": str(row["completed_at"] or row["created_at"] or _now()),
                    "error": str(row["error"] or "") or None,
                    "result_id": payload.get("result_id"),
                    "progress": payload.get("progress"),
                    "strategy_id": payload.get("strategy_id"),
                    "symbol": payload.get("symbol"),
                    "timeframe": payload.get("timeframe"),
                }
    except Exception:
        pass

    # 2. Check backtest_results table (completed jobs)
    try:
        with get_db() as conn:
            brow = conn.execute(
                "SELECT result_id, result_type, config_json, created_at "
                f"FROM backtest_results WHERE {BACKTEST_JOB_ID} = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (job_id,),
            ).fetchone()
            if brow:
                cfg = _job_metadata(brow["config_json"])
                bt_status = _normalize_job_status(cfg.get("status", "succeeded"))

                # Auto-fail stale "running" jobs that have exceeded the timeout.
                if bt_status == "running" or (bt_status == "queued" and cfg.get("background_submit")):
                    bt_status, cfg = _maybe_expire_stale_job(
                        conn, brow["result_id"], cfg, brow["created_at"],
                    )
                    if bt_status == "running" and cfg.get("status") == "queued":
                        bt_status = "queued"

                return {
                    "id": job_id,
                    "type": str(brow["result_type"] or "backtest"),
                    "status": bt_status,
                    "created_at": str(brow["created_at"] or _now()),
                    "updated_at": str(cfg.get("completed_at") or brow["created_at"] or _now()),
                    "error": str(cfg.get("error") or "") or None,
                    "result_id": str(brow["result_id"] or ""),
                    "progress": cfg.get("progress"),
                    "strategy_id": cfg.get("strategy_id"),
                    "symbol": cfg.get("symbol"),
                    "timeframe": cfg.get("timeframe"),
                }
    except Exception:
        pass

    return None


def _expire_recent_backtests() -> None:
    """Refresh abandoned jobs before status filtering, outside the history read."""
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=_STALE_JOB_TIMEOUT_MINUTES)).isoformat()
    with get_db() as conn:
        # The job-ID expression returns text or NULL. A text range skips
        # unrelated large reports via the index, retaining even legacy blank
        # IDs for expiry. The visible history only includes nonempty IDs.
        rows = conn.execute(
            f"""WITH candidates AS (
                SELECT result_id, config_json, created_at,
                       CASE WHEN json_valid(config_json) THEN config_json ELSE '{{}}' END AS cfg
                  FROM backtest_results
                 WHERE {BACKTEST_JOB_ID} >= '' AND NULLIF(TRIM(deleted_at), '') IS NULL
                   AND NOT EXISTS (SELECT 1 FROM backtest_result_trash t WHERE t.result_id = backtest_results.result_id)
            ), stale AS MATERIALIZED (
                SELECT result_id, config_json, created_at, trim(json_extract(cfg, '$.job_id')) AS job_id
                  FROM candidates
                 WHERE (lower(trim(json_extract(cfg, '$.status'))) = 'running'
                        OR (lower(trim(json_extract(cfg, '$.status'))) = 'queued' AND json_extract(cfg, '$.background_submit')))
                   AND julianday(COALESCE(NULLIF(json_extract(cfg, '$.heartbeat_at'), ''),
                                          NULLIF(json_extract(cfg, '$.submitted_at'), ''), created_at)) <= julianday(?)
                 ORDER BY julianday(created_at) DESC, created_at DESC LIMIT 200
            ), owning_tasks AS MATERIALIZED (
                SELECT {TASK_JOB_ID} AS job_id, MAX(id) AS task_id FROM tasks
                 WHERE {TASK_JOB_ID} IN (SELECT job_id FROM stale) GROUP BY job_id
            )
            SELECT result_id, config_json, created_at FROM stale
             WHERE NOT EXISTS (SELECT 1 FROM owning_tasks o JOIN tasks t ON t.id = o.task_id
                                WHERE o.job_id = stale.job_id AND lower(trim(t.status)) = 'running')""",
            (cutoff,),
        ).fetchall()
        for row in rows:
            cfg = _job_metadata(row["config_json"])
            if cfg:
                _maybe_expire_stale_job(conn, row["result_id"], cfg, row["created_at"])


def _recent_compat_candidates(
    conn: sqlite3.Connection, limit: int, status: str | None,
) -> tuple[list[sqlite3.Row], list[sqlite3.Row], list[sqlite3.Row]]:
    tasks = conn.execute(
        f"""SELECT {TASK_JOB_ID} AS job_id, {TASK_UPDATED_AT} AS updated_at, {TASK_BUCKET} AS bucket
              FROM tasks WHERE {TASK_BUCKET} IS NOT NULL AND (? IS NULL OR compat_job_status(status) = ?)
             ORDER BY {TASK_BUCKET} DESC, compat_job_time(updated_at) DESC, job_id DESC LIMIT ?""",
        (status, status, limit),
    ).fetchall()
    legacy = conn.execute(
        f"""SELECT {TASK_JOB_ID} AS job_id, {TASK_UPDATED_AT} AS updated_at
              FROM tasks WHERE {TASK_BUCKET} IS NULL AND (? IS NULL OR compat_job_status(status) = ?)
             ORDER BY compat_job_time(updated_at) DESC, job_id DESC LIMIT ?""",
        (status, status, limit),
    ).fetchall()
    backtests = conn.execute(
        f"""WITH valid AS (
                SELECT result_id, created_at, CASE WHEN json_valid(config_json) THEN config_json ELSE '{{}}' END AS cfg
                  FROM backtest_results
                 WHERE {BACKTEST_JOB_ID} > '' AND NULLIF(TRIM(deleted_at), '') IS NULL
                   AND NOT EXISTS (SELECT 1 FROM backtest_result_trash t WHERE t.result_id = backtest_results.result_id)
            )
            SELECT trim(json_extract(cfg, '$.job_id')) AS job_id,
                   COALESCE(NULLIF(json_extract(cfg, '$.completed_at'), ''), created_at) AS updated_at
              FROM valid
             WHERE (? IS NULL OR compat_job_status(COALESCE(json_extract(cfg, '$.status'), 'succeeded')) = ?)
             ORDER BY compat_job_time(updated_at) DESC, job_id DESC LIMIT ?""",
        (status, status, limit),
    ).fetchall()
    return tasks, legacy, backtests


def _preceding_task_bucket_can_out_rank(
    conn: sqlite3.Connection, boundary: sqlite3.Row, status: str | None, cutoff: tuple[float, str],
) -> bool:
    # SQLite rounds fractions into milliseconds and Python can map both sides
    # of a bucket boundary to the same timestamp. Compare any such rows by ID.
    if cutoff[0] - _job_time(boundary["updated_at"]) > 0.002:
        return False
    bucket = boundary["bucket"]
    return conn.execute(
        f"""SELECT 1 FROM tasks
               WHERE {TASK_BUCKET} >= ? AND {TASK_BUCKET} < ?
                 AND (? IS NULL OR compat_job_status(status) = ?)
                 AND (compat_job_time({TASK_UPDATED_AT}), {TASK_JOB_ID}) > (?, ?)
               LIMIT 1""",
        (bucket - _ADJACENT_JULIAN_BUCKET_RANGE, bucket, status, status, *cutoff),
    ).fetchone() is not None


def _resolve_compat_job_rows(
    conn: sqlite3.Connection, limit: int, status: str | None, portfolio_kind: str, job_ids: str | None,
) -> list[sqlite3.Row]:
    task_filter = f"WHERE {TASK_JOB_ID} IN (SELECT value FROM json_each(:job_ids))" if job_ids is not None else ""
    backtest_filter = f"AND {BACKTEST_JOB_ID} IN (SELECT value FROM json_each(:job_ids))" if job_ids is not None else ""
    return conn.execute(
            f"""WITH tasks_json AS (
                SELECT id, type, status, created_at, completed_at, error, {TASK_JOB_ID} AS job_id FROM tasks {task_filter}
            ), backtests_json AS (
                SELECT result_id, result_type, created_at, {BACKTEST_JOB_ID} AS job_id,
                       CASE WHEN json_valid(config_json) THEN config_json ELSE '{{}}' END AS cfg
                  FROM backtest_results
                 WHERE NULLIF(TRIM(deleted_at), '') IS NULL
                   AND NOT EXISTS (SELECT 1 FROM backtest_result_trash t WHERE t.result_id = backtest_results.result_id) {backtest_filter}
            ), candidates AS (
                SELECT 'task' AS source, job_id,
                       type, compat_job_status(status) AS status, created_at,
                       COALESCE(NULLIF(completed_at, ''), created_at) AS updated_at,
                       error, NULL AS result_id, id AS attempt_order
                  FROM tasks_json
                UNION ALL
                SELECT 'backtest', job_id, result_type,
                       compat_job_status(COALESCE(json_extract(cfg, '$.status'), 'succeeded')), created_at,
                       COALESCE(NULLIF(json_extract(cfg, '$.completed_at'), ''), created_at),
                       json_extract(cfg, '$.error'), result_id, compat_job_time(created_at)
                  FROM backtests_json
                 WHERE job_id <> ''
            ), latest_attempts AS (
                SELECT *, ROW_NUMBER() OVER (PARTITION BY source, job_id ORDER BY attempt_order DESC, result_id DESC) AS attempt
                  FROM candidates
            ), ranked_jobs AS (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY job_id ORDER BY CASE
                        WHEN source = 'task' AND status = 'running' THEN 0
                        WHEN source = 'backtest' THEN 1
                        ELSE 2 END
                ) AS preferred
                  FROM latest_attempts WHERE attempt = 1
            ), latest AS (
                SELECT * FROM ranked_jobs r
                 WHERE preferred = 1 AND (:status IS NULL OR status = :status)
                   AND NOT EXISTS (SELECT 1 FROM data_jobs d WHERE d.id = r.job_id AND d.kind = :kind)
                 ORDER BY compat_job_time(updated_at) DESC, job_id DESC LIMIT :limit
            )
            SELECT latest.job_id, latest.type, latest.status, latest.created_at, latest.updated_at,
                   latest.error, latest.result_id, COALESCE(t.payload, b.config_json) AS cfg
              FROM latest
              LEFT JOIN tasks t ON latest.source = 'task' AND t.id = latest.attempt_order
              LEFT JOIN backtest_results b ON latest.source = 'backtest' AND b.result_id = latest.result_id
             ORDER BY compat_job_time(latest.updated_at) DESC, latest.job_id DESC""",
            {"job_ids": job_ids, "status": status, "kind": portfolio_kind, "limit": limit},
    ).fetchall()


def _read_compat_job_history(limit: int, status: str | None, portfolio_kind: str) -> list[dict]:
    with get_db() as conn:
        conn.execute("BEGIN")
        conn.create_function("compat_job_status", 1, _normalize_job_status, deterministic=True)
        conn.create_function("compat_job_time", 1, _job_time, deterministic=True)
        page_size = max(limit * 2, 50)
        sources = _recent_compat_candidates(conn, page_size, status)
        job_ids = {row["job_id"] for page in sources for row in page}
        if not job_ids:
            return []
        rows = _resolve_compat_job_rows(conn, limit, status, portfolio_kind, json.dumps(list(job_ids)))

        # All shortlists use the final time and ID ordering, even within an
        # indexed millisecond. Duplicates can still push a distinct job off a
        # page. Resolve the full history only when that can affect the result.
        def sort_key(row: sqlite3.Row) -> tuple[float, str]:
            return _job_time(row["updated_at"]), row["job_id"]

        cutoff = sort_key(rows[-1]) if len(rows) == limit else None
        more_candidates = any(len(page) == page_size and (cutoff is None or sort_key(page[-1]) > cutoff) for page in sources)
        indexed = sources[0]
        if more_candidates or (
            cutoff is not None and len(indexed) == page_size
            and _preceding_task_bucket_can_out_rank(conn, indexed[-1], status, cutoff)
        ):
            rows = _resolve_compat_job_rows(conn, limit, status, portfolio_kind, None)
    jobs = []
    for row in rows:
        cfg = _job_metadata(row["cfg"])
        jobs.append({
            "id": str(row["job_id"]),
            "type": str(row["type"] or ("backtest" if row["result_id"] else "job")),
            "status": row["status"],
            "created_at": str(row["created_at"] or _now()),
            "updated_at": str(row["updated_at"] or row["created_at"] or _now()),
            "error": str(row["error"] or "") or None,
            "result_id": row["result_id"] or cfg.get("result_id"),
            "progress": cfg.get("progress"),
            "strategy_id": cfg.get("strategy_id"),
            "symbol": cfg.get("symbol"),
            "timeframe": cfg.get("timeframe"),
        })
    return jobs


def _collect_compat_jobs(limit: int = 200, status: str | None = None) -> list[dict]:
    from forven.portfolio.research import KIND, recent_jobs

    normalized_filter = _normalize_job_status(status) if status else None
    _expire_recent_backtests()
    jobs = _read_compat_job_history(limit, normalized_filter, KIND)
    portfolio_status = ["pending", "interrupted"] if normalized_filter == "pending" else normalized_filter
    jobs.extend(recent_jobs(limit, status=portfolio_status, order_by_update=True))
    jobs.sort(key=lambda row: _job_time(row.get("updated_at") or row.get("created_at")), reverse=True)
    return jobs[:limit]


def get_jobs_compat(status: str | None = None, limit: int = 50):
    return _collect_compat_jobs(limit=max(limit, 1), status=status)


def get_job_compat(job_id: str):
    requested = str(job_id or "").strip()
    if not requested:
        raise HTTPException(status_code=404, detail="job not found")

    # Fast path: look up directly in SQLite to avoid expensive ChromaDB scan.
    hit = _get_job_from_sqlite(requested)
    if hit:
        return hit

    # Slow fallback: full scan (includes ChromaDB).
    for job in _collect_compat_jobs(limit=500):
        if str(job.get("id")) == requested:
            return job
    raise HTTPException(status_code=404, detail="job not found")


def cancel_job_compat(job_id: str):
    requested = str(job_id or "").strip()
    if not requested:
        raise HTTPException(status_code=404, detail="job not found")
    if requested.startswith("dj-"):
        from forven.portfolio.research import cancel_job

        result = cancel_job(requested)
        if result is not None:
            return result
    return {"status": "ok", "message": "Cancellation is not supported by this backend compatibility mode."}


__all__ = [
    "cancel_job_compat",
    "get_job_compat",
    "get_jobs_compat",
]
