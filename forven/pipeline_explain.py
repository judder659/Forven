"""Explainable pipeline: why each strategy is where it is, and what moves it.

Read-only aggregation behind ``GET /api/lifecycle/pipeline/explain`` (fleet) and
``GET /api/lifecycle/strategies/{id}/explain`` (single). For every strategy in an
active stage it answers the four operator questions:

1. why is it stuck — the same gate evaluators the real promotion runs, plus the
   readiness checklists, classified through the gate-rejection taxonomy so an
   evidence wait is never presented as a quality failure (or vice versa);
2. which evidence is missing or stale, and how old what exists is;
3. what specific action unblocks it;
4. what transition is expected next, and what triggers it.

Read-only by contract: promotion gates run via ``evaluate_promotion(dry_run=True)``
(no rejection records, no dethrone approvals, no symbol auto-assign, no
graduation snapshots), and the gauntlet rollup already evaluates with
``record_rejection=False``. Polling this surface must never mutate pipeline state.
"""

from collections import Counter
import json
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any

from forven import pipeline_comparisons
from forven.db import get_db, kv_read_scope
from forven.pipeline_activity import (
    ACTIVE_STAGES, PRE_PAPER, REFERENCE_STAGES, STRATEGY_COLUMNS, active_rows, current_workflows,
    pending_strategy_approval,
)
from forven.util import is_untestable_reason, normalize_stage

log = logging.getLogger("forven.pipeline_explain")

# Forward flow of the tradable pipeline (see forven.util.normalize_stage).
_NEXT_STAGE = {
    "quick_screen": "gauntlet",
    "gauntlet": "paper",
    "paper": "probation",
    "probation": "live_graduated",
    "live_graduated": None,
}

_STAGE_LABELS = {
    "quick_screen": "Quick screen",
    "gauntlet": "Gauntlet",
    "paper": "Paper trading",
    "probation": "Probation",
    "live_graduated": "Live",
    "archived": "Archived",
    "rejected": "Rejected",
    "backtest_failed": "Backtest failed",
    "reference": "Reference",
}

# What fires the next transition, keyed by CURRENT stage.
_TRANSITION_TRIGGERS = {
    "quick_screen": "Automatic — promoted once the quick-screen gate passes",
    "gauntlet": (
        "Automatic — the gauntlet workflow promotes once every required "
        "validation test passes and the gauntlet→paper gate clears"
    ),
    "paper": (
        "Gated — live probation starts once its paper trades confirm the backtest "
        "and every probation check passes: by the operator on the strategy page, "
        "or by the probation watchdog when automatic entry is on"
    ),
    "probation": (
        "Gated — full size after enough live trades inside the backtest's range: "
        "graduated by the operator (GO LIVE), or by the watchdog when automatic "
        "graduation is on; a demotion trigger sends it back to paper"
    ),
}

# Probation entry checks (forven.probation.entry_check) -> how the pipeline
# view reads a failing one: an evidence wait, a capacity conflict or merit.
_PROBATION_CHECKS = {
    "paper_window": ("evidence", "invalid_paper_window", ("review_strategy", "Verify when paper trading started")),
    "probation_size": ("evidence", "invalid_probation_size", ("review_settings", "Review both reduced sizes in probation settings")),
    "coin_volume": ("evidence", "low_market_volume", ("review_strategy", "Review liquidity on the home market")),
    "paper_confirmation": ("evidence", "insufficient_paper_evidence", ("wait", "Keep paper trading until its trades confirm the backtest")),
    "held_back": ("evidence", "holdout_pending", ("wait", "Wait for the held-back test")),
    "deflated_sharpe": ("evidence", "dsr_unavailable",
                        ("review_strategy", "Check the confirmation trades and matching paper returns")),
    "engine_fresh": ("evidence", "stale_engine_artifacts", ("wait", "Results predate the current engine — re-validation is queued automatically")),
    "cooldown": ("evidence", "probation_cooldown", ("wait", "Cooling down after a demotion")),
    "capacity": ("contention", "probation_full", ("review_slot", "Probation is full — graduate or demote one first")),
    "live_admission": ("contention", "live_admission", ("review_slot", "Another live strategy holds this coin, or the wallet is full")),
    # Losing paper is a wait, not a verdict: it recovers, or the paper retire
    # sweep archives it once enough trades prove the loss.
    "paper_breakeven": ("evidence", "paper_losing", ("wait", "Paper is below breakeven — it waits until paper recovers or the retire sweep archives it")),
    "edge_covers_costs": ("merit", "edge_below_costs", ("review_strategy", "The backtest's average trade is too thin for costs")),
    "robustness": ("merit", "robustness_failed", ("review_strategy", "Failed required robustness tests for probation")),
    "execution_verified": ("evidence", "execution_unverified", ("run_validation_suite", "Execution settings need fresh validation before live trading")),
    "backtest_trades": ("evidence", "missing_backtest_trades", ("run_backtest", "Re-run its backtest so probation drawdown, streak, and band limits can be measured")),
}

# Paper probation checks whose blocker depends on more than the check key: the
# check's own code (written by probation.entry_check) says which case it is.
_HOLDOUT_BUDGET_WAIT = (
    "evidence", "holdout_budget_exhausted",
    ("wait", "Its strategy type has used this quarter's held-back tests — it waits for the next quarter, best paper record first"),
)
_BACKTEST_TRADE_CASES = {
    "confirmation_unavailable": (
        "evidence", "confirmation_unavailable",
        ("run_validation_suite", "Restore the accepted confirmation trades or revalidate through Gauntlet"),
    ),
    "backtest_rebuilding": (
        "evidence", "backtest_rebuilding",
        ("wait", "Its backtest trades file is missing — Forven is re-running the backtest automatically"),
    ),
    "backtest_rebuild_failed": (
        "evidence", "backtest_rebuild_failed",
        ("run_backtest", "Automatic backtest re-runs did not restore its trades — re-run it on the strategy page or archive it"),
    ),
    "backtest_too_few_trades": (
        "evidence", "backtest_too_few_trades",
        ("run_backtest", "Its backtest makes too few trades to set probation limits"),
    ),
}


def _paper_check_override(check: dict, kind: str, code: str, action: tuple[str, str]) -> tuple[str, str, tuple[str, str]]:
    key = check.get("key")
    check_code = str(check.get("code") or "")
    if key == "coin_volume" and (check_code == "market_volume_unavailable" or check.get("ok") is None):
        return "evidence", "market_volume_unavailable", (
            "retry", "Check public market volume and refresh the probation checks"
        )
    if key == "deflated_sharpe":
        if check_code == "sharpe_reject":
            return "merit", check_code, ("review_strategy", "Review selection bias and the confirmed paper results")
        unavailable = check.get("unavailable_reason")
        if unavailable == "insufficient_forward_returns":
            return "evidence", "dsr_unavailable", ("wait", "Wait for more matching paper trades with varying returns")
        if unavailable in {"insufficient_backtest_returns", "confirmation_unavailable"}:
            return "evidence", "dsr_unavailable", ("run_backtest", "Restore or rerun the confirmation backtest")
    if key == "held_back" and check.get("ok") is False:
        # A spent family quota is not a failed test: older cached checks carry
        # no code, so the message is the fallback.
        if check_code == "holdout_budget_exhausted" or "budget for the" in str(check.get("detail") or ""):
            return _HOLDOUT_BUDGET_WAIT
        if check_code == "holdout_review":
            return "evidence", check_code, _REASON_CODE_ACTIONS[check_code]
        if check_code == "holdout_reject" or "held-back test failed" in str(check.get("detail")).lower():
            return "merit", "holdout_reject", _REASON_CODE_ACTIONS["holdout_reject"]
        return "evidence", check_code or "holdout_unavailable", (
            "review_strategy", "Check held-back test availability before requesting another evaluation"
        )
    if check_code == "unresolved_paper_trades":
        return "evidence", check_code, ("reconcile_trades", "Reconcile incomplete or duplicate paper trades")
    if key == "live_admission" and "unavailable" in str(check.get("detail") or "").lower():
        return "evidence", "live_admission_unavailable", ("review_strategy", "Verify the live account and retry the admission check")
    if key == "backtest_trades" and check_code in _BACKTEST_TRADE_CASES:
        return _BACKTEST_TRADE_CASES[check_code]
    if key == "robustness" and check_code == "robustness_missing":
        return "evidence", "robustness_missing", ("run_validation_suite", "Run its robustness tests before probation")
    if key == "edge_covers_costs":
        if check.get("unmeasured") or "not measured" in str(check.get("detail")):
            return "evidence", "no_metrics_error", ("run_backtest", "Run a backtest to measure average trade costs")
        retire_at = int(check.get("retire_trades") or 0)
        if retire_at > 0:
            # Paper settles a thin backtest edge on its own: enough matching
            # paper trades above the cost floor pass it, and the retire sweep archives
            # it at retire_at trades under. Until then it is a wait.
            need = int(check.get("paper_need") or 0)
            done = int(check.get("paper_trades") or 0)
            floor = check.get("min_cost_coverage")
            requirement = f"{floor:g}× costs" if floor is not None else "the configured cost floor"
            return "evidence", "edge_unproven", (
                "wait",
                f"Backtest edge is thin — paper decides it ({done} matching trades so far; "
                + (f"passes at {need} averaging {requirement}, " if need else "")
                + f"archived at {retire_at} if under)",
            )
    return kind, code, action


