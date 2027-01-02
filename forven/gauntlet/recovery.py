"""Resolve non-retryable evidence blocks without inventing a quality verdict."""

from __future__ import annotations

import json
import importlib
import logging
from typing import Any

from forven.gauntlet.queries import ACTIVE_WORKFLOW_SQL, STEP_STATUS_SCAN_SQL

log = logging.getLogger(__name__)


def resolve_evidence_blocks(*, limit: int = 50) -> dict[str, int]:
    archive_untestable = importlib.import_module("forven.brain").archive_untestable
    get_db = importlib.import_module("forven.db").get_db
    engine = importlib.import_module("forven.gauntlet.engine")
    _now, cancel_workflow, retry_step = engine._now, engine.cancel_workflow, engine.retry_step

    summary = {"history_requeued": 0, "archived_untestable": 0}
    with get_db() as conn:
        rows = conn.execute(
            f"""SELECT st.id, st.step_key, st.workflow_id, st.status, st.updated_at, st.error_json,
                      w.strategy_id, s.stage_changed_at
               FROM {STEP_STATUS_SCAN_SQL}
               JOIN gauntlet_workflows w ON w.id=st.workflow_id
               JOIN strategies s ON s.id=w.strategy_id
               WHERE st.status='blocked_data'
                 AND w.status='blocked_data' AND s.stage IN ('quick_screen','gauntlet')
                 AND {ACTIVE_WORKFLOW_SQL}
                 AND json_valid(st.error_json)
                 AND json_extract(st.error_json,'$.reason_code')='insufficient_evidence'
                 AND json_extract(st.error_json,'$.retryable')=0
               ORDER BY st.updated_at, st.id LIMIT ?""", (max(1, int(limit)),),
        ).fetchall()
    for row in rows:
        try:
            error: dict[str, Any] = json.loads(row["error_json"])
            history = error.get("history_requirements") or {}
            # Older optimization attempts did not request the planned history.
            # Give those attempts one fresh preflight before deciding no evidence
            # can be obtained. This never resets a completed parameter selection.
            if row["step_key"] == "validation_optimization" and history.get("available_bars") is not None:
                with get_db() as conn:
                    checked = conn.execute(
                        "SELECT 1 FROM gauntlet_events WHERE step_id=? AND event_type='history_recovery_requested'",
                        (row["id"],),
                    ).fetchone()
                if not checked:
                    retry_step(row["id"], actor="gauntlet_history_recovery")
                    with get_db() as conn:
                        conn.execute(
                            """INSERT INTO gauntlet_events
                               (workflow_id,step_id,event_type,message,payload_json,created_at)
                               VALUES (?,?,'history_recovery_requested',?,?,?)""",
                            (row["workflow_id"], row["id"], "Request missing history before parameter selection",
                             row["error_json"], _now()),
                        )
                    summary["history_requeued"] += 1
                    continue
            detail = str(error.get("message") or "history unavailable")
            result = archive_untestable(
                row["strategy_id"],
                code="insufficient_history",
                detail=detail,
                actor="gauntlet_evidence_deferral",
                gauntlet_review=dict(row),
            )
            if result.get("to") == "archived":
                cancel_workflow(
                    row["workflow_id"],
                    actor="gauntlet_evidence_deferral",
                    reason=f"Insufficient validation evidence (not a merit failure): {detail}",
                )
                summary["archived_untestable"] += 1
        except Exception:
            log.exception("Unable to resolve evidence block for %s", row["strategy_id"])
    return summary


def resolve_dead_market_blocks(*, limit: int = 50) -> dict[str, int]:
    """Archive strategies waiting on data that will never come as untestable.

    The data-quality gate blocks a stale series with a retryable
    ``awaiting_data_backfill`` and the step retries until the collector catches
    up. For a dead market (delisted or renamed coin, see
    ``forven.dataeng.dead_markets``) it never does, so the strategy sits in
    quick_screen or gauntlet forever. Those are archived as
    ``untestable:dead_market`` (not a merit failure) and their workflow is
    cancelled. Anything not provably dead keeps waiting.
    """
    archive_untestable = importlib.import_module("forven.brain").archive_untestable
    get_db = importlib.import_module("forven.db").get_db
    cancel_workflow = importlib.import_module("forven.gauntlet.engine").cancel_workflow
    dead_markets = importlib.import_module("forven.dataeng.dead_markets")

    summary = {"archived_dead_market": 0}
    with get_db() as conn:
        rows = conn.execute(
            # The gate records the series it checked; fall back to the strategy's own.
            f"""SELECT w.id AS workflow_id, w.strategy_id, s.stage_changed_at, st.step_key,
                      st.status, st.updated_at, st.error_json,
                      COALESCE(json_extract(st.error_json,'$.quality.details.symbol'), s.symbol) AS symbol,
                      COALESCE(json_extract(st.error_json,'$.quality.details.timeframe'), s.timeframe) AS timeframe
               FROM {STEP_STATUS_SCAN_SQL}
               JOIN gauntlet_workflows w ON w.id=st.workflow_id
               JOIN strategies s ON s.id=w.strategy_id
               WHERE st.status='blocked_data'
                 AND w.status='blocked_data' AND s.stage IN ('quick_screen','gauntlet')
                 AND {ACTIVE_WORKFLOW_SQL}
                 AND json_valid(st.error_json)
                 AND json_extract(st.error_json,'$.reason_code')='awaiting_data_backfill'
               ORDER BY st.updated_at, st.id""",
        ).fetchall()
    if not rows:
        return summary
    index = dead_markets.dead_market_index()
    if not index:
        return summary
    for row in rows:
        # The oldest waits can all be refreshable markets. Limit actual
        # resolutions so those waits cannot hide a delisted coin forever.
        if summary["archived_dead_market"] >= max(int(limit), 1):
            break
        reason = dead_markets.dead_market_reason(row["symbol"], row["timeframe"] or "1h", index=index)
        if not reason:
            continue
        try:
            result = archive_untestable(
                row["strategy_id"],
                code=dead_markets.UNTESTABLE_CODE,
                detail=reason,
                actor="gauntlet_dead_market",
                gauntlet_review=dict(row),
            )
            if result.get("to") == "archived":
                cancel_workflow(
                    row["workflow_id"],
                    actor="gauntlet_dead_market",
                    reason=f"Market data stopped for good (not a merit failure): {reason}",
                )
                summary["archived_dead_market"] += 1
        except Exception:
            log.exception("Unable to archive dead-market strategy %s", row["strategy_id"])
    return summary


def empty_confirmation(metrics: dict, result_id: str) -> dict | None:
    """No fills can establish sizing parity. Only a measured zero is a no-signal outcome."""
    from forven.transition_evidence import evidence_timestamp

    start, end = (evidence_timestamp(metrics.get(key)) for key in ("start_date", "end_date"))
    if (metrics.get("scored_window") != "whole" or not start or not end or start >= end
            or metrics.get("error") or metrics.get("funding_complete") is False):
        return None
    for section in (metrics, metrics.get("out_of_sample"), metrics.get("in_sample", {"total_trades": 0})):
        if (not isinstance(section, dict) or type(section.get("total_trades")) is not int
                or section["total_trades"] != 0):
            return None
    return {
        "status": "failed_gate", "reason_code": "zero_trade", "merit": False, "retryable": False,
        "message": f"Zero trades in the confirmation window ({start.date()} to {end.date()}). "
                   "There are no fills to validate execution sizing.",
        "result_id": result_id,
    }
