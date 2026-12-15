"""Operator-reviewed execution evidence for an already-admitted live strategy.

This cannot promote a strategy, optimize its parameters or claim a fresh research
verdict. The immutable accepted snapshot survives cleanup of the source report.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from forven import engine_provenance
from forven.strategies.execution_contract import _asset, _object, accepted_execution, contract_error, parameter_identity

_LIVE_STAGES = {"live_graduated", "deployed", "live"}
_OPERATOR_ACTORS = {"api", "ui", "manual", "user"}
_SUCCESS = {"succeeded", "success", "pass", "passed", "done", "completed", "complete"}
_ADMISSION_REQUIRED = "Existing live admission evidence is required. Review the strategy history before new entries."


class FundingEvidenceError(ValueError):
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
        contract = validated_contract(row, result, admission=admission, require_fresh=require_fresh)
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