_LIVE_STANDING_NOTE = (
    "Holds live allocation on the graduated schedule; the decay kill-switch "
    "or a dethrone recommendation can demote it"
)

# Mirror of brain._SLOT_CONTENTION_MARKERS: slot contention is a capacity
# conflict awaiting a dethrone, not a merit failure — it needs its own badge.
_SLOT_CONTENTION_MARKERS = ("awaiting dethrone", "slot occupied", "duplicate with active strategy")

# reason_code -> (action_key, operator-facing unblock label). Keys reuse the
# readiness checklist's action vocabulary (policy._action_for_check) where one
# exists so the frontend can keep a single action registry.
_REASON_CODE_ACTIONS = {
    "gate_unavailable": ("retry", "Check the service in Diagnostics and refresh this gate"),
    "holdout_reject": ("new_candidate", "Use a new hypothesis. Do not tune against the failed held-back period."),
    "holdout_review": ("review_strategy", "Review the original held-back result. Do not repeat the test for these parameters."),
    "holdout_pending": ("wait", "Check the held-back result after the other requirements pass"),
    "holdout_budget_exhausted": _HOLDOUT_BUDGET_WAIT[2],
    "paper_queue_full": ("wait", "Wait for a paper slot. The queue is ranked by evidence."),
    "gate_contention": ("wait", "Wait for pipeline capacity or a pending slot decision"),
    "awaiting_data_backfill": ("fix_data", "Check backfill progress in Data. The workflow can retry once coverage is ready."),
    "insufficient_evidence": ("review_strategy", "Gather more independent validation data before another run"),
    "no_metrics_error": ("run_backtest", "Run a backtest so the strategy has metrics to judge"),
    "invalid_evidence": ("run_backtest", "Check the stored report and rerun the saved settings if measurements are missing"),
    "invalid_strategy_code": ("review_strategy", "Correct the strategy code and rerun validation"),
    "execution_market_conflict": ("review_strategy", "Review the source, market and saved settings before revalidating"),
    "insufficient_trades": ("review_strategy", "Check the sample length and signal frequency before testing again"),
    "funding_incomplete": ("fix_data", "Backfill funding history in Data and rerun the saved settings"),
    "data_quality_hold": ("fix_data", "Check market coverage and integrity in Data before rerunning the test"),
    "dead_market": ("fix_data", "Check whether this market has current, tradable candles"),
    "no_signal": ("review_strategy", "Review signal conditions and the available history before testing again"),
    "operator_approval_required": ("review_approval", "Ask the operator to review the pending request"),
    "operator_promotion_approval_required": ("review_approval", "Ask the operator to review the pending promotion"),
    "artifacts_pending": ("run_validation_suite", "Run the gauntlet validation suite"),
    "validation_in_flight": ("wait", "Wait — a validation run is in flight; its verdict lands automatically"),
    "stale_validation": ("run_validation_suite", "Re-run validation — it predates the latest optimization"),
    "stale_engine_artifacts": ("wait", "Artifacts predate the current backtest engine — re-validation is queued automatically"),
    "stale_data_artifacts": ("wait", "Artifacts were scored on different data semantics — re-validation is queued automatically"),
    "missing_evidence": ("run_validation_suite", "Run or re-run the missing validation tests until their verdicts persist"),
    "wfa_window_insufficient": ("run_validation_suite", "Re-run walk-forward with a window sized to the strategy's trade cadence"),
    "insufficient_paper_evidence": ("wait", "Keep paper trading — forward evidence is still accumulating"),
    "source_reconciliation_pending": ("wait", "Source reconciliation has not measured this pair yet — it runs on schedule"),
    # Optimization does NOT restore what a blocked DSR is missing. Every way this
    # code blocks (no_backtest_result / no_trades_in_artifact /
    # insufficient_trade_returns) is an absent or compacted per-TRADE return
    # series, and compute_strategy_dsr already falls back to a default trial
    # count when no optimization row exists. The gate's own text asks for a
    # backtest rerun; sending the operator to re-optimize cannot unblock it.
    "optimization_capacity": ("wait", "Wait for optimization capacity. Check the active jobs before submitting more work."),
    "dsr_unavailable": ("run_backtest", "Deflated-Sharpe inputs are missing — re-run the backtest to restore the per-trade returns"),
    "source_divergence_reject": ("fix_data", "Validation data diverges from the venue — backfill/reconcile data, then re-test"),
    "zero_trade": ("review_strategy", "Strategy produces no signals — revise the entry logic or archive it"),
    "duplicate_reject": ("review_slot", "Duplicates an active strategy on the same market — await the dethrone or retarget"),
    "not_found": ("review_strategy", "Strategy record is incomplete — investigate"),
    # Absence, but NOT the "wait" default the other absence codes take: nothing
    # resolves this on its own. The operator has to backtest one real pair.
    "no_symbol_evidence": ("run_backtest", "No market assigned — backtest it on a real trading pair to assign one"),
}
_SLOT_ACTION = ("review_slot", "Slot occupied by an incumbent — resolve the pending dethrone or retarget the market")
_DEFAULT_MERIT_ACTION = ("review_strategy", "Failed a quality gate on merit — revise parameters, re-optimize, or archive")

# Labels for the readiness checklists' actionable keys (policy._action_for_check).
_STEP_ACTION_LABELS = {
    "run_timeframe_sweep": "Run the multi-timeframe backtest sweep",
    "run_validation_suite": "Run the gauntlet validation suite",
    "run_optimization": "Run parameter optimization",
    "apply_best_params": "Apply the best optimization parameters",
    "run_confirmation_backtest": "Run a confirmation backtest on the optimized params",
}


