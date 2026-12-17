"""Shared read-only evidence checks for lifecycle transitions and dry runs."""

import json
import math
import sqlite3
from datetime import datetime, timezone

from forven import quick_screen_rule
from forven.engine_provenance import is_stale_engine_artifact
from forven.metrics_integrity import check_metrics_integrity

# Apply this predicate to backtest_results AS br before ORDER BY / LIMIT.
# Otherwise a batch of example or what-if runs can displace a real baseline.
# Legacy rows without a config predate both flags.
VISIBLE_EVIDENCE_SQL = """
    NULLIF(TRIM(br.deleted_at), '') IS NULL
    AND NOT EXISTS (SELECT 1 FROM backtest_result_trash trash WHERE trash.result_id = br.result_id)
    AND CASE WHEN json_valid(br.config_json) THEN
        COALESCE(json_extract(br.config_json, '$.what_if'), 0) = 0
        AND COALESCE(json_extract(br.config_json, '$.offline_example'), 0) = 0
    ELSE 1 END
"""
VISIBLE_BASELINE_SQL = f"LOWER(TRIM(br.result_type)) = 'backtest' AND {VISIBLE_EVIDENCE_SQL}"


# New paper-test simulations and older forced signals are diagnostics. Keep
# their rows visible in the ledger, outside all forward evidence samples.
# Legacy rows without metadata still count for activity, never for parity.
PAPER_FORWARD_SQL = """
    CASE WHEN signal_data IS NULL OR TRIM(signal_data) = '' THEN 1
         WHEN json_valid(signal_data) THEN
             COALESCE(json_extract(signal_data, '$.paper_test_simulation'), 0) = 0
             AND COALESCE(json_extract(signal_data, '$.forced_test_signal'), 0) = 0
         ELSE 0 END
"""


VALIDATION_PENDING_STATUSES = frozenset({"pending", "queued", "running", "started", "submitted"})
_VALIDATION_NONRESULT_STATUSES = {
    "failed", "error", "errored", "cancelled", "canceled", "timeout", "timed_out", "crashed",
}


def result_object(raw: object) -> dict | None:
    """Keep legacy empty blobs distinct from broken JSON and non-object payloads."""
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def validation_job_status(metrics_blob: object, config_blob: object) -> str:
    """Both halves of a stored job must agree it finished before it can be scored."""
    status = ""
    for blob in (metrics_blob, config_blob):
        if blob is None:
            continue
        if not isinstance(blob, dict) or str(blob.get("error") or "").strip():
            return "error"
        current = str(blob.get("status") or "").strip().lower()
        if current in _VALIDATION_NONRESULT_STATUSES:
            return current
        if not status or current in VALIDATION_PENDING_STATUSES:
            status = current
    return status


def is_errored_validation_row(metrics_blob: object, config_blob: object) -> bool:
    """A crashed, cancelled or invalid job cannot issue a merit verdict."""
    return validation_job_status(metrics_blob, config_blob) in _VALIDATION_NONRESULT_STATUSES


def is_nonresult_validation_row(metrics_blob: object, config_blob: object) -> bool:
    """Pending and unsuccessful jobs carry no measured verdict."""
    status = validation_job_status(metrics_blob, config_blob)
    return status in VALIDATION_PENDING_STATUSES or status in _VALIDATION_NONRESULT_STATUSES


def workflow_confirmation(conn: sqlite3.Connection, strategy_id: str) -> sqlite3.Row | None:
    """Read the exact confirmation that can be bound at paper admission.

    Only a strategy with no workflow returns None. A workflow with missing
    evidence must never fall through to an older workflow or the screen.
    """
    return conn.execute(
        f"""SELECT w.id AS workflow_id, br.result_id, br.metrics_json, br.config_json
            FROM gauntlet_workflows w
            LEFT JOIN gauntlet_steps s ON s.workflow_id=w.id
              AND s.step_key='confirmation_backtest' AND s.status='passed'
            LEFT JOIN backtest_results br ON br.result_id=s.result_id
              AND br.strategy_id=w.strategy_id AND {VISIBLE_BASELINE_SQL}
            WHERE w.strategy_id=?
            ORDER BY w.definition_version DESC, w.created_at DESC LIMIT 1""",
        (strategy_id,),
    ).fetchone()


def confirmation_metrics(result: sqlite3.Row) -> dict | None:
    """Reject incomplete jobs even if they carry partial performance numbers."""
    metrics = result_object(result["metrics_json"])
    config = result_object(result["config_json"])
    if (not result["result_id"] or not metrics or config is None
            or is_nonresult_validation_row(metrics, config) or is_stale_engine_artifact(config)):
        return None
    return metrics


