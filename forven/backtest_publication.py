"""Authority checks for publishing committed canonical results to strategy state."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from typing import Any


def strategy_snapshot(row: Mapping[str, Any]) -> str:
    """Bind a run to the submitted strategy, independently of its mutable metrics."""
    keys = (
        "id", "stage", "status", "stage_changed_at", "type", "runtime_type", "definition_json",
        "params", "symbol", "timeframe", "pinned_backtest_id",
    )
    payload = json.dumps([row.get(key) for key in keys], default=str, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def metrics_for_new_run(observed: dict[str, Any], previous: object) -> dict[str, Any]:
    """Keep strategy identity, never scores, samples or test counts from a previous run."""
    metrics = dict(observed)
    if isinstance(previous, dict) and "archetype_fingerprint" in previous:
        metrics.setdefault("archetype_fingerprint", previous["archetype_fingerprint"])
    return metrics


def matrix_run_metrics(
    conn: sqlite3.Connection, strategy_id: str, run_id: str, symbol: str, timeframe: str,
) -> dict[str, Any] | None:
    """Matrix contexts finish out of order. Verify the selected run, never the latest sibling."""
    from forven.symbols import normalize_symbol
    from forven.transition_evidence import VISIBLE_BASELINE_SQL, is_nonresult_validation_row, result_object

    row = conn.execute(
        f"""SELECT br.metrics_json, br.config_json, br.symbol FROM backtest_results br
            WHERE br.result_id=? AND br.strategy_id=? AND br.timeframe=? AND {VISIBLE_BASELINE_SQL}""",
        (run_id, strategy_id, timeframe),
    ).fetchone()
    if not row:
        return None
    market = normalize_symbol(symbol)
    stored = normalize_symbol(row["symbol"])
    if not market.ok or not stored.ok or market.symbol != stored.symbol:
        return None
    metrics = result_object(row["metrics_json"])
    config = result_object(row["config_json"])
    if not metrics or config is None or is_nonresult_validation_row(metrics, config):
        return None
    return metrics


def current_submission(
    conn: sqlite3.Connection, strategy: Mapping[str, Any], result_id: str, job_id: str,
    *, workflow_status: str | None, require_sync: bool = True,
) -> dict[str, Any] | None:
    """Read a committed result only while it is still authoritative in this transaction."""
    from forven.transition_evidence import VISIBLE_BASELINE_SQL, is_nonresult_validation_row

    strategy_id = str(strategy["id"])
    if workflow_status not in {None, "passed"}:
        return None
    if conn.execute(
        "SELECT 1 FROM approvals WHERE target_type='strategy' AND target_id=? AND status='pending_approval'",
        (strategy_id,),
    ).fetchone():
        return None
    # created_at is the time of submission, not completion. A slow older
    # calculation finishing last must never replace the newer observation.
    row = conn.execute(
        f"""SELECT br.result_id, br.metrics_json, br.config_json FROM backtest_results br
            WHERE br.strategy_id=? AND {VISIBLE_BASELINE_SQL}
            ORDER BY br.created_at DESC, br.rowid DESC LIMIT 1""",
        (strategy_id,),
    ).fetchone()
    if not row or row["result_id"] != result_id:
        return None
    try:
        config = json.loads(row["config_json"])
        metrics = json.loads(row["metrics_json"])
    except (TypeError, ValueError):
        return None
    if (
        not isinstance(config, dict) or not isinstance(metrics, dict) or not metrics
        or (require_sync and config.get("sync_strategy_state") is not True)
        or config.get("job_id") != job_id or config.get("strategy_snapshot") != strategy_snapshot(strategy)
        or config.get("status") not in {None, "succeeded"}
        or is_nonresult_validation_row(metrics, config)
    ):
        return None
    return metrics
