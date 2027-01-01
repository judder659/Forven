"""Why a paper or live strategy can or cannot open new entries, and the guarded fixes.

It reads the same evidence the scanner does (``execution_contract.execution_binding``)
and offers only repairs that already exist as guarded operations:

- Live: accept a completed backtest of the CURRENT configuration as the live
  execution baseline (``live_revalidation.accept_live_execution_baseline``). That
  records operator acceptance of execution evidence for an already-admitted live
  book; it does not re-run research gates and cannot promote anything.
- Paper or live: restore the parameters the accepted evidence was validated with,
  when that alone clears the mismatch.
- Paper engine rechecks can refresh paper-only evidence for an existing promotion.
  They cannot authorize live execution or replace missing promotion evidence.
"""

from __future__ import annotations

import importlib
import json
import sqlite3
from typing import Any

from forven import engine_provenance
from forven.strategies import live_revalidation
from forven.strategies.live_revalidation import StaleReviewError

EXECUTING_STAGES = {"paper", "paper_trading", "live_graduated", "deployed", "live"}
LIVE_STAGES = {"live_graduated", "deployed", "live"}
# Recent backtests considered as live evidence; older runs rarely match a current edit.
CANDIDATE_SCAN_LIMIT = 40
CANDIDATE_LIMIT = 8


def _object(value: Any) -> dict[str, Any]:
    return importlib.import_module("forven.strategies.execution_contract")._object(value)


