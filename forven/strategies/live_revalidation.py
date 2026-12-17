"""Operator-reviewed execution evidence for an already-admitted live strategy.

This cannot promote a strategy, optimize its parameters or claim a fresh research
verdict. The immutable accepted snapshot survives cleanup of the source report.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from forven import engine_provenance
from forven.strategies.execution_contract import _asset, _object, accepted_execution, contract_error, parameter_identity

_LIVE_STAGES = {"live_graduated", "deployed", "live"}
_OPERATOR_ACTORS = {"api", "ui", "manual", "user"}
_SUCCESS = {"succeeded", "success", "pass", "passed", "done", "completed", "complete"}
_ADMISSION_REQUIRED = "Existing live admission evidence is required. Review the strategy history before new entries."


class ReviewEvidenceError(ValueError):
    """An otherwise matching report needs an actionable explanation in Execution check."""


class FundingEvidenceError(ReviewEvidenceError):
    """The measured costs are incomplete, even if the operator enabled funding."""


class StaleReviewError(ValueError):
    """A review cannot be reused against a different strategy, account or report."""

    def __init__(self) -> None:
        super().__init__("The execution review is missing or out of date. Refresh and review the current evidence again.")


def _latest_live_admission(conn: sqlite3.Connection, strategy_id: str) -> sqlite3.Row | None:
    # A later exit invalidates a previous admission even if an old stage label survived.
    latest = conn.execute(
        "SELECT id, to_state, created_at FROM strategy_events WHERE strategy_id=? "
        "AND from_state<>to_state ORDER BY id DESC LIMIT 1", (strategy_id,),
    ).fetchone()
    return latest if latest and latest["to_state"] in _LIVE_STAGES else None


def accepted_live_baseline(conn: sqlite3.Connection, row: dict[str, Any]) -> dict[str, Any]:
    if row.get("stage") not in _LIVE_STAGES:
        return {}
    admission = _latest_live_admission(conn, str(row["id"]))
    if admission is None:
        return {"verified": False, "reason": _ADMISSION_REQUIRED}
    event = conn.execute(
        "SELECT actor, reason, details_json FROM strategy_events WHERE strategy_id=? AND id>? "
        "AND from_state=to_state AND to_state IN ('live_graduated','deployed','live') "
        "AND CASE WHEN json_valid(details_json) THEN json_extract(details_json,'$.event') END='live_execution_baseline' "
        "ORDER BY id DESC LIMIT 1", (row["id"], admission["id"]),
    ).fetchone()
    if event is None:
        return {}  # Ordinary admission retains its original promotion evidence.
    details = _object(event["details_json"])
    validation = details.get("execution_validation")
    if (
        event["actor"] not in _OPERATOR_ACTORS or not str(event["reason"] or "").strip()
        or type(details.get("live_admission_event_id")) is not int
        or details["live_admission_event_id"] != admission["id"]
        or details.get("research_gates_revalidated") is not False
        or not isinstance(validation, dict) or validation.get("verified") is not True
        or validation.get("scope") != "existing_live_execution"
        or not isinstance(validation.get("result_id"), str) or not validation["result_id"].strip()
        or not isinstance(validation.get("contract"), dict)
    ):
        # Never fall through to an earlier paper approval on a damaged replacement.
        return {"verified": False, "reason": "Live execution baseline is unverified. Review a fresh backtest."}
    return validation


def review_context(conn: sqlite3.Connection, row: dict[str, Any], accepted: dict[str, Any]) -> str:
    """Bind both repair operations to the reviewed settings, proof and current routing.

    No credentials, addresses or account fingerprints leave this function. Only
    the digest is returned. Operator authorization remains an independent check.
    """
    sid = row["id"]
    state = {key: row.get(key) for key in (
        "id", "created_at", "type", "runtime_type", "source_ref", "definition_json", "symbol",
        "timeframe", "stage", "stage_changed_at", "status", "params", "pinned_backtest_id",
    )}
    state["accepted"] = accepted
    state["engine"] = engine_provenance.BACKTEST_ENGINE_VERSION
    state["revision"] = conn.execute(
        "SELECT MAX(id) FROM strategy_events WHERE strategy_id=?", (sid,),
    ).fetchone()[0]
    if row["stage"] in _LIVE_STAGES:
        from forven.api_domains import trading

        state["routing"] = (trading.get_execution_mode(), trading._resolve_exchange_testnet(),
                            trading.current_account_scope())
        probation = conn.execute(
            "SELECT state,size_pct,size_locked,entered_at,demotion_count FROM strategy_probation WHERE strategy_id=?",
            (sid,),
        ).fetchone()
        state["probation"] = dict(probation) if probation else None
    return hashlib.sha256(json.dumps(state, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def backtest_review_id(context: str, result: sqlite3.Row) -> str:
    # Include the whole persisted report. A result ID can be reused by a later write.
    payload = json.dumps([context, dict(result)], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def engine_changed(accepted: dict[str, Any]) -> bool:
    contract = _object(accepted.get("contract"))
    return bool(contract) and contract.get("engine_version") != engine_provenance.BACKTEST_ENGINE_VERSION


def _check_unchanged_settings(accepted: dict[str, Any], contract: dict[str, Any]) -> None:
    """A fresh report cannot replace the economics of the same saved rule."""
    previous = _object(accepted.get("contract"))
    if accepted.get("verified") is not True or not previous:
        return
    # A saved parameter edit is a distinct operator review. The new contract
    # must still match the current row and an engine review must bind the edit.
    params = previous.get("params")
    if not isinstance(params, dict) or previous.get("params_hash") != parameter_identity(
        str(previous.get("runtime_type") or ""), params,
    ):
        raise ReviewEvidenceError("The prior settings are incomplete. Review the original live approval.")
    if previous["params_hash"] != contract["params_hash"]:
        return
    # Compare params by their canonical hash (e.g. ETH and ETH/USDT). Include
    # new contract fields by default so an upgrade cannot hide new defaults.
    keys = (previous.keys() | contract.keys()) - {"engine_version", "params"}
    changed = sorted(key for key in keys if key not in previous or key not in contract
                     or previous[key] != contract[key])
    if changed:
        raise ReviewEvidenceError(
            f"The report changes {', '.join(changed)}. "
            "Use the previously accepted execution settings for the same saved strategy."
        )


def _check_scored_window(
    result: sqlite3.Row, config: dict[str, Any], metrics: dict[str, Any], *, require_dates: bool,
) -> None:
    """Allow a fresh period, but require one coherent period and trade count on the report."""
    from forven.transition_evidence import evidence_timestamp

    measured = metrics.get("out_of_sample", metrics)
    if (not isinstance(measured, dict) or type(measured.get("total_trades")) is not int
            or measured["total_trades"] != metrics["total_trades"]):
        raise ReviewEvidenceError("The scored trades disagree with the report. Review a complete backtest.")
    for key in ("total_return_pct", "max_drawdown_pct", "win_rate", "profit_factor", "sharpe"):
        if key in measured and key in metrics and measured[key] != metrics[key]:
            raise ReviewEvidenceError(f"The scored {key} disagrees with the report. Review a complete backtest.")
    window = metrics.get("scored_window")
    start, end = evidence_timestamp(result["start_date"]), evidence_timestamp(result["end_date"])
    message = "The scored window is missing or inconsistent. Review a dated backtest of the saved settings."
    flat = (window is None and measured is metrics and "start_date" not in metrics and "end_date" not in metrics
            and "in_sample" not in metrics and not config.get("whole_window"))
    if not require_dates and flat and result["start_date"] is None and result["end_date"] is None:
        return  # Original, undated legacy evidence. Never enough for an engine change.
    created = evidence_timestamp(result["created_at"])
    if (not start or not end or not created or not start < end <= created <= datetime.now(timezone.utc)
            or window not in (None, "split", "whole")):
        raise ReviewEvidenceError(message)
    if flat:
        return  # Flat reports carry the full period on the database row only.
    first, last = evidence_timestamp(measured.get("start_date")), evidence_timestamp(measured.get("end_date"))
    if (not first or not last or not start <= first < last == end
            or (window == "whole" and first != start) or (window == "split" and first == start)
            or ("whole_window" in config and config["whole_window"] is not (window == "whole"))
            or ("start_date" in metrics and evidence_timestamp(metrics["start_date"]) != first)
            or ("end_date" in metrics and evidence_timestamp(metrics["end_date"]) != last)):
        raise ReviewEvidenceError(message)
    if "in_sample" in metrics:
        training = metrics["in_sample"]
        if not isinstance(training, dict):
            raise ReviewEvidenceError(message)
        if window == "whole":
            if training.get("total_trades", 0) != 0 or training.get("start_date") or training.get("end_date"):
                raise ReviewEvidenceError(message)
        else:
            stop = evidence_timestamp(training.get("end_date"))
            if evidence_timestamp(training.get("start_date")) != start or not stop or not start <= stop < first:
                raise ReviewEvidenceError(message)


def _check_live_origin(
    conn: sqlite3.Connection, result: sqlite3.Row, config: dict[str, Any], metrics: dict[str, Any],
) -> None:
    """A screen can be stored as a regular backtest. Check its workflow and paper receipts too."""
    for payload in (config, metrics, _object(config.get("execution_contract"))):
        if (payload.get("scope") in ("selection_only", "paper_only")
                or _object(payload.get("execution_validation")).get("scope") in ("selection_only", "paper_only")):
            raise ReviewEvidenceError("Use a live review backtest. This report is for selection or paper only.")
    ids = (result["strategy_id"], result["result_id"])
    try:
        selection = conn.execute(
            """SELECT 1 FROM gauntlet_workflows w JOIN gauntlet_steps s ON s.workflow_id=w.id
               WHERE w.strategy_id=? AND s.step_key IN ('quick_screen','quick_screen_gate','timeframe_sweep',
                   'validation_optimization','apply_optimized_defaults')
                 AND (s.result_id=? OR CASE WHEN json_valid(s.output_json)
                      THEN json_extract(s.output_json,'$.result_id') END=?) LIMIT 1""", (*ids, result["result_id"]),
        ).fetchone()
    except sqlite3.Error as exc:
        raise ReviewEvidenceError("Workflow history is unavailable. Verify the source of the report before review.") from exc
    if selection:
        raise ReviewEvidenceError("This report was used for selection. Review a separate backtest of the saved rule.")
    if conn.execute(
        """SELECT 1 FROM strategy_events WHERE strategy_id=? AND CASE WHEN json_valid(details_json) THEN
             json_extract(details_json,'$.execution_validation.scope')='paper_only'
             AND json_extract(details_json,'$.execution_validation.result_id')=? END LIMIT 1""", ids,
    ).fetchone():
        raise ReviewEvidenceError("This report was approved for paper only. Review a separate execution backtest.")


def validated_live_contract(
    conn: sqlite3.Connection, row: dict[str, Any], result: sqlite3.Row, *,
    admission: sqlite3.Row, accepted: dict[str, Any],
) -> dict[str, Any]:
    """Shared by candidate discovery and the locked operator write. Paper replay has its own checks."""
    fresh = engine_changed(accepted)
    contract = validated_contract(row, result, admission=admission, require_fresh=fresh)
    config, metrics = _object(result["config_json"]), _object(result["metrics_json"])
    _check_live_origin(conn, result, config, metrics)
    _check_scored_window(result, config, metrics, require_dates=fresh)
    # parameter_identity drops this injected context field to allow ETH and
    # ETH/USDT. The actual asset in either parameter snapshot must still agree.
    for params in (contract["params"], config.get("params", {})):
        if not isinstance(params, dict) or (params.get("_asset") and _asset(params["_asset"]) != contract["asset"]):
            raise ReviewEvidenceError("The parameter asset disagrees with the live market. Review the saved rule.")
    for key in ("leverage", "fee_bps", "slippage_bps", "initial_capital", "trade_mode", "include_funding",
                "regime_gate", "warmup"):
        if any(p[key] != contract[key] for p in (config, metrics) if key in p):
            raise ReviewEvidenceError(f"The report disagrees with its execution settings for {key}. Review a new report.")
    # The direct write route can also receive another report after a successful
    # review. Don't let it swap settings on a healthy binding behind the panel.
    if fresh or contract_error(row, _object(accepted.get("contract"))) is None:
        _check_unchanged_settings(accepted, contract)
    return contract


def validated_contract(
    row: dict[str, Any], result: sqlite3.Row, *, admission: sqlite3.Row, require_fresh: bool,
) -> dict[str, Any]:
    """Validate a visible baseline selected for this strategy in the same transaction."""
    from forven.data_provenance import is_stale_data_artifact
    from forven.transition_evidence import evidence_timestamp, result_object

    config, metrics = result_object(result["config_json"]), result_object(result["metrics_json"])
    if config is None or metrics is None:
        raise ValueError("The backtest is unreadable. Run a new backtest of the saved settings.")
    for payload in (config, metrics):
        if payload.get("error") or ("status" in payload and str(payload["status"]).strip().lower() not in _SUCCESS):
            raise ValueError("The backtest must have completed successfully. Run a new backtest.")
    count = metrics.get("total_trades")
    if type(count) is not int or count < 1:
        raise ValueError("The backtest must contain actual completed trades")
    contract = _object(config.get("execution_contract"))
    error = contract_error(row, contract)
    if error:
        raise ValueError(error)
    if require_fresh:
        created = evidence_timestamp(result["created_at"])
        admitted = evidence_timestamp(admission["created_at"])
        if not created or not admitted or created < admitted:
            raise ValueError("Run a fresh backtest of the saved settings for this live admission.")
    current = engine_provenance.BACKTEST_ENGINE_VERSION
    if config.get("engine_version") != current or metrics.get("engine_version", current) != current:
        raise ValueError("The backtest engine changed. Run a fresh backtest of the saved settings.")
    symbol, timeframe = result["symbol"], result["timeframe"]
    market = str(row.get("symbol") or row.get("asset") or "").strip().upper()
    if (
        _asset(symbol) != contract["asset"] or timeframe != contract["timeframe"]
        or ("/" in market and "/" in symbol and market != symbol.upper())
        or any(config.get(key, row["id"]) != row["id"] for key in ("strategy_id", "lifecycle_strategy_id"))
        or _asset(config.get("symbol", symbol)) != contract["asset"]
        or config.get("timeframe", timeframe) != timeframe
    ):
        raise ValueError("The report belongs to a different strategy, market or timeframe. Run a fresh backtest.")
    if is_stale_data_artifact(config, symbol, timeframe):
        raise ValueError("The data streams changed. Run a fresh backtest with current data.")
    if any(payload.get("execution_identity", contract["execution_identity"]) != contract["execution_identity"]
           for payload in (config, metrics)) or metrics.get("execution_contract", contract) != contract:
        raise ValueError("The recorded execution identities disagree. Run a fresh backtest.")
    if "params" in config and (not isinstance(config["params"], dict) or
                               parameter_identity(contract["runtime_type"], config["params"]) != contract["params_hash"]):
        raise ValueError("The backtest parameters disagree with the execution evidence. Run a fresh backtest.")
    if contract["include_funding"]:
        # Funding is charged for held bars. Whole-window coverage is useful
        # context but cannot stand in for actual charges on these trades.
        measured = metrics.get("out_of_sample", metrics)
        if (not isinstance(measured, dict)
                or any(proof.get("funding_applied") is not True or proof.get("funding_complete") is not True
                       for proof in (metrics, measured))):
            raise FundingEvidenceError(
                "Funding costs are incomplete. Backfill funding history in Data and rerun the saved settings."
            )
    return contract


def accept_live_execution_baseline(
    strategy_id: str, result_id: str, *, actor: str, reason: str, review_id: str | None = None,
) -> dict[str, Any]:
    """Bind a completed backtest to the unchanged, existing live configuration."""
    from forven.db import _now, get_db
    from forven.strategies.identity import execution_identity_error
    from forven.transition_evidence import VISIBLE_BASELINE_SQL

    if actor not in _OPERATOR_ACTORS or not reason.strip():
        raise ValueError("An operator and a reason are required for live execution revalidation")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        found = conn.execute("SELECT * FROM strategies WHERE id=?", (strategy_id,)).fetchone()
        if found is None or found["stage"] not in _LIVE_STAGES:
            raise ValueError("Execution revalidation requires an already-live strategy")
        row = dict(found)
        admission = _latest_live_admission(conn, strategy_id)
        if admission is None:
            raise ValueError(_ADMISSION_REQUIRED)
        result = conn.execute(
            f"SELECT br.* FROM backtest_results br WHERE br.result_id=? AND br.strategy_id=? AND {VISIBLE_BASELINE_SQL}",
            (result_id, strategy_id),
        ).fetchone()
        if result is None:
            if review_id is not None:
                raise StaleReviewError()
            raise ValueError("A completed backtest for this strategy is required. Use its saved settings.")
        previous = accepted_live_baseline(conn, row)
        current = previous or accepted_execution(conn, strategy_id)
        require_fresh = engine_changed(current)
        if review_id is not None and review_id != backtest_review_id(review_context(conn, row, current), result):
            raise StaleReviewError()
        contract = validated_live_contract(conn, row, result, admission=admission, accepted=current)
        if require_fresh and review_id is None:
            raise StaleReviewError()
        error = execution_identity_error(row, str(row.get("runtime_type") or row.get("type") or ""))
        if error:
            raise ValueError(error)
        accepted = {"verified": True, "result_id": result_id, "contract": contract,
                    "reason": None, "scope": "existing_live_execution"}
        if previous == accepted:
            return accepted
        details = {"event": "live_execution_baseline", "live_admission_event_id": admission["id"],
                   "execution_validation": accepted, "research_gates_revalidated": False}
        conn.execute(
            "INSERT INTO strategy_events (strategy_id,from_state,to_state,actor,reason,details_json,created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (strategy_id, row["stage"], row["stage"], actor, reason.strip(), json.dumps(details), _now()),
        )
        return accepted