def _parse_ts(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _age_days(value: object, now: datetime) -> float | None:
    ts = _parse_ts(value)
    if ts is None:
        return None
    return round(max(0.0, (now - ts).total_seconds() / 86400.0), 1)


def _action_payload(key: str | None, label: str | None) -> dict | None:
    if not key:
        return None
    return {"key": key, "label": label or key}


def _blocker(reason: str, code: str, kind: str, source: str, action: tuple[str, str] | None, **extra) -> dict:
    payload = {
        "reason": str(reason),
        "code": code,
        "kind": kind,
        "source": source,
        "action": _action_payload(*action) if action else None,
    }
    payload.update({k: v for k, v in extra.items() if v is not None})
    return payload


def _classify_gate_reason(reason: str) -> tuple[str, str, tuple[str, str]]:
    """Map a gate rejection to (code, kind, action) for the explain payload."""
    from forven.policy import classify_rejection_reason

    lowered = str(reason or "").lower()
    if lowered.startswith("promotion gate unavailable"):
        return "gate_unavailable", "evidence", _REASON_CODE_ACTIONS["gate_unavailable"]
    code, kind = classify_rejection_reason(reason)
    if code in {"gate_contention", "paper_queue_full"}:
        return code, "contention", _REASON_CODE_ACTIONS[code]
    if not getattr(reason, "reason_code", None) and any(marker in lowered for marker in _SLOT_CONTENTION_MARKERS):
        return "slot_contention", "contention", _SLOT_ACTION
    action = _REASON_CODE_ACTIONS.get(code)
    if action is None:
        action = _DEFAULT_MERIT_ACTION if kind == "merit" else ("wait", "Waiting on evidence — no operator action required yet")
    return code, kind, action


def _latest_result_times(strategy_id: str) -> dict[str, dict]:
    """Newest backtest/optimization rows that actually MEASURED something.

    A pending, errored, timed-out or restart-killed row still lands in
    backtest_results with a fresh created_at. Taking the newest row outright
    reported "optimized today" while the gate was still reading completed
    evidence from weeks ago — the board would say the strategy had just been
    worked on when nothing had actually run. policy._latest_genuine_result_time
    skips those rows for exactly this reason; is_nonresult_validation_row is the
    shared predicate, so the recency readout and the gate agree on what counts.
    """
    with get_db() as conn:
        return _fleet_latest_result_times(conn, [strategy_id]).get(strategy_id, {})


def _last_rejection(strategy_id: str, stage_changed_at: str | None) -> tuple[dict | None, int]:
    """Latest gate rejection + how many landed during the current stage stay."""
    with get_db() as conn:
        row = conn.execute(
            """SELECT gate, reason_code, reason_text, created_at FROM gate_rejections
               WHERE strategy_id = ?
               ORDER BY datetime(created_at) DESC LIMIT 1""",
            (strategy_id,),
        ).fetchone()
        count = 0
        if stage_changed_at:
            count_row = conn.execute(
                """SELECT COUNT(*) AS c FROM gate_rejections
                   WHERE strategy_id = ? AND datetime(created_at) >= datetime(?)""",
                (strategy_id, stage_changed_at),
            ).fetchone()
            count = int(count_row["c"] or 0) if count_row else 0
    if not row:
        return None, count
    return (
        {
            "gate": row["gate"],
            "reason_code": row["reason_code"],
            "reason_text": row["reason_text"],
            "at": row["created_at"],
        },
        count,
    )


def _pending_approval(strategy_id: str) -> dict | None:
    with get_db() as conn:
        return pending_strategy_approval(conn, strategy_id)


def _last_paper_trade_at(strategy_id: str, since: str | None) -> str | None:
    """Newest paper close that the paper->live gate would actually COUNT.

    The eligibility predicates are not decoration. This value is rendered as the
    strategy's forward-evidence recency, and the operator reads it to decide
    whether a warm-up is progressing or stalled. Counting every closed paper row
    — legacy and manual closes with no pnl_pct, rows without the parity stamp —
    dated the evidence from today while the newest row the gate accepts could be
    weeks older, which reads as "nearly there" on a strategy that has not moved.
    _check_paper_trades and the gate itself both apply pnl_pct IS NOT NULL and
    _PARITY_PNL_FILTER; a recency readout of gate evidence has to agree with the
    gate, so it borrows the same filter rather than restating it.
    """
    from forven.policy import _PARITY_PNL_FILTER

    params: list[object] = [strategy_id, strategy_id]
    where_since = ""
    if since:
        where_since = " AND datetime(closed_at) >= datetime(?)"
        params.append(since)
    with get_db() as conn:
        row = conn.execute(
            "SELECT MAX(datetime(closed_at)) AS last_at FROM trades "
            # COALESCE(strategy_id, strategy) = ?, spelled so each half can use
            # its index instead of scanning every trade for every strategy. The
            # unary plus keeps the planner off the far less selective status index.
            "WHERE (strategy_id = ? OR (strategy_id IS NULL AND strategy = ?)) "
            "AND +status = 'CLOSED' "
            "AND LOWER(COALESCE(execution_type, '')) LIKE 'paper%' "
            "AND pnl_pct IS NOT NULL" + _PARITY_PNL_FILTER + where_since,
            tuple(params),
        ).fetchone()
    return row["last_at"] if row and row["last_at"] else None


def _sqlite_dt_str(value: object) -> str | None:
    """UTC ``YYYY-MM-DD HH:MM:SS`` matching SQLite's ``datetime(...)`` output."""
    ts = _parse_ts(value)
    if ts is None:
        return None
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _chunks(items: list[str], size: int = 400):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _fleet_latest_result_times(conn: sqlite3.Connection, strategy_ids: list[str]) -> dict[str, dict[str, dict]]:
    """Use the same baseline filter for fleet cards, single reports and admission."""
    from forven.policy import is_nonresult_validation_row
    from forven.transition_evidence import VISIBLE_BASELINE_SQL

    out: dict[str, dict[str, dict]] = {}
    if not strategy_ids:
        return out
    for batch in _chunks(strategy_ids, 400):
        marks = ",".join("?" for _ in batch)
        rows = conn.execute(
            f"""SELECT strategy_id, result_id, created_at,
                       LOWER(TRIM(COALESCE(result_type, 'backtest'))) AS rtype,
                       CASE WHEN json_valid(COALESCE(metrics_json, ''))
                            THEN LOWER(TRIM(COALESCE(json_extract(metrics_json, '$.status'), '')))
                            ELSE '' END AS m_status,
                       CASE WHEN json_valid(COALESCE(metrics_json, ''))
                            THEN TRIM(COALESCE(json_extract(metrics_json, '$.error'), ''))
                            ELSE '' END AS m_error,
                       CASE WHEN json_valid(COALESCE(config_json, ''))
                            THEN LOWER(TRIM(COALESCE(json_extract(config_json, '$.status'), '')))
                            ELSE '' END AS c_status,
                       CASE WHEN json_valid(COALESCE(config_json, ''))
                            THEN TRIM(COALESCE(json_extract(config_json, '$.error'), ''))
                            ELSE '' END AS c_error
                FROM backtest_results br
                WHERE strategy_id IN ({marks})
                  AND (({VISIBLE_BASELINE_SQL}) OR (
                    LOWER(TRIM(result_type)) = 'optimization'
                    AND NULLIF(TRIM(deleted_at), '') IS NULL
                    AND NOT EXISTS (SELECT 1 FROM backtest_result_trash t WHERE t.result_id = br.result_id)
                  ))
                ORDER BY strategy_id, julianday(created_at) DESC, created_at DESC, br.rowid DESC""",
            tuple(batch),
        ).fetchall()
        for row in rows:
            sid = str(row["strategy_id"] or "")
            rtype = str(row["rtype"] or "")
            bucket = out.setdefault(sid, {})
            if rtype in bucket:
                continue
            if is_nonresult_validation_row(
                {"status": row["m_status"], "error": row["m_error"]},
                {"status": row["c_status"], "error": row["c_error"]},
            ):
                continue
            bucket[rtype] = {"result_id": row["result_id"], "at": row["created_at"]}
    return out


def _fleet_last_paper_trade_at(
    conn: sqlite3.Connection, since_by_id: dict[str, str | None]
) -> dict[str, str | None]:
    """Bulk version of ``_last_paper_trade_at`` for the fleet explainer."""
    from forven.policy import _PARITY_PNL_FILTER

    out: dict[str, str | None] = {}
    if not since_by_id:
        return out
    norm_since: dict[str, str | None] = {}
    invalid_since: set[str] = set()
    for sid, raw_since in since_by_id.items():
        if not raw_since:
            norm_since[sid] = None
        else:
            parsed = _sqlite_dt_str(raw_since)
            if parsed is None:
                invalid_since.add(sid)
            else:
                norm_since[sid] = parsed
    query_ids = [sid for sid in since_by_id if sid not in invalid_since]
    for batch in _chunks(query_ids, 400):
        marks = ",".join("?" for _ in batch)
        rows = conn.execute(
            "SELECT strategy_id, strategy, datetime(closed_at) AS closed_norm FROM trades "
            f"WHERE (strategy_id IN ({marks}) OR (strategy_id IS NULL AND strategy IN ({marks}))) "
            "AND +status = 'CLOSED' "
            "AND LOWER(COALESCE(execution_type, '')) LIKE 'paper%' "
            "AND pnl_pct IS NOT NULL" + _PARITY_PNL_FILTER + " AND closed_at IS NOT NULL",
            tuple(batch) + tuple(batch),
        ).fetchall()
        for row in rows:
            sid = str(row["strategy_id"] if row["strategy_id"] is not None else (row["strategy"] or ""))
            if sid not in norm_since:
                continue
            closed_norm = row["closed_norm"]
            if not closed_norm:
                continue
            floor = norm_since[sid]
            if floor is not None and closed_norm < floor:
                continue
            prev = out.get(sid)
            if prev is None or closed_norm > prev:
                out[sid] = closed_norm
    return out


def _fleet_pending_approvals(conn: sqlite3.Connection) -> dict[str, dict]:
    """Bulk version of ``_pending_approval``: one indexed read for all strategies."""
    rows = conn.execute(
        """SELECT target_id, id, approval_type, requested_status, reason, created_at
           FROM approvals
           WHERE target_type = 'strategy' AND status IN ('pending_approval','pending')
           ORDER BY datetime(created_at) DESC, id DESC"""
    ).fetchall()
    out: dict[str, dict] = {}
    for row in rows:
        sid = str(row["target_id"] or "")
        if not sid or sid in out:
            continue
        out[sid] = {
            "id": row["id"],
            "approval_type": row["approval_type"],
            "requested_status": row["requested_status"],
            "reason": row["reason"],
            "at": row["created_at"],
        }
    return out


def _fleet_rejections(
    conn: sqlite3.Connection, since_by_id: dict[str, str | None]
) -> dict[str, tuple[dict | None, int]]:
    """Bulk version of ``_last_rejection`` for the fleet explainer."""
    out: dict[str, tuple[dict | None, int]] = {}
    if not since_by_id:
        return out
    norm_since: dict[str, str | None] = {}
    invalid_since: set[str] = set()
    for sid, raw_since in since_by_id.items():
        if not raw_since:
            norm_since[sid] = None
        else:
            parsed = _sqlite_dt_str(raw_since)
            if parsed is None:
                invalid_since.add(sid)
            else:
                norm_since[sid] = parsed
    latest: dict[str, dict] = {}
    counts: dict[str, int] = {}
    for batch in _chunks(list(since_by_id), 400):
        marks = ",".join("?" for _ in batch)
        rows = conn.execute(
            f"""SELECT strategy_id, gate, reason_code, reason_text, created_at,
                       datetime(created_at) AS created_norm
                FROM gate_rejections
                WHERE strategy_id IN ({marks})
                ORDER BY strategy_id, datetime(created_at) DESC""",
            tuple(batch),
        ).fetchall()
        for row in rows:
            sid = str(row["strategy_id"] or "")
            if sid not in latest:
                latest[sid] = {
                    "gate": row["gate"],
                    "reason_code": row["reason_code"],
                    "reason_text": row["reason_text"],
                    "at": row["created_at"],
                }
            if sid in invalid_since:
                continue
            floor = norm_since.get(sid)
            created_norm = row["created_norm"]
            if floor is not None and created_norm and created_norm >= floor:
                counts[sid] = counts.get(sid, 0) + 1
    for sid in since_by_id:
        out[sid] = (latest.get(sid), counts.get(sid, 0))
    return out


def _fleet_prefetch(
    selected: list[tuple[dict, str]], probation_ready: dict | None = None,
) -> dict[str, Any]:
    """Read all per-strategy fleet metadata in a few bulk queries on one connection."""
    from forven.paper_revalidation import state_by_strategy

    all_ids = [str(row.get("id") or "").strip() for row, _ in selected]
    since_by_id = {
        str(row.get("id") or "").strip(): (str(row.get("stage_changed_at") or "").strip() or None)
        for row, _ in selected
    }
    paper_since = {
        str(row.get("id") or "").strip(): (str(row.get("stage_changed_at") or "").strip() or None)
        for row, stage in selected
        # Only legacy reports lack the exact timestamp on their matched sample.
        if stage == "paper" and (probation_ready is None or (
            row["id"] in probation_ready and "last_matched_at" not in probation_ready[row["id"]]
        ))
    }
    with get_db() as conn:
        return {
            "latest_results": _fleet_latest_result_times(conn, all_ids),
            "workflows": current_workflows(conn, [r["id"] for r, stage in selected if stage in PRE_PAPER], details=True),
            "last_paper_trade": _fleet_last_paper_trade_at(conn, paper_since),
            "paper_revalidation": state_by_strategy(conn) if any(stage == "paper" for _, stage in selected) else {},
            "pending_approvals": _fleet_pending_approvals(conn),
            "rejections": _fleet_rejections(conn, since_by_id),
        }


def _readiness_blockers(steps: list[dict], source: str, seen_reasons: set[str]) -> list[dict]:
    """Failed/warning readiness steps as blockers (dedup on reason text)."""
    blockers: list[dict] = []
    for step in steps or []:
        if step.get("status") not in ("failed", "warning"):
            continue
        detail = str(step.get("detail") or step.get("name") or "")
        if detail in seen_reasons:
            continue
        seen_reasons.add(detail)
        from forven.policy import GateRejection

        reason_code = step.get("reason_code") or getattr(step.get("detail"), "reason_code", None)
        code, kind, action = _classify_gate_reason(GateRejection(detail, reason_code=reason_code))
        if step.get("kind") in {"evidence", "merit", "contention"}:
            kind = step["kind"]
            if kind == "evidence" and action == _DEFAULT_MERIT_ACTION:
                action = ("review_strategy", "Check the missing evidence before retrying")
        actionable = step.get("actionable")
        if actionable:
            action = (actionable, _STEP_ACTION_LABELS.get(actionable, actionable))
            # A checklist step with a run-action is evidence GATHERING; when the
            # taxonomy can't classify its prose ("Multi-TF sweep incomplete"),
            # absence-of-evidence is the honest read, not a merit failure.
            if code == "gate_reject" and not reason_code and not step.get("kind"):
                code, kind = "missing_evidence", "evidence"
        blockers.append(
            _blocker(
                detail,
                code,
                kind if step.get("status") == "failed" else "advisory",
                source,
                action,
                step=step.get("name"),
                extra=step.get("extra"),
            )
        )
    return blockers


def _validation_evidence(tests: dict, now: datetime) -> dict:
    """Compact per-test evidence view from the gauntlet status rollup."""
    out: dict[str, dict] = {}
    for key, payload in (tests or {}).items():
        if not isinstance(payload, dict):
            continue
        at = payload.get("completed_at") or payload.get("created_at")
        out[key] = {
            "status": payload.get("status"),
            "verdict": payload.get("verdict"),
            "at": at,
            "age_days": _age_days(at, now),
            "stale": payload.get("stale"),
            "stale_engine": payload.get("stale_engine"),
        }
    return out


def _classify_status(
    stage: str,
    promotable: bool | None,
    blockers: list[dict],
    pending_approval: dict | None,
    in_flight: bool,
) -> str:
    # APPROVAL-FIRST-1: a queued approval outranks every other classification,
    # because it is the only state that is definitionally blocked ON THE
    # OPERATOR. It used to sit below both branches that could hide it:
    #   * stage == live_graduated returned "live", so a dethrone or demotion
    #     approval — the kind that reallocates LIVE capital — showed up as a
    #     healthy live card and the operator had to expand it by hand to find
    #     a decision waiting on them.
    #   * promotable returned "ready", but queueing the approval is exactly
    #     what leaves the strategy in its source stage, so the next dry-run
    #     evaluation still reports promotable=True. The board therefore said
    #     READY — "go press promote" — for a strategy whose promotion was
    #     already queued and waiting on a signature.
    # Both made the summary counts under-report NEEDS YOU, which is the one
    # number this board exists to get right.
    if pending_approval:
        return "awaiting_operator"
    if stage == "live_graduated":
        return "live"
    if stage not in ACTIVE_STAGES:
        return "untestable" if any(b["kind"] == "untestable" for b in blockers) else stage
    if blockers and blockers[0].get("code") == "validation_queued":
        return "queued"
    if blockers and blockers[0].get("code") == "awaiting_collection":
        return "collecting"
    if any(b.get("kind") == "contention" for b in blockers):
        return "slot_contention"
    operational = next((b.get("workflow_status") for b in blockers if b.get("workflow_status") in {
        "blocked_data", "blocked_runtime", "blocked_operator", "cancelled",
    }), None)
    if operational:
        return "awaiting_operator" if operational in {"blocked_operator", "cancelled"} else "waiting_evidence"
    if promotable:
        return "ready"
    if in_flight or any(b.get("code") == "validation_in_flight" for b in blockers):
        return "in_flight"
    # The promotion gate is authoritative for the stuck-vs-failed verdict;
    # readiness-checklist steps are supporting detail and must not flip a
    # warm-up wait into "failed on merit" (their prose classifies loosely).
    gate_blockers = [
        b for b in blockers if str(b.get("source", "")).endswith(("_gate", "_workflow"))
    ]
    hard = [b for b in (gate_blockers or blockers) if b.get("kind") in ("evidence", "merit")]
    if hard and all(b.get("kind") == "evidence" for b in hard):
        return "waiting_evidence"
    if any(b.get("kind") == "merit" for b in hard):
        return "blocked_merit"
    return "waiting_evidence" if blockers else "unknown"


def _probation_ready_cache() -> dict:
    """The probation watchdog's last checks of every paper strategy, by id."""
    try:
        from forven import probation

        entries = probation.current_ready_entries()
    except Exception as exc:  # noqa: BLE001 — the explain view never fails on probation
        log.debug("probation ready list unavailable: %s", exc)
        return {}
    return {str(e.get("strategy_id")): e for e in entries if isinstance(e, dict) and e.get("strategy_id")}


def _probation_entry(strategy_id: str, cache: dict | None) -> dict | None:
    """Probation entry checks: cached for the fleet view, computed for one strategy
    (and for a paper strategy the watchdog has not checked yet)."""
    if cache is not None and strategy_id in cache:
        return cache[strategy_id]
    try:
        from forven import probation

        return probation.entry_check(strategy_id)
    except Exception as exc:  # noqa: BLE001
        log.debug("probation entry check failed for %s: %s", strategy_id, exc)
        return None


def _probation_knobs() -> dict | None:
    """Probation settings, read once for a fleet view instead of once per strategy."""
    try:
        from forven import probation

        return probation.knobs()
    except Exception as exc:  # noqa: BLE001 — each row falls back to its own read
        log.debug("probation settings unavailable: %s", exc)
        return None


def _probation_entry_evidence(report: dict, knobs: dict | None = None) -> dict:
    from forven import probation

    k = knobs if knobs is not None else probation.knobs()
    slow = bool(report.get("slow"))
    confirmation = report.get("confirmation") or {}
    return {
        "eligible": bool(report.get("eligible")),
        "deflated_sharpe": report.get("deflated_sharpe"),
        "coin_volume": report.get("coin_volume"),
        "home_coin": report.get("home_coin"),
        "unresolved_trades": report.get("unresolved_trades"),
        "paper_return_pct": report.get("paper_return_pct"),
        "matched": int(confirmation["matched"]) if confirmation.get("matched") is not None else None,
        "mismatched": int(confirmation.get("mismatched") or 0),
        "need_trades": int(report["need_trades"]) if report.get("need_trades") is not None else int(
            k["slow_confirm_trades"] if slow else k["confirm_trades"]
        ),
        "need_days": int(report["need_days"]) if report.get("need_days") is not None else (
            int(k["slow_confirm_days"]) if slow else 0
        ),
        "paper_days": report.get("paper_days"),
        "slow": slow,
        "failing": [c.get("key") for c in report.get("failing") or []],
        # Which case a failing check is in (held-back quota vs a real fail,
        # backtest rebuilding vs given up), and the paper progress on a thin edge.
        "codes": {c.get("key"): c.get("code") for c in report.get("failing") or [] if c.get("code")},
        "edge_paper": next(
            (
                {
                    "trades": int(c.get("paper_trades") or 0),
                    "need": int(c.get("paper_need") or 0),
                    "retire_at": int(c.get("retire_trades") or 0),
                    "min_cost_coverage": c.get("min_cost_coverage"),
                    "backtest_coverage": c.get("backtest_coverage"),
                    "paper_coverage": c.get("paper_coverage"),
                }
                for c in report.get("failing") or []
                if c.get("key") == "edge_covers_costs" and "paper_trades" in c
            ),
            None,
        ),
        "checked_at": report.get("checked_at"),
    }


def _probation_live(strategy_id: str) -> tuple[dict | None, str | None]:
    """Report the same verified sample and entry restrictions as the live desk."""
    from forven import probation

    with kv_read_scope() as conn:
        entry_block = probation.entry_permission(strategy_id, conn=conn)[0]
    rec = probation.get_record(strategy_id)
    if not rec or not rec.get("in_probation"):
        return None, entry_block
    out = {
        "state": rec["state"],
        "size_pct": rec["size_pct"],
        "size_locked": rec["size_locked"],
        "entered_at": rec["entered_at"],
        "live_trades": None,
        "graduate_trades": None,
    }
    try:
        cfg = probation.config()
        out["graduate_trades"] = int(probation.knobs(cfg)["graduate_trades"])
        record = probation.live_record(strategy_id, rec, cfg)
        out.update({key: record[key] for key in (
            "live_trades", "unresolved_trades", "live_return_pct", "limits_unmeasured",
        )})
        out["graduation"] = probation.graduation_check(strategy_id, rec, cfg, record)
    except Exception as exc:  # keep probation visible even when its measurements fail
        log.debug("probation evidence unavailable for %s: %s", strategy_id, exc)
    return out, entry_block


def _graduation_blockers(view: dict) -> list[dict]:
    graduation = view.get("graduation")
    if not graduation:
        return [_blocker("Graduation checks are unavailable", "probation_unavailable", "evidence",
                         "probation_gate", ("retry", "Refresh the live evidence before reviewing graduation"))]
    blockers = []
    for check in graduation.get("failing") or []:
        key = check.get("key")
        code = "probation_graduation"
        action = ("wait", "Wait for more verified trades at probation size")
        if key == "live_result" and view.get("unresolved_trades"):
            code = "unresolved_live_trades"
            action = ("reconcile_trades", "Reconcile unresolved live trades before reviewing graduation")
        elif key == "no_triggers":
            code = "missing_backtest_trades" if view.get("limits_unmeasured") else "demotion_trigger"
            action = (
                ("run_backtest", "Restore the backtest trade history before reviewing graduation")
                if view.get("limits_unmeasured") else ("review_probation", "Review the triggered loss controls")
            )
        elif key == "breadth":
            code = "breadth_check"
            action = ("review_strategy", "Review the validation results on other coins")
        blockers.append(_blocker(f"{check['label']}: {check['detail']}", code,
                                 "evidence", "probation_gate", action, check=key))
    blockers.sort(key=lambda b: b["action"]["key"] == "wait")
    return blockers


def _current_workflow_blocker(row: dict | None) -> dict | None:
    """Interpret the current step before proposing another run of the same work."""
    if row and row["status"] in {"pending", "running"}:
        step = row.get("current_step_key")
        step_label = str(step or "validation").replace("_", " ")
        if row["collecting"]:
            code = "awaiting_collection"
            reason = f"Validation finished · {step_label}"
            action = "Wait for the scheduler to collect the result"
        elif row["status"] == "pending":
            code = "validation_queued"
            reason = f"Queued for {step_label}"
            action = "Wait for the scheduler to start the next step"
        else:
            code = "validation_in_flight"
            reason = f"Validation in progress · {step_label}"
            action = "Wait for this validation to finish"
        return _blocker(reason, code, "evidence", "gauntlet_workflow", ("wait", action),
                        workflow_status=row["status"], step=step)
    if row is None or row["status"] not in {
        "blocked_data", "blocked_runtime", "blocked_operator", "cancelled", "failed_gate",
    }:
        return None
    status = row["status"]
    try:
        payload = json.loads(row["error_json"] or "{}")
    except (ValueError, TypeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    actions = {
        "blocked_data": ("fix_data", "Restore complete, current market data, then retry the blocked step"),
        "blocked_runtime": ("run_validation_suite", "Resolve the runtime error, then retry the blocked step"),
        "blocked_operator": ("review_strategy", "Review the workflow block before resuming validation"),
        "cancelled": ("review_strategy", "Workflow cancelled — review it before explicitly restarting validation"),
        "failed_gate": _DEFAULT_MERIT_ACTION,
    }
    transition = payload["transition"] if isinstance(payload.get("transition"), dict) else {}
    code = str(payload.get("reason_code") or transition.get("reason_code") or status)
    # Older workflow records kept the gate's evidence code inside a generic
    # transition failure. Prefer that code over the outer transport status.
    if code in {status, "gate_failure", "gate_reject", "overfitting_guardrails"}:
        code = str(transition.get("gate_reason_code") or code)
    if status in {"blocked_data", "blocked_runtime", "failed_gate"} and code in _REASON_CODE_ACTIONS:
        actions[status] = _REASON_CODE_ACTIONS[code]
    blocked_step = row.get("blocking_step_key") or row["current_step_key"]
    reason = str(payload.get("message") or f"Workflow {status} — step: {blocked_step or 'none'}")
    if status in {"blocked_data", "blocked_runtime"} and payload.get("retryable") is False:
        actions[status] = ("review_strategy", "Resolve the missing evidence or configuration before starting a new validation")
        if code == "insufficient_evidence":
            actions[status] = ("review_strategy", "Gather enough independent validation data, then start a new validation")
    kind = "merit" if status == "failed_gate" else "evidence"
    if status == "failed_gate":
        from forven.policy import GateRejection, classify_rejection_reason

        _, kind = classify_rejection_reason(GateRejection(reason, reason_code=code))
        if payload.get("merit") is False:
            kind = "evidence"
        if kind == "evidence":
            actions[status] = _REASON_CODE_ACTIONS.get(
                code, ("review_strategy", "Resolve the missing validation evidence before retrying")
            )
    if code in {"gate_contention", "paper_queue_full"}:
        kind = "contention"
        actions[status] = ("wait", "Wait for pipeline capacity or resolve the pending slot decision")
    from forven.gauntlet.models import REPAIRABLE_VALIDATION_STEPS, normalize_step_key

    observed = payload.get("validation_steps") or transition.get("validation_steps")
    steps = [normalize_step_key(key) for key in observed] if isinstance(observed, list) else []
    steps = [key for key in steps if key in REPAIRABLE_VALIDATION_STEPS]
    reruns = {}
    if isinstance(payload.get("validation_reruns"), dict):
        for key, state in payload["validation_reruns"].items():
            key = normalize_step_key(key)
            if key in REPAIRABLE_VALIDATION_STEPS and state in (
                "scheduled", "held", "exhausted", "unavailable", "changed", "removed",
            ):
                reruns[key] = state
    if reruns and status == "blocked_runtime":
        # Only operator-required work should suggest a manual intervention.
        manual = {key: state for key, state in reruns.items() if state not in {"scheduled", "changed"}}
        if manual:
            detail = ", ".join(f"{key.replace('_', ' ')} ({state})" for key, state in manual.items())
            actions[status] = ("run_validation_suite", f"Review validation for {detail}. Check coverage before retrying.")
        elif "changed" in reruns.values():
            actions[status] = ("wait", "New evidence arrived. Wait for the gate to check it before starting another run.")
        else:
            actions[status] = ("wait", "The affected tests are scheduled. Wait for the workflow to collect their results.")
    if "removed" in reruns.values():
        actions[status] = ("review_strategy", "Review the cancelled or removed validation before retrying this step")
    return _blocker(
        reason, code, kind, "gauntlet_workflow", actions[status], workflow_status=status,
        step=blocked_step, validation_steps=list(dict.fromkeys([*steps, *reruns])),
        validation_reruns=reruns or None,
        retryable=payload.get("retryable") if isinstance(payload.get("retryable"), bool) else None,
    )


def _explain_row(
    row: dict,
    now: datetime,
    probation_ready: dict | None = None,
    probation_knobs: dict | None = None,
    prefetched: dict[str, Any] | None = None,
) -> dict:
    """``probation_ready``: the watchdog's cached probation checks by strategy id
    (fleet view); None computes them now (single-strategy view).
    ``probation_knobs``: the probation settings when the caller already read them.
    ``prefetched``: bulk-loaded fleet metadata so the fleet view does not open
    per-strategy SQLite connections."""
    from forven.policy import (
        GateRejection,
        check_promotion_readiness,
        evaluate_promotion,
    )

    strategy_id = str(row.get("id") or "").strip()
    raw_stage = str(row.get("stage") or "").strip().lower() or str(row.get("status") or "").strip().lower()
    stage = normalize_stage(raw_stage)
    if raw_stage in REFERENCE_STAGES or (stage in PRE_PAPER and str(row.get("owner") or "").strip().lower() == "system"):
        stage = "reference"
    status_reason = str(row.get("status_reason") or "").strip()
    untestable_code = None
    stage_changed_at = str(row.get("stage_changed_at") or "").strip() or None
    next_stage = _NEXT_STAGE.get(stage)
    # Live probation is a record beside live_graduated (forven.probation), shown
    # as its own pipeline stage.
    pipeline_stage = stage

    promotable: bool | None = None
    gate_reason: str | None = None
    deferral: dict[str, Any] = {}
    blockers: list[dict] = []
    seen_reasons: set[str] = set()
    readiness_steps: list[dict] = []
    gauntlet_summary: dict | None = None
    workflow = None
    comparisons: list[dict] = []
    in_flight = False

    evidence: dict[str, Any] = {}
    if prefetched is not None:
        latest = prefetched["latest_results"].get(strategy_id, {})
    else:
        latest = _latest_result_times(strategy_id)
    if "backtest" in latest:
        evidence["last_backtest_id"] = latest["backtest"]["result_id"]
        evidence["last_backtest_at"] = latest["backtest"]["at"]
        evidence["last_backtest_age_days"] = _age_days(latest["backtest"]["at"], now)
    if "optimization" in latest:
        evidence["last_optimization_id"] = latest["optimization"]["result_id"]
        evidence["last_optimization_at"] = latest["optimization"]["at"]
        evidence["last_optimization_age_days"] = _age_days(latest["optimization"]["at"], now)

    if stage not in ACTIVE_STAGES:
        promotable = False
        gate_reason = status_reason or f"{_STAGE_LABELS.get(stage, stage)} strategies are outside the active pipeline"
        if stage == "archived" and is_untestable_reason(status_reason):
            untestable_code = status_reason.split(":", 2)[1].strip().lower() or "unknown"
            if any(token in untestable_code for token in ("history", "coverage", "data", "feed", "stream", "candles")):
                action = ("fix_data", "Check the required market history and feeds before testing a new candidate")
            else:
                action = ("review_strategy", "Correct the testability issue before running a new candidate")
            blockers.append(_blocker(gate_reason, f"untestable:{untestable_code}", "untestable", "stage", action))
        else:
            action = ("review_strategy", "Review the lifecycle history before considering a new candidate")
            if stage == "reference":
                action = ("new_candidate", "Create a strategy from this reference before testing it in the pipeline")
            blockers.append(_blocker(gate_reason, stage, "terminal", "stage", action))
            if stage in {"archived", "rejected"}:
                from forven.policy import holdout_gate_reason

                holdout = holdout_gate_reason(strategy_id, submit=False)
                if holdout and holdout[1] == "holdout_reject":
                    blockers.append(_blocker(holdout[0], holdout[1], "merit", "holdout_gate",
                                             _REASON_CODE_ACTIONS["holdout_reject"]))
                    blockers[0]["action"] = blockers[-1]["action"]

    elif stage == "quick_screen":
        with pipeline_comparisons.capture() as comparisons:
            promotable, reason = evaluate_promotion(
                strategy_id, stage, "gauntlet", record_rejection=False, dry_run=True
            )
        gate_reason = str(reason)
        if promotable and getattr(reason, "reason_code", None) in {"research_testing_mode", "paper_test_mode"}:
            deferral = {"profitability_deferred": True, "gate_reason_code": reason.reason_code,
                        "testing_notice": str(reason)}
        if not promotable:
            code, kind, action = _classify_gate_reason(reason)
            seen_reasons.add(gate_reason)
            blockers.append(_blocker(gate_reason, code, kind, "quick_screen_gate", action))
        else:
            from forven.transition_evidence import has_traded_backtest

            with kv_read_scope() as conn:
                if not has_traded_backtest(conn, strategy_id):
                    promotable = False
                    gate_reason = "Gauntlet entry requires a successful canonical backtest with at least one trade"
                    blockers.append(_blocker(
                        gate_reason, "canonical_backtest_required", "evidence", "quick_screen_gate",
                        ("run_backtest", "Complete the Quick Screen backtest on the registered market and settings"),
                    ))

    elif stage == "gauntlet":
        from forven.gauntlet.status import get_strategy_gauntlet_status

        with pipeline_comparisons.capture() as comparisons:
            status_payload = get_strategy_gauntlet_status(strategy_id)
        if status_payload.get("ok"):
            promotable = bool(status_payload.get("ready_for_paper"))
            gate_reason = status_payload.get("promotion_reason")
            workflow_status = str(status_payload.get("workflow_status") or "")
            in_flight = workflow_status == "running"
            gauntlet_summary = {
                "workflow_status": workflow_status or None,
                "current_step": status_payload.get("current_step"),
                "required_tests": status_payload.get("required_tests"),
                "missing_required": status_payload.get("missing_required"),
                "tests_passed": status_payload.get("tests_passed"),
                "tests_total": status_payload.get("tests_total"),
                "composite_robustness_score": status_payload.get("composite_robustness_score"),
                "min_robustness_score": status_payload.get("min_robustness_score"),
            }
            evidence["validation_tests"] = _validation_evidence(status_payload.get("tests") or {}, now)
            if not promotable and gate_reason:
                reason_code = status_payload.get("promotion_reason_code") or getattr(gate_reason, "reason_code", None)
                steps = status_payload.get("validation_steps") or getattr(gate_reason, "validation_steps", ())
                code, kind, action = _classify_gate_reason(GateRejection(str(gate_reason), reason_code=reason_code))
                seen_reasons.add(str(gate_reason))
                blockers.append(_blocker(str(gate_reason), code, kind, "gauntlet_gate", action,
                                         validation_steps=list(steps)))
        else:
            gate_reason = "Gauntlet status unavailable"
            blockers.append(_blocker(gate_reason, "gate_unavailable", "evidence", "gauntlet_gate",
                                     _REASON_CODE_ACTIONS["gate_unavailable"]))
        # The gauntlet status above already ran this gate; don't run it twice
        # per strategy on every fleet refresh.
        readiness = check_promotion_readiness(strategy_id, include_gate=False)
        readiness_steps = readiness.get("steps") or []
        blockers.extend(_readiness_blockers(readiness_steps, "promotion_readiness", seen_reasons))

    elif stage == "paper":
        # A paper-only replay is separate from the checks for live probation.
        if prefetched is None:
            from forven.paper_revalidation import state_by_strategy

            with get_db() as conn:
                replay = state_by_strategy(conn, strategy_id).get(strategy_id)
        else:
            replay = prefetched.get("paper_revalidation", {}).get(strategy_id)
        if replay:
            evidence["paper_revalidation"] = replay
        # The paper door leads only to reduced-size live probation. No read
        # authorizes a transition or places an order.
        report = _probation_entry(strategy_id, probation_ready)
        failing = (report or {}).get("failing") or []
        if not report or (not report.get("eligible") and not failing):
            gate_reason = "Probation entry checks are unavailable"
            blockers.append(_blocker(gate_reason, "probation_unavailable", "evidence", "probation_gate",
                                     ("retry", "Refresh the checks before considering live probation")))
        else:
            promotable = report.get("eligible") is True and not failing
            for check in failing:
                kind, code, action = _PROBATION_CHECKS.get(
                    check.get("key"), ("evidence", "probation_check", ("review_strategy", "Review this probation check"))
                )
                kind, code, action = _paper_check_override(check, kind, code, action)
                reason = f"{check['label']}: {check['detail']}"
                blockers.append(_blocker(reason, code, kind, "probation_gate", action, check=check.get("key")))
            # An actionable repair comes before passive progress on the same sample.
            blockers.sort(key=lambda b: b["action"]["key"] == "wait")
            gate_reason = "; ".join(b["reason"] for b in blockers) or "Every probation check passes"
            evidence["probation"] = _probation_entry_evidence(report, probation_knobs)
            comparisons = pipeline_comparisons.probation_entry(evidence["probation"])
            last_trade_at = report.get("last_matched_at")
            if "last_matched_at" not in report:
                last_trade_at = (
                    prefetched["last_paper_trade"].get(strategy_id) if prefetched is not None
                    else _last_paper_trade_at(strategy_id, stage_changed_at)
                )
            if last_trade_at:
                evidence["paper"] = {
                    "last_trade_at": last_trade_at,
                    "last_trade_age_days": _age_days(last_trade_at, now),
                }

    elif stage == "live_graduated":
        probation_view, entry_block = _probation_live(strategy_id)
        if entry_block:
            evidence["live_entry_block"] = entry_block
            blockers.append(_blocker(
                entry_block, "live_entries_blocked", "evidence", "probation_gate",
                ("review_probation", "Review live authorization and lifecycle history before taking new entries"),
            ))
            gate_reason = entry_block
        if probation_view is not None:
            pipeline_stage = "probation"
            next_stage = "live_graduated"
            evidence["probation"] = probation_view
            comparisons = pipeline_comparisons.graduation(probation_view)
            blockers.extend(_graduation_blockers(probation_view))
            graduation = probation_view.get("graduation") or {}
            promotable = graduation.get("eligible") is True and not blockers
            gate_reason = "; ".join(b["reason"] for b in blockers) or "Graduation checks pass"

    if stage in PRE_PAPER:
        if prefetched is not None:
            workflow = prefetched["workflows"].get(strategy_id)
        else:
            with get_db() as conn:
                workflow = current_workflows(conn, [strategy_id], details=True).get(strategy_id)
        workflow_blocker = _current_workflow_blocker(workflow)
        if workflow_blocker:
            # Stale or incomplete evidence while a workflow is in progress is
            # not an instruction to launch another job. Keep the checklist as
            # supporting detail, but only surface the current stopping point.
            blockers = [workflow_blocker]
            promotable = False
            gate_reason = workflow_blocker["reason"]
            in_flight = workflow_blocker["workflow_status"] == "running"

    if prefetched is not None:
        raw_approval = prefetched["pending_approvals"].get(strategy_id)
        pending_approval = dict(raw_approval) if raw_approval is not None else None
        raw_rejection, rejections_in_stage = prefetched["rejections"].get(strategy_id, (None, 0))
        last_rejection = dict(raw_rejection) if raw_rejection is not None else None
    else:
        pending_approval = _pending_approval(strategy_id)
        last_rejection, rejections_in_stage = _last_rejection(strategy_id, stage_changed_at)
    if last_rejection:
        last_rejection["age_days"] = _age_days(last_rejection.get("at"), now)

    status = _classify_status(stage, promotable, blockers, pending_approval, in_flight)
    if pipeline_stage == "probation" and status == "live":
        status = "probation"

    next_action = None
    # APPROVAL-FIRST-1: the live_graduated exclusion here suppressed the review
    # action for precisely the approvals that matter most — a dethrone or
    # demotion against a live incumbent. If an approval is queued, the action is
    # to review it, whatever stage the strategy is in.
    if pending_approval:
        next_action = _action_payload(
            "review_approval",
            f"Review pending approval #{pending_approval['id']} ({pending_approval.get('approval_type') or 'approval'})",
        )
    elif status == "ready" and stage == "paper":
        next_action = _action_payload("start_probation", "Review reduced-size live probation and its risks on the strategy page")
    elif pipeline_stage == "probation" and promotable:
        next_action = _action_payload("review_graduation", "Review graduation to full live size and its risks")
    elif status == "ready" and next_stage:
        next_action = _action_payload("promote", f"Ready — promote to {_STAGE_LABELS.get(next_stage, next_stage)}")
    elif blockers:
        next_action = blockers[0].get("action")

    next_transition = None
    if next_stage:
        next_transition = {
            "to_stage": next_stage,
            "label": f"{_STAGE_LABELS.get(pipeline_stage, pipeline_stage)} → {_STAGE_LABELS.get(next_stage, next_stage)}",
            "trigger": _TRANSITION_TRIGGERS.get(pipeline_stage),
        }
    elif stage == "live_graduated":
        next_transition = {"to_stage": None, "label": "Live", "trigger": gate_reason or _LIVE_STANDING_NOTE}

    return {
        "id": strategy_id,
        "display_id": row.get("display_id"),
        "name": row.get("display_name") or row.get("name") or strategy_id,
        "symbol": row.get("symbol"),
        "timeframe": row.get("timeframe"),
        "type": row.get("type"),
        "stage": stage,
        "pipeline_stage": pipeline_stage,
        "lifecycle_status": row.get("status"),
        "workflow": {
            "id": workflow.get("workflow_id"), "status": workflow["status"],
            "current_step": workflow.get("current_step_key"), "collecting": bool(workflow.get("collecting")),
        } if workflow else None,
        "untestable_code": untestable_code,
        "stage_label": _STAGE_LABELS.get(pipeline_stage, pipeline_stage),
        "stage_changed_at": stage_changed_at,
        "days_in_stage": _age_days(stage_changed_at, now),
        "demotion_count": row.get("demotion_count"),
        "status": status,
        "promotable": promotable,
        "gate_reason": gate_reason,
        **deferral,
        "blockers": blockers,
        "next_action": next_action,
        "next_transition": next_transition,
        "evidence": evidence,
        "comparisons": comparisons,
        "readiness_steps": readiness_steps,
        "gauntlet": gauntlet_summary,
        "pending_approval": pending_approval,
        "last_rejection": last_rejection,
        "rejections_in_stage": rejections_in_stage,
    }


_STAGE_RANK = {"quick_screen": 1, "gauntlet": 2, "paper": 3, "live_graduated": 4}


def _data_issues(strategy_id: str) -> dict:
    """Look up source and feed repairs for a single affected strategy, never in a fleet poll."""
    try:
        from forven.dataeng.contracts import strategy_contract

        contract = strategy_contract(strategy_id)
        return {
            "verdict": contract["verdict"],
            "summary": contract["summary"],
            "requirements": [
                item for item in contract["requirements"] if item["status"] in {"missing", "blocked", "warn"}
            ],
        }
    except Exception as exc:
        log.debug("Data readiness unavailable for %s: %s", strategy_id, exc)
        return {
            "verdict": "unavailable",
            "summary": "Check the strategy market and timeframe, then retry data readiness.",
            "requirements": [],
        }


def explain_strategy(strategy_id: str) -> dict:
    """Full pipeline explanation for one strategy."""
    from forven.gauntlet.store import sanitize_non_finite

    clean_id = str(strategy_id or "").strip()
    if not clean_id:
        return {"ok": False, "error": "strategy_id_required", "strategy_id": strategy_id}
    with get_db() as conn:
        row = conn.execute(
            f"SELECT {STRATEGY_COLUMNS} FROM strategies WHERE id = ?", (clean_id,)
        ).fetchone()
    if not row:
        return {"ok": False, "error": "strategy_not_found", "strategy_id": clean_id}
    now = datetime.now(timezone.utc)
    try:
        with kv_read_scope():
            payload = _explain_row(dict(row), now)
        if (payload.get("next_action") or {}).get("key") == "fix_data":
            payload["evidence"]["data_readiness"] = _data_issues(clean_id)
    except Exception as exc:
        log.warning("Pipeline evidence unavailable for %s: %s", clean_id, exc)
        return {"ok": False, "error": "evidence_unavailable", "strategy_id": clean_id,
                "detail": "Check the backend and data sources in Diagnostics, then retry."}
    return sanitize_non_finite({"ok": True, "generated_at": now.isoformat(), "strategy": payload})


def explain_pipeline(stage: str | None = None, limit: int = 200) -> dict:
    """Fleet-wide pipeline explanation for every strategy in an active stage.

    ``stage`` filters to one canonical stage (aliases accepted); default is the
    four tradable stages. Longest-stuck strategies sort first within a stage.
    """
    from forven.gauntlet.store import sanitize_non_finite

    requested: tuple[str, ...] = ACTIVE_STAGES
    stage = str(stage or "").strip().lower()
    if stage:
        requested = ("probation" if stage == "probation" else normalize_stage(stage),)
    try:
        cap = max(1, min(int(limit), 1000))
    except (TypeError, ValueError):
        cap = 200

    with get_db() as conn:
        rows = active_rows(conn, details=True)
    # Preserve the historical live_graduated filter (all live records). The
    # new probation filter selects only those trading at probation size.
    matching = [r for r in rows if r["stage"] in requested or r["pipeline_stage"] in requested]
    selected = [(r, r["stage"]) for r in matching[:cap]]
    now = datetime.now(timezone.utc)
    strategies: list[dict] = []
    errors: list[dict] = []
    with kv_read_scope():
        has_paper = any(stage == "paper" for _, stage in selected)
        probation_ready = _probation_ready_cache() if has_paper else {}
        probation_knobs = _probation_knobs() if has_paper else None
        prefetched = _fleet_prefetch(selected, probation_ready)
        for row, _row_stage in selected:
            try:
                strategies.append(_explain_row(row, now, probation_ready, probation_knobs, prefetched=prefetched))
            except Exception as exc:  # one bad strategy must not blank the fleet view
                log.warning("pipeline explain failed for %s: %s", row.get("id"), exc)
                errors.append({"id": row.get("id"), "error": str(exc)})

    strategies.sort(
        key=lambda s: (
            _STAGE_RANK.get(str(s.get("stage")), 99),
            -(s.get("days_in_stage") or 0.0),
        )
    )

    from forven import live_evidence, paper_door
    from forven.policy import load_pipeline_config

    pipeline_config = load_pipeline_config()
    preset = str(pipeline_config.get("pipeline_preset") or "default")
    # 2026-10 gate plan: which door into paper is in force, the paper pool's
    # occupancy and queue, and the live gate's evidence rule.
    gates: dict[str, Any] = {"paper_door": paper_door.describe(pipeline_config)}
    try:
        from forven.policy import paper_pool_status

        gates["paper_pool"] = paper_pool_status(pipeline_config)
    except Exception as exc:  # noqa: BLE001 — the explain view never fails on the pool
        gates["paper_pool"] = {"error": str(exc)}
    gates["live_gate"] = live_evidence.settings(pipeline_config)

    return sanitize_non_finite(
        {
            "ok": True,
            "generated_at": now.isoformat(),
            "pipeline_preset": preset,
            "gates": gates,
            "stages": list(requested),
            "counts": {
                "total": len(matching),
                "shown": len(strategies),
                "by_stage": dict(Counter(r["stage"] for r in matching)),
                "by_pipeline_stage": dict(Counter(r["pipeline_stage"] for r in matching)),
                "by_status": dict(Counter(r["status"] for r in strategies)),
            },
            "truncated": len(matching) > cap,
            "strategies": strategies,
            "errors": errors,
        }
    )