def _num(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number == number and number not in (float("inf"), float("-inf")) else None


def _canonical(runtime_type: str, params: dict[str, Any]) -> dict[str, Any]:
    """The parameters as the contract hash sees them (see ``parameter_identity``)."""
    strategy_params = importlib.import_module("forven.strategies.params")
    canonical = strategy_params.canonicalize_params(
        strategy_params.resolve_strategy_family(runtime_type), dict(params),
    ).params
    canonical.pop("_asset", None)
    return canonical


def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(value, dict) and value:
        flat: dict[str, Any] = {}
        for key in sorted(value):
            flat.update(_flatten(value[key], f"{prefix}.{key}" if prefix else str(key)))
        return flat
    return {prefix: value} if prefix else {}


def param_changes(runtime_type: str, validated: dict[str, Any], current: dict[str, Any]) -> list[dict[str, Any]]:
    """Every canonical parameter that differs between the validated and current sets."""
    before = _flatten(_canonical(runtime_type, validated))
    after = _flatten(_canonical(runtime_type, current))
    changes = []
    for key in sorted(set(before) | set(after)):
        old, new = before.get(key), after.get(key)
        if key in before and key in after and old == new:
            continue
        changes.append({
            "key": key,
            "validated": old,
            "current": new,
            "kind": "added" if key not in before else "removed" if key not in after else "changed",
        })
    return changes


def _kind(error: str | None, accepted_verified: bool, runtime_type: str = "") -> str:
    if error is None:
        return "ok"
    text = error.lower()
    if not accepted_verified or "unverified" in text:
        return "unverified"
    if "source identity" in text and runtime_type:
        # An empty identity means the code is not loaded (right after a restart the
        # registry is still importing strategies), not that it changed.
        identity = importlib.import_module("forven.strategies.identity")
        if not identity.source_identity(runtime_type):
            return "source_unavailable"
    for needle, kind in (
        ("parameters changed", "params_changed"),
        ("engine changed", "engine_changed"),
        ("source identity", "source_changed"),
        ("temporarily unavailable", "unavailable"),
    ):
        if needle in text:
            return kind
    if any(word in text for word in ("timeframe", "market", "runtime", "asset")):
        return "config_changed"
    return "other"


def _accepted_evidence(conn: Any, row: dict[str, Any]) -> dict[str, Any]:
    """The evidence execution_binding compares against, read the same way."""
    contract_module = importlib.import_module("forven.strategies.execution_contract")
    accepted = contract_module.accepted_execution(
        conn, str(row["id"]), include_paper_recheck=row.get("stage") in {"paper", "paper_trading"},
    )
    if row.get("stage") in LIVE_STAGES:
        accepted = live_revalidation.accepted_live_baseline(conn, row) or accepted
    return accepted


def _backtest_summary(result: Any, contract: dict[str, Any]) -> dict[str, Any]:
    metrics = _object(result["metrics_json"])
    measured = _object(metrics.get("out_of_sample")) or metrics
    start, end = measured.get("start_date"), measured.get("end_date")
    window = metrics.get("scored_window")
    coverage = _num(metrics.get("funding_coverage_pct"))
    return {
        "result_id": result["result_id"],
        "created_at": result["created_at"],
        "start_date": result["start_date"],
        "end_date": result["end_date"],
        "evaluation_start": start if isinstance(start, str) and start.strip() else None,
        "evaluation_end": end if isinstance(end, str) and end.strip() else None,
        "scored_window": window if window in ("split", "whole") else None,
        "funding_complete": metrics.get("funding_complete") if contract["include_funding"] else None,
        "funding_coverage_pct": coverage if coverage is not None and 0 <= coverage <= 100 else None,
        "trades": int(_num(metrics.get("total_trades")) or 0),
        "total_return_pct": _num(metrics.get("total_return_pct")),
        "max_drawdown_pct": _num(metrics.get("max_drawdown_pct")),
        "win_rate": _num(metrics.get("win_rate")),
        "profit_factor": _num(metrics.get("profit_factor")),
        "sharpe": _num(metrics.get("sharpe")),
        "leverage": _num(contract.get("leverage")),
        "fee_bps": _num(contract.get("fee_bps")),
        "slippage_bps": _num(contract.get("slippage_bps")),
        "initial_capital": _num(contract.get("initial_capital")),
        "trade_mode": contract.get("trade_mode"),
        "include_funding": contract.get("include_funding"),
    }


def _review_candidates(
    conn: sqlite3.Connection, row: dict[str, Any], accepted: dict[str, Any],
) -> tuple[list[dict[str, Any]], str | None]:
    """Offer only completed reports that would pass the operator acceptance checks."""
    from forven.strategies.identity import execution_identity_error
    from forven.transition_evidence import VISIBLE_BASELINE_SQL

    admission = live_revalidation._latest_live_admission(conn, row["id"])
    runtime = str(row.get("runtime_type") or row.get("type") or "")
    if not admission:
        return [], live_revalidation._ADMISSION_REQUIRED
    identity_error = execution_identity_error(row, runtime)
    if identity_error:
        return [], identity_error
    results = conn.execute(
        f"SELECT br.* FROM backtest_results br WHERE br.strategy_id=? AND {VISIBLE_BASELINE_SQL} "
        "ORDER BY julianday(br.created_at) DESC,br.created_at DESC,br.rowid DESC LIMIT ?",
        (row["id"], CANDIDATE_SCAN_LIMIT),
    )
    context = None
    blocked = None
    eligible = []
    for result in results:
        try:
            contract = live_revalidation.validated_live_contract(
                conn, row, result, admission=admission, accepted=accepted,
            )
        except live_revalidation.ReviewEvidenceError as exc:
            blocked = blocked or str(exc)  # Most recent otherwise matching report.
            continue
        except ValueError:
            continue
        if context is None:
            context = live_revalidation.review_context(conn, row, accepted)
        eligible.append({
            **_backtest_summary(result, contract), "engine_version": contract["engine_version"],
            "review_id": live_revalidation.backtest_review_id(context, result),
        })
        if len(eligible) >= CANDIDATE_LIMIT:
            break
    return eligible, None if eligible else blocked


def eligible_backtests(conn: sqlite3.Connection, row: dict[str, Any]) -> list[dict[str, Any]]:
    """Return eligible live reports without the execution panel's hold explanation."""
    if row.get("stage") not in LIVE_STAGES or live_revalidation.retained_review_required(conn, row["id"]):
        return []
    return _review_candidates(conn, row, _accepted_evidence(conn, row))[0]


def _restore_target(row: dict[str, Any], accepted: dict[str, Any]) -> dict[str, Any] | None:
    """Certified parameters that would clear the mismatch, or None when restoring
    parameters alone cannot (no verified evidence, or engine/source/market drift)."""
    if accepted.get("verified") is not True:
        return None
    contract = _object(accepted.get("contract"))
    if not contract or not isinstance(contract.get("params"), dict):
        return None
    validated = dict(contract["params"])  # an empty set is valid: a strategy with no params
    cert = importlib.import_module("forven.strategies.certification")
    certification = cert.certify_execution_strategy(
        cert.resolve_execution_strategy_type(row) or row.get("runtime_type"), validated,
    )
    if certification.format_error(context="params"):
        return None
    restored = dict(certification.canonical_params)
    contract_error = importlib.import_module("forven.strategies.execution_contract").contract_error
    if contract_error({**row, "params": restored}, contract):
        return None
    return restored


def _restore_block(conn: sqlite3.Connection, row: dict[str, Any], target: dict[str, Any]) -> str | None:
    """An execution review cannot double as an order or protection edit."""
    if _object(row.get("params")).get("execution_profile") == target.get("execution_profile"):
        return None
    # The scanner and manual desk reserve live entries in trades before
    # contacting the venue. Unknown exposure must count even without a fill.
    try:
        from forven.trade_state import trade_reached_exchange

        key = (row["id"], row["id"])
        reserved = conn.execute(
            """SELECT 1 FROM portfolio_positions
               WHERE (strategy_id=? OR (NULLIF(TRIM(strategy_id),'') IS NULL AND strategy=?))
                 AND LOWER(TRIM(COALESCE(execution_type,''))) NOT IN ('paper','paper_challenger','simulation')
               LIMIT 1""", key,
        ).fetchone()
        positions = conn.execute(
            """SELECT execution_type,signal_data FROM trades
               WHERE (strategy_id=? OR (NULLIF(TRIM(strategy_id),'') IS NULL AND strategy=?))
                 AND (UPPER(TRIM(COALESCE(status,''))) NOT IN ('CLOSED','FAILED')
                      OR (UPPER(TRIM(status))='FAILED' AND COALESCE(fill_entry_price,0)>0))""", key,
        )
        exposed = reserved or any(
            str(trade["execution_type"] or "").strip().lower() not in {"paper", "paper_challenger", "simulation"}
            or trade_reached_exchange(dict(trade)) for trade in positions
        )
    except sqlite3.Error:
        return "Live position status is unavailable. Check the book and reconcile orders before restoring controls."
    if exposed:
        return "Check Live Trades and reconcile open positions or pending orders before restoring execution controls."
    return None


def execution_check(strategy_id: str) -> dict[str, Any]:
    db = importlib.import_module("forven.db")
    contract_module = importlib.import_module("forven.strategies.execution_contract")
    with db.get_db() as conn:
        conn.execute("BEGIN")
        found = conn.execute("SELECT * FROM strategies WHERE id=?", (strategy_id,)).fetchone()
        if found is None:
            raise LookupError(f"Strategy {strategy_id} not found")
        row = dict(found)
        stage = str(row.get("stage") or "")
        base = {"strategy_id": strategy_id, "stage": stage, "paper_revalidation": None,
                "engine_version": engine_provenance.BACKTEST_ENGINE_VERSION, "restore_review_id": None,
                "restore_block": None, "candidate_block": None}
        if stage in {"paper", "paper_trading"}:
            revalidation = importlib.import_module("forven.paper_revalidation")
            base["paper_revalidation"] = revalidation.state_by_strategy(conn, strategy_id).get(strategy_id)
        if stage not in EXECUTING_STAGES:
            return {**base, "executing": False, "executable": None, "kind": "not_executing", "reason": None,
                    "accepted": None, "changes": [], "candidates": [],
                    "actions": {"accept_backtest": False, "restore": False, "gauntlet": False}}
        accepted = _accepted_evidence(conn, row)
        runtime = str(row.get("runtime_type") or row.get("type") or "")
        live = stage in LIVE_STAGES
        binding, error = contract_module.execution_binding(row, read_conn=conn)
        candidates = []
        if live and live_revalidation.retained_review_required(conn, strategy_id):
            binding_error = error
            if error is None:
                from forven.portfolio.pool_access import permission

                try:
                    permission(conn, strategy_id)
                except ValueError as exc:
                    # These are admission holds from paper_integrity.increase_hold.
                    # A replay cannot clear them, even with a current binding.
                    code, separator, detail = str(exc).partition(" · ")
                    if separator and code in {
                        "missing_home_evidence", "unresolved_home_evidence", "nonpositive_home", "market_changed",
                    }:
                        error = f"Shared-pool approval held. {detail}"
                    else:
                        error = "The retained shared-pool approval is unavailable. Check the account and admission history."
                except (KeyError, TypeError, ArithmeticError):
                    error = "The retained shared-pool approval is unavailable. Check the account and admission history."
            if binding_error is not None:
                base["candidate_block"] = live_revalidation.RETAINED_REVIEW
                base["pool_review"] = True
        elif live and error is not None:
            candidates, base["candidate_block"] = _review_candidates(conn, row, accepted)
        contract = _object(accepted.get("contract"))
        verified = accepted.get("verified") is True
        changes = param_changes(runtime, _object(contract.get("params")), _object(row.get("params"))) if verified else []
        target = _restore_target(row, accepted) if error and changes else None
        if target is not None:
            base["restore_block"] = _restore_block(conn, row, target)
        restorable = target is not None and not base["restore_block"]
        if restorable:
            base["restore_review_id"] = live_revalidation.review_context(conn, row, accepted)
    # A valid binding can still lack an entry stop. Accepting the identical
    # evidence again would change nothing and must not be offered as a fix.
    kind = _kind(error, verified, runtime)
    if live and error is None and binding:
        from forven.strategies.sizing import LIVE_PROTECTIVE_STOP_HOLD, has_live_protective_stop

        if not has_live_protective_stop(binding):
            kind, error = "protective_stop_missing", LIVE_PROTECTIVE_STOP_HOLD
    return {
        **base,
        "executing": True,
        "executable": error is None,
        "kind": kind,
        "reason": error,
        "accepted": {
            "verified": verified,
            "engine_version": contract.get("engine_version") if type(contract.get("engine_version")) is int else None,
            "result_id": accepted.get("result_id"),
            "scope": accepted.get("scope") or "promotion",
            "leverage": _num(contract.get("leverage")),
            "params": _object(contract.get("params")),
            "reason": accepted.get("reason"),
        } if accepted else None,
        "current_params": _object(row.get("params")),
        "changes": changes,
        "candidates": candidates if error is not None else [],
        "actions": {
            "accept_backtest": live and error is not None and bool(candidates),
            "restore": restorable,
            "gauntlet": not live and error is not None and not restorable,
        },
    }


def accept_backtest(
    strategy_id: str, result_id: str, *, reason: str, actor: str = "ui", review_id: str | None = None,
) -> dict[str, Any]:
    """Accept a completed backtest of the current live configuration as its baseline."""
    live_revalidation.accept_live_execution_baseline(
        strategy_id, result_id, actor=actor, reason=reason, review_id=review_id,
    )
    return execution_check(strategy_id)


def restore_validated_params(
    strategy_id: str, *, reason: str, actor: str = "ui", review_id: str | None = None,
) -> dict[str, Any]:
    """Put back the exact parameters the accepted evidence was validated with."""
    if actor not in live_revalidation._OPERATOR_ACTORS or not reason.strip():
        raise ValueError("An operator and a reason are required to restore the validated parameters")
    db = importlib.import_module("forven.db")
    with db.get_db() as conn:
        conn.execute("BEGIN")
        found = conn.execute("SELECT * FROM strategies WHERE id=?", (strategy_id,)).fetchone()
        if found is None:
            raise LookupError(f"Strategy {strategy_id} not found")
        row = dict(found)
        if row.get("stage") not in EXECUTING_STAGES:
            raise ValueError("Only a paper or live strategy has validated parameters to restore")
        accepted = _accepted_evidence(conn, row)
        reviewed = live_revalidation.review_context(conn, row, accepted)
        if review_id is not None and reviewed != review_id:
            raise StaleReviewError()
        target = _restore_target(row, accepted)
        if target is None:
            raise ValueError(
                "Restoring parameters cannot clear this block. Check the engine, source and accepted evidence first."
            )
        blocked = _restore_block(conn, row, target)
        if blocked:
            raise ValueError(blocked)
    runtime = str(row.get("runtime_type") or row.get("type") or "")
    previous = _object(row.get("params"))
    changes = param_changes(runtime, target, previous)
    if not changes:
        raise ValueError("The validated parameters already match. Refresh the execution check.")

    def recheck(conn: sqlite3.Connection) -> None:
        # A legacy client may omit its review ID. In every case, hold the
        # writer lock between rechecking the captured state and recording it.
        current = conn.execute("SELECT * FROM strategies WHERE id=?", (strategy_id,)).fetchone()
        if not current or current["stage"] != row["stage"]:
            raise StaleReviewError()
        snapshot = dict(current)
        validation = _accepted_evidence(conn, snapshot)
        if (live_revalidation.review_context(conn, snapshot, validation) != reviewed
                or _restore_target(snapshot, validation) != target):
            raise StaleReviewError()
        blocked = _restore_block(conn, snapshot, target)
        if blocked:
            raise ValueError(blocked)

    def record(conn: sqlite3.Connection) -> None:
        details = {"event": "restore_validated_params", "result_id": accepted.get("result_id"),
                   "undone": [change["key"] for change in changes]}
        conn.execute(
            "INSERT INTO strategy_events (strategy_id,from_state,to_state,actor,reason,details_json,created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (strategy_id, row["stage"], row["stage"], actor, f"restored validated parameters: {reason.strip()}",
             json.dumps(details), db._now()),
        )

    result = importlib.import_module("forven.brain").update_strategy_params(
        strategy_id, target, actor=actor, before_update=recheck, apply_pin=record,
    )
    if isinstance(result, dict) and result.get("locked"):
        raise ValueError("The strategy's parameters are locked against this actor")
    if isinstance(result, dict) and result.get("error"):
        raise ValueError("The validated parameters failed the current safety checks. Review the strategy settings.")
    # Never modify live positions through a baseline review. The operator
    # reviews changes to those orders separately in the live desk.
    open_position_update = None
    if row["stage"] not in LIVE_STAGES:
        open_position_update = _apply_restored_execution_profile(strategy_id, previous, target, actor=actor)
    return {**execution_check(strategy_id), "open_position_update": open_position_update}


