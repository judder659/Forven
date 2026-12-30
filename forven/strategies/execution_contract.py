"""Bind forward execution to the confirmation actually accepted at promotion."""

from __future__ import annotations

import hashlib
import importlib
import json
import math
import sqlite3
from contextlib import nullcontext
from typing import Any

CONTRACT_VERSION = 2
EXECUTION_RUNTIME_REVISION = "2026-09-08-sizing-parity-v2"
EXECUTION_WARMUP = 210


def _object(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _asset(value: Any) -> str:
    return str(value or "").upper().split("/")[0].split(":")[0]


def parameter_identity(runtime_type: str, params: dict[str, Any]) -> str:
    strategy_params = importlib.import_module("forven.strategies.params")
    canonicalize_params, resolve_strategy_family = strategy_params.canonicalize_params, strategy_params.resolve_strategy_family

    canonical = canonicalize_params(resolve_strategy_family(runtime_type), dict(params)).params
    # Asset is compared separately. Historical API and registry callers used
    # BTC and BTC/USDT respectively for this injected context field.
    canonical.pop("_asset", None)
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def make_contract(
    *, runtime_type: str, asset: str, timeframe: str, params: dict[str, Any],
    identity: dict[str, Any], leverage: float, fee_bps: float, slippage_bps: float,
    initial_capital: float, execution_controls: dict[str, Any] | None,
    trade_mode: str, regime_gate: bool, include_funding: bool, warmup: int,
) -> dict[str, Any]:
    BACKTEST_ENGINE_VERSION = importlib.import_module("forven.engine_provenance").BACKTEST_ENGINE_VERSION

    return {
        "version": CONTRACT_VERSION, "engine_version": BACKTEST_ENGINE_VERSION,
        "execution_model": "shared_kernel",
        "runtime_type": runtime_type, "asset": _asset(asset), "timeframe": timeframe,
        "params": dict(params), "params_hash": parameter_identity(runtime_type, params),
        "execution_identity": dict(identity), "leverage": leverage,
        "fee_bps": fee_bps, "slippage_bps": slippage_bps,
        "initial_capital": initial_capital, "execution_controls": execution_controls,
        "trade_mode": trade_mode, "regime_gate": regime_gate,
        "include_funding": include_funding, "warmup": warmup,
    }


def contract_error(row: dict[str, Any], contract: dict[str, Any]) -> str | None:
    BACKTEST_ENGINE_VERSION = importlib.import_module("forven.engine_provenance").BACKTEST_ENGINE_VERSION

    prefix = "Execution differs from its promotion backtest: "
    if contract.get("version") != CONTRACT_VERSION:
        return prefix + "missing resolved execution settings; revalidation required"
    if contract.get("engine_version") != BACKTEST_ENGINE_VERSION:
        from forven.portfolio.evidence import EngineMismatch

        return EngineMismatch(prefix + "engine changed; revalidation required")
    return _settings_error(row, contract)


def _settings_error(row: dict[str, Any], contract: dict[str, Any]) -> str | None:
    """Validate the actual execution inputs independently of the engine comparison."""
    source_identity = importlib.import_module("forven.strategies.identity").source_identity
    prefix = "Execution differs from its promotion backtest: "
    if contract.get("execution_model") != "shared_kernel":
        return prefix + "backtest sizing was not produced by the shared execution kernel"
    try:
        for key in ("leverage", "initial_capital", "fee_bps", "slippage_bps", "warmup"):
            value = contract[key]
            if (isinstance(value, bool) or not math.isfinite(float(value)) or float(value) < 0
                    or (key not in {"fee_bps", "slippage_bps"} and float(value) == 0)):
                raise ValueError(key)
        if not isinstance(contract["include_funding"], bool) or not isinstance(contract["regime_gate"], bool):
            raise ValueError("flags")
        if contract["trade_mode"] not in {"long_only", "short_only", "both"}:
            raise ValueError("trade_mode")
        if parameter_identity(contract["runtime_type"], contract["params"]) != contract["params_hash"]:
            raise ValueError("snapshot parameters")
    except (KeyError, TypeError, ValueError):
        return prefix + "incomplete or invalid execution settings; revalidation required"
    runtime = str(row.get("runtime_type") or row.get("type") or "")
    params = _object(row.get("params"))
    timeframe = str(row.get("timeframe") or "1h")
    if runtime != contract.get("runtime_type"):
        return prefix + "runtime changed; revalidation required"
    if _asset(row.get("symbol") or row.get("asset")) != contract.get("asset"):
        return prefix + "market changed; revalidation required"
    if timeframe != contract.get("timeframe") or any(
        params.get(key) and str(params[key]) != timeframe for key in ("timeframe", "_timeframe")
    ):
        return prefix + "timeframe changed or conflicts with parameters; revalidation required"
    if params.get("_asset") and _asset(params["_asset"]) != contract.get("asset"):
        return prefix + "parameter asset conflicts with the market; revalidation required"
    if parameter_identity(runtime, params) != contract.get("params_hash"):
        return prefix + "parameters changed; revalidation required"
    identity = contract.get("execution_identity")
    if not identity or source_identity(runtime) != identity:
        return prefix + "source identity is missing or changed; revalidation required"
    return None


_LIVE_STAGES = ("live_graduated", "deployed", "live")
_OPERATOR_ACTORS = {"api", "ui", "manual", "user"}


def accepted_execution(
    conn: sqlite3.Connection, strategy_id: str, *, include_paper_recheck: bool = False,
) -> dict[str, Any]:
    """Read the last actual paper promotion, never an arbitrary later backtest.

    A demotion from live to paper binds no new confirmation, and a legacy live book
    often has none in its latest workflow, so the demotion event records unverified
    evidence and blocked every paper entry (S03402, S06151, S06325 on 2026-10-21).
    Moving back to paper lowers risk, so it keeps the evidence the book was running
    on: the operator-accepted live baseline, else the paper promotion before it.
    ``contract_error`` still compares that evidence with the current configuration.
    """
    events = conn.execute(
        "SELECT id, from_state, to_state, actor, details_json FROM strategy_events WHERE strategy_id=? "
        "AND ((to_state='paper' AND (from_state<>to_state OR (? AND actor='paper_engine_revalidation'))) "
        f"OR (from_state=to_state AND to_state IN {_LIVE_STAGES!r})) ORDER BY id DESC",
        (strategy_id, include_paper_recheck),
    )
    demotion: dict[str, Any] | None = None
    paper_recheck: dict[str, Any] | None = None
    for event in events:
        details = _object(event["details_json"])
        validation = _object(details.get("execution_validation"))
        if event["to_state"] != "paper":
            if (include_paper_recheck and demotion is not None and details.get("event") == "live_execution_baseline"
                    and event["actor"] in _OPERATOR_ACTORS and validation.get("verified") is True):
                return validation
            continue
        if event["from_state"] == "paper":
            if paper_recheck is None and demotion is None and details.get("event") == "paper_engine_revalidation":
                paper_recheck = details
            continue
        if validation.get("verified") is True:
            if (paper_recheck and paper_recheck.get("admission_id") == event["id"]
                    and paper_recheck.get("original_result_id") == validation.get("result_id")):
                refreshed = _object(paper_recheck.get("execution_validation"))
                if (refreshed.get("verified") is True and refreshed.get("scope") == "paper_only"
                        and conn.execute(
                            "SELECT 1 FROM strategies WHERE id=? AND stage IN ('paper','paper_trading') "
                            "AND stage_changed_at IS ?", (strategy_id, paper_recheck.get("stage_changed_at")),
                        ).fetchone()):
                    return refreshed
            return validation
        if event["from_state"] not in _LIVE_STAGES:
            return demotion if demotion is not None else validation
        if demotion is None:
            demotion = validation
    return demotion or {}


def paper_initial_capital(conn: sqlite3.Connection, strategy_id: str) -> float:
    """Preserve the accepted paper book's starting capital, including after drift.

    Legacy books retain their original $10k base. This does not verify admission
    or relabel historical promotion evidence as current.
    """
    try:
        accepted = accepted_execution(conn, strategy_id, include_paper_recheck=True)
    except sqlite3.OperationalError:
        # Minimal compatibility schemas (migration probes and old paper books)
        # do not have strategy_events yet; they retain the legacy sandbox floor.
        accepted = {}
    contract = _object(accepted.get("contract"))
    if accepted.get("verified") is not True or "initial_capital" not in contract:
        return 10000.0
    capital = float(contract["initial_capital"])
    if not math.isfinite(capital) or capital <= 0:
        raise ValueError("Invalid accepted paper capital")
    return capital


def capture_confirmation(conn: sqlite3.Connection, row: dict[str, Any]) -> dict[str, Any]:
    """Snapshot the current workflow's confirmation inside the promotion commit."""
    from forven.scored_artifacts import acceptance
    from forven.transition_evidence import confirmation_metrics, workflow_confirmation

    result = workflow_confirmation(conn, row["id"])
    if result is None or confirmation_metrics(result) is None:
        return {"verified": False, "reason": "No workflow confirmation is bound to this promotion"}
    config = _object(result["config_json"])
    contract = _object(config.get("execution_contract"))
    error = contract_error(row, contract)
    return {"result_id": result["result_id"], "contract": contract,
            "verified": error is None, "reason": error, **acceptance(config)}


def accepted_for_stage(conn: sqlite3.Connection, row: dict[str, Any]) -> dict[str, Any]:
    """Use the same admission and any operator-reviewed replacement for every reader."""
    accepted = accepted_execution(
        conn, str(row["id"]), include_paper_recheck=row.get("stage") in {"paper", "paper_trading"},
    )
    if row.get("stage") in _LIVE_STAGES:
        accepted_live_baseline = importlib.import_module("forven.strategies.live_revalidation").accepted_live_baseline
        accepted = accepted_live_baseline(conn, row) or accepted
    return accepted


def execution_binding(
    row: dict[str, Any], *, read_conn: sqlite3.Connection | None = None,
) -> tuple[dict[str, Any], str | None]:
    """An execution or promotion caller must never receive a stale contract."""
    current, error, _ = scanner_execution_bindings(row, read_conn=read_conn, include_exit_settings=False)
    return current, error


def _prior_exit_settings(row: dict[str, Any], accepted: dict, contract: dict) -> dict:
    """Only the last verified settings of this exact strategy can guide an existing exit."""
    from forven.engine_provenance import BACKTEST_ENGINE_VERSION
    from forven.strategies.sizing import HONORED_EXECUTION_CONTROL_FIELDS, normalize_execution_controls

    old = contract.get("engine_version")
    result_id = accepted.get("result_id")
    if (row.get("stage") not in (*_LIVE_STAGES, "paper", "paper_trading")
            or (accepted.get("scope") == "paper_only" and row.get("stage") in _LIVE_STAGES)
            or not isinstance(result_id, str) or not result_id.strip()
            or type(old) is not int or not 0 < old < BACKTEST_ENGINE_VERSION
            or contract.get("version") != CONTRACT_VERSION or not isinstance(contract.get("params"), dict)
            or type(contract.get("warmup")) is not int):
        return {}
    try:
        # parameter_identity deliberately canonicalizes away the injected
        # asset. A damaged snapshot still must not run another market's rule.
        params = contract["params"]
        if params.get("_asset") and _asset(params["_asset"]) != contract.get("asset"):
            return {}
        # Normalization normally substitutes defaults for invalid controls.
        # Never substitute them when restoring an older position's settings.
        controls = contract["execution_controls"]
        if controls is not None:
            normalized = normalize_execution_controls(controls)
            if not normalized or any(
                k not in HONORED_EXECUTION_CONTROL_FIELDS or isinstance(v, bool) or normalized[k] != v
                for k, v in controls.items()
            ):
                return {}
        if _settings_error(row, contract):
            return {}
    except (KeyError, TypeError, ValueError, OverflowError):
        return {}
    return contract


def scanner_execution_bindings(
    row: dict[str, Any], *, read_conn: sqlite3.Connection | None, include_exit_settings: bool,
) -> tuple[dict[str, Any], str | None, dict[str, Any]]:
    """Read entry authority and separate exit-only settings from one admission snapshot."""
    get_db = importlib.import_module("forven.db").get_db

    try:
        # The scanner can reuse its reader without caching evidence. Dispatch
        # still opens a fresh connection to check for intervening changes.
        with (nullcontext(read_conn) if read_conn is not None else get_db()) as conn:
            accepted = accepted_for_stage(conn, row)
    except sqlite3.Error:
        return {}, "Promotion execution evidence is temporarily unavailable; new entries are blocked", {}
    contract = _object(accepted.get("contract"))
    if accepted.get("verified") is not True:
        if row.get("stage") in {"live_graduated", "deployed", "live"}:
            return {}, "Live execution settings are unverified; validate the existing live configuration before new entries", {}
        return {}, "Promotion execution settings are unverified; fresh gauntlet validation is required before new entries", {}
    error = contract_error(row, contract)
    if error is not None:
        return {}, error, _prior_exit_settings(row, accepted, contract) if include_exit_settings else {}
    binding = {**contract, "result_id": accepted.get("result_id")}
    if accepted.get("scope") == "paper_only":
        binding["paper_only"] = True
    return binding, None, {}


def current_execution_error(strategy_id: str, expected_result_id: str | None) -> str | None:
    """Recheck at entry dispatch; the scan's snapshot may predate an operator edit."""
    get_db = importlib.import_module("forven.db").get_db

    try:
        with get_db() as conn:
            row = conn.execute("SELECT * FROM strategies WHERE id=?", (strategy_id,)).fetchone()
        if row is None or row["stage"] not in {"paper", "paper_trading", "live_graduated", "deployed", "live"}:
            return "Strategy is no longer in an executable stage"
        contract, error = execution_binding(dict(row))
        if error:
            return error
        if contract.get("result_id") != expected_result_id:
            return "Promotion evidence changed during the scan; refresh execution before a new entry"
        return None
    except (sqlite3.Error, ValueError, TypeError):
        return "Current execution configuration could not be verified; new entries are blocked"
