"""Queue canonical research work once. Agent-side estimates cannot decide admission."""

import json
import sqlite3
from collections.abc import Callable
from typing import Any

from forven.backtest_dataset_ids import resolve_backtest_dataset
from forven.dataeng.coverage import canonical_market_symbol
from forven.db import agent_task_is_mission, get_db
from forven.gate_report import strategy_gate_report
from forven.gauntlet import store
from forven.gauntlet.settings import build_settings_snapshot

_PENDING = {"queued", "in_flight", "collecting"}


def _request_error(
    row: dict[str, Any], dataset_id: str, parameters: dict | None, trade_mode: str | None,
) -> str | None:
    """The workflow always tests the registered candidate, never a manual override."""
    from forven.strategies.backtest import _default_trade_mode_from_params
    from forven.strategies.base import normalize_trade_mode

    resolved = resolve_backtest_dataset(dataset_id)
    if resolved.error:
        return resolved.error
    symbol = canonical_market_symbol(row["symbol"])
    if not symbol or not row["timeframe"]:
        return "Set this strategy's market and timeframe before requesting a Quick Screen backtest."
    hint = "Run a separate manual backtest to explore other markets, timeframes or settings."
    if canonical_market_symbol(resolved.symbol) != symbol or (resolved.timeframe and resolved.timeframe != row["timeframe"]):
        return f"Quick Screen uses the registered dataset {symbol}-{row['timeframe']}. {hint}"
    try:
        registered = json.loads(row["params"] or "{}")
    except (ValueError, TypeError):
        registered = None
    if not isinstance(registered, dict):
        return "Correct the registered strategy parameters before requesting a Quick Screen backtest."
    if any(key not in registered or registered[key] != value for key, value in (parameters or {}).items()):
        return f"Quick Screen uses the registered strategy parameters. {hint}"
    if trade_mode and normalize_trade_mode(trade_mode) != _default_trade_mode_from_params(registered):
        return f"Quick Screen uses the registered trade mode. {hint}"
    return None


def enqueue_candidate(
    strategy_id: str, *, dataset_id: str | None = None, trade_mode: str | None = None,
    parameters: dict | None = None, session_id: str | None = None,
    on_accept: Callable[[sqlite3.Connection, dict, dict], None] | None = None,
) -> dict[str, Any]:
    """Create or reuse the scheduler's workflow. A local receipt joins the same writer."""
    from forven.agent_context import current_claim, experiment_review_active
    from forven.agents.context import _current_task_display_id_var

    sid = str(strategy_id or "").strip()
    verdict = {
        "strategy_id": sid, "dataset_id": dataset_id, "enqueued": False, "promotion": None,
        "quick_screen": {"pass": None, "reasons": []},
    }
    if experiment_review_active():
        return {**verdict, "ok": False, "error": "The Skeptic cannot enqueue a candidate."}
    with get_db() as conn:
        claim = current_claim.get()
        if (claim and agent_task_is_mission(conn, claim.task_id)) or agent_task_is_mission(
            conn, _current_task_display_id_var.get(),
        ):
            return {**verdict, "ok": False, "error": "A directed comparison cannot enqueue a candidate."}
        row = conn.execute(
            "SELECT stage, symbol, timeframe, params, owner, stage_changed_at FROM strategies WHERE id = ?", (sid,),
        ).fetchone()
    if row is None:
        return {**verdict, "ok": False, "error": "Strategy not found. Check the registered strategy ID."}
    candidate = dict(row)
    report = strategy_gate_report(sid)
    workflow = None
    if report.get("ok") and report["stage"] == "quick_screen" and not report["pending_approval"]:
        dataset = str(dataset_id or "").strip() or f"{candidate['symbol']}-{candidate['timeframe']}"
        verdict["dataset_id"] = dataset
        error = _request_error(candidate, dataset, parameters, trade_mode)
        if error:
            return {**verdict, "ok": False, "error": error, "gate_report": report}
        # Existing work (including holds and cancellations) stays untouched.
        # A fresh request must not create a rerun over a measured rejection.
        if report["status"] in _PENDING or (
            report["status"] in {"ready", "waiting_evidence"} and not report["failed_gates"]
            and all(item["reason_code"] in {"no_metrics_error", "canonical_backtest_required"}
                    for item in report["blockers"])
        ):
            try:
                workflow = store.create_or_get_workflow(
                    strategy_id=sid, created_by="research_agent", settings_snapshot=build_settings_snapshot(),
                    expected_candidate=candidate, session_id=session_id,
                    **({"on_accept": lambda conn, row: on_accept(conn, row, report)} if on_accept else {}),
                )
            except ValueError as exc:
                return {**verdict, "ok": False, "error": str(exc)}
            report = strategy_gate_report(sid)
    status = report.get("status")
    enqueued = bool(workflow and status in _PENDING and report.get("stage") in {"quick_screen", "gauntlet"})
    failures = report.get("failed_gates") or []
    passed = False if failures and report.get("stage") == "quick_screen" else None
    reason = report.get("gate_reason") or report.get("detail") or "Check the current strategy stage."
    action = (report.get("next_action") or {}).get("label")
    if report.get("stage") != "quick_screen" and not enqueued:
        action = "Only a registered Quick Screen candidate can start a new workflow."
    message = " · ".join(filter(None, [reason, action]))
    return {
        **verdict, "ok": report.get("ok") is True, "enqueued": enqueued, "status": status,
        **({"error": message} if not report.get("ok") else {}),
        "message": message, "workflow_id": workflow["id"] if workflow else None,
        "quick_screen": {"pass": passed, "reasons": [item["message"] for item in failures] if passed is False else []},
        "gate_report": report,
    }