def _apply_restored_execution_profile(
    strategy_id: str, previous: dict[str, Any], restored: dict[str, Any], *, actor: str,
) -> Any:
    """Carry a restored execution profile onto an open position, as a normal
    parameter save does. Best-effort: the restore itself already succeeded."""
    try:
        sizing = importlib.import_module("forven.strategies.sizing")
        old = sizing.normalize_execution_controls(sizing.extract_execution_profile(previous))
        new = sizing.normalize_execution_controls(sizing.extract_execution_profile(restored))
        if old == new:
            return None
        paper_control = importlib.import_module("forven.api_domains.paper_control")
        return paper_control.apply_execution_profile_to_open_position(
            strategy_id, restored, actor=actor, paper_only=True,
        )
    except Exception:  # noqa: BLE001 - propagation is best-effort
        importlib.import_module("logging").getLogger(__name__).warning(
            "restored execution profile could not be applied to the open position of %s", strategy_id, exc_info=True,
        )
        return None


def execution_feedback(strategy_id: str, stage: str) -> dict[str, Any] | None:
    """Compact hold evidence for agents. Never expose review IDs, settings or wallet details."""
    if stage not in EXECUTING_STAGES:
        return None
    from forven.db import get_db
    from forven.paper_revalidation import state_by_strategy
    from forven.strategies.execution_contract import execution_binding

    live = stage in LIVE_STAGES
    unavailable = {
        "kind": "unavailable", "engine_version": engine_provenance.BACKTEST_ENGINE_VERSION,
        "accepted_engine_version": None, "paper_revalidation": None,
        "next_action": {"key": "retry", "label": "Refresh the execution check in the strategy report."},
    }
    try:
        with get_db() as conn:
            conn.execute("BEGIN")
            found = conn.execute("SELECT * FROM strategies WHERE id=?", (strategy_id,)).fetchone()
            if not found or found["stage"] not in EXECUTING_STAGES or (found["stage"] in LIVE_STAGES) != live:
                return unavailable
            row = dict(found)
            accepted = _accepted_evidence(conn, row)
            binding, error = execution_binding(row, read_conn=conn)
            retained = live and live_revalidation.retained_review_required(conn, strategy_id)
            queue = None if live else state_by_strategy(conn, strategy_id).get(strategy_id)
    except (sqlite3.Error, ValueError, TypeError, OverflowError):
        return unavailable

    version = _object(accepted.get("contract")).get("engine_version")
    runtime = str(row.get("runtime_type") or row.get("type") or "")
    kind = _kind(error, accepted.get("verified") is True, runtime)
    action = None
    if queue and queue["status"] in {"queued", "running", "retry"}:
        action = {"key": "wait", "label": queue["action"]}
    elif queue and queue["status"] == "held":
        data = queue["reason_code"] in {"missing_data", "source"}
        action = {"key": "fix_data" if data else "review_strategy", "label": queue["action"]}
    elif kind in {"source_unavailable", "unavailable"}:
        action = unavailable["next_action"]
    elif live and error:
        action = {
            "key": "review_execution",
            "label": live_revalidation.RETAINED_REVIEW if retained
            else "Ask the operator to review the current engine and execution evidence on the strategy page.",
        }
    elif error or binding.get("paper_only"):
        action = {"key": "review_execution", "label": "Review the paper evidence and validate through Gauntlet before probation."}
    return {
        "kind": kind, "engine_version": engine_provenance.BACKTEST_ENGINE_VERSION,
        "accepted_engine_version": version if type(version) is int else None,
        "paper_revalidation": queue, "next_action": action,
    }