def evidence_timestamp(raw: object) -> datetime | None:
    """Use UTC for native naive SQLite timestamps, preserving sub-millisecond ordering."""
    try:
        stamp = datetime.fromisoformat(str(raw or "").strip().replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return None
    return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp


def validation_placeholder_current(
    created_at: object, config: dict | None = None, *, now: datetime | None = None,
) -> bool:
    """Age out crashed validation placeholders identically on the gate and status paths."""
    gate = config.get("gauntlet") if isinstance(config, dict) else None
    try:
        minutes = float(gate.get("validation_inflight_max_age_minutes", 60)) if isinstance(gate, dict) else 60
    except (TypeError, ValueError, OverflowError):
        minutes = 60
    if not math.isfinite(minutes) or minutes <= 0:
        minutes = 60
    created = evidence_timestamp(created_at)
    if created is None:
        return True  # No proof of expiry. A real outstanding job must still block.
    return ((now or datetime.now(timezone.utc)) - created).total_seconds() <= minutes * 60


# Large test ledgers need not cross the SQLite boundary to decide timing or
# availability. Keep the full row for zero-fold WFA (the OOS trade count
# matters), legacy non-finite JSON and malformed payloads, so these still
# take the same Python validation path as the actual verdict reader.
JOB_SUMMARY_SQL = """
    CASE WHEN json_valid(br.metrics_json) THEN
        CASE WHEN json_type(br.metrics_json)='object'
                   AND COALESCE(json_array_length(br.metrics_json, '$.splits'), -1) != 0
             THEN json_object('status', json_extract(br.metrics_json, '$.status'),
                              'error', json_extract(br.metrics_json, '$.error'))
             ELSE br.metrics_json END
         ELSE br.metrics_json END
"""


def validation_artifacts(
    conn: sqlite3.Connection, strategy_id: str, current_hash: str | None, *, show_stale: bool = False,
    summary_only: bool = False,
) -> list[tuple[sqlite3.Row, dict]]:
    """Current-parameter artifacts first, then unstamped history, newest first.

    The status and ordering readers can identify superseded parameters.
    The caller decides whether to display pending jobs or skip non-results.
    Defer parsing large metric ledgers until a reader needs a particular test.
    """
    metrics_sql = JOB_SUMMARY_SQL if summary_only else "br.metrics_json"
    rows = conn.execute(
        f"""SELECT br.result_id, br.result_type, {metrics_sql} AS metrics_json, br.config_json,
                   br.symbol, br.timeframe, br.created_at
            FROM backtest_results br
            WHERE br.strategy_id=? AND {VISIBLE_EVIDENCE_SQL}
              AND LOWER(TRIM(br.result_type)) IN (
                  'walk_forward','monte_carlo','param_jitter','parameter_jitter','cost_stress','regime_split'
              )
            ORDER BY julianday(br.created_at) DESC, br.created_at DESC, br.rowid DESC""",
        (strategy_id,),
    )
    matching, legacy, stale = [], [], []
    for row in rows:
        config = result_object(row["config_json"])
        if config is None:
            continue
        stamp = str(config.get("params_hash") or "").strip()
        if not current_hash or not stamp:
            legacy.append((row, config))
        elif stamp == current_hash:
            matching.append((row, config))
        elif show_stale:
            stale.append((row, config))
    return matching + legacy + stale


def has_traded_backtest(conn: sqlite3.Connection, strategy_id: str) -> bool:
    """Require the same recent, successful, non-trashed run on both paths."""
    rows = conn.execute(
        f"""SELECT br.metrics_json, br.config_json FROM backtest_results br
            WHERE br.strategy_id = ? AND {VISIBLE_BASELINE_SQL}
            ORDER BY julianday(br.created_at) DESC, br.created_at DESC, br.rowid DESC LIMIT 50""",
        (strategy_id,),
    )
    for row in rows:
        try:
            metrics = json.loads(row["metrics_json"] or "{}")
            config = json.loads(row["config_json"] or "{}")
        except (ValueError, TypeError, OverflowError):
            continue
        if not isinstance(metrics, dict) or not isinstance(config, dict) or is_nonresult_validation_row(metrics, config):
            continue
        if check_metrics_integrity(metrics):
            continue
        if (quick_screen_rule.largest_sample_trades(metrics) or 0) >= 1:
            return True
    return False
