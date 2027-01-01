"""Cost, peer and direction checks on a single paper confirmation.

The evaluator is read-only. The gate and status readers share its outcomes,
including observations that are advisory or cannot currently be measured.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass
from typing import Any

from forven import paper_door, paper_pool, quick_screen_rule

log = logging.getLogger(__name__)

_CHECKS = (
    ("cost_coverage", "Gross cost coverage", "thin_edge_reject"),
    ("portfolio_correlation", "Peer correlation", "redundant_correlated_twin"),
    ("side_expectancy", "Side expectancy", "losing_side_leg"),
)
# The workflow consumes these codes only when the gate enforces a measured failure.
MEASURED_REJECTION_CODES = frozenset(code for _, _, code in _CHECKS)
_OBSERVED = {"FAIL", "LOW", "HIGH"}
_INAPPLICABLE = {"portfolio_correlation": "empty_peer_set", "side_expectancy": "single_direction"}


def revision(row: dict) -> str:
    return hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()


def _number(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def net_average(metrics: dict) -> tuple[float | None, str | None]:
    """Trade-weighted net fraction, requiring a measurement for each traded leg."""
    ins, oos = quick_screen_rule.explicit_slices(metrics)
    if (ins and not oos) or (metrics.get("scored_window") == "split" and not (ins and oos)):
        return None, "missing_scored_slice"
    sections = [s for s in (ins, oos) if s] or [metrics]
    count, net = 0, 0.0
    for leg in sections:
        raw = leg.get("total_trades", leg.get("trades"))
        n = _number(raw)
        if n is None or n < 0 or not n.is_integer():
            return None, "missing_trade_count" if raw is None else "invalid_trade_count"
        if not n:
            continue
        avg = _number(leg.get("avg_trade_pct"))
        if avg is None:
            return None, "missing_average_trade" if leg.get("avg_trade_pct") is None else "invalid_average_trade"
        count += int(n)
        net += avg * n
    if not count:
        return None, "no_trades"
    if not math.isfinite(net):
        return None, "invalid_average_trade"
    return net / count, None


@dataclass(frozen=True)
class PaperEvidence:
    cost: dict[str, Any]
    portfolio: dict[str, Any]
    receipt: dict[str, Any]
    blocker: tuple[str, str] | None
    warnings: tuple[str, ...]


def evaluate(
    strategy_id: str, config: dict, confirmation: dict | None, metrics: dict | None,
    *, failure: str | None = None,
) -> PaperEvidence:
    """A failed read never borrows a value from a strategy's headline."""
    from forven.gauntlet.portfolio_fit import evaluate_portfolio_fit
    from forven.gauntlet.settings import required_steps

    door = paper_door.resolve(config)
    ref = paper_pool.DEFAULT_ROUND_TRIP_COST
    floor = door["min_cost_coverage"]
    required = None if failure == "policy_unavailable" else sorted(required_steps(config.get("gauntlet") or {}))
    policy_revision = None if required is None else revision({
        "version": paper_door.POLICY_VERSION, "paper_door": door, "required_tests": required, "reference_cost": ref,
    })
    row = confirmation or {}
    result_id = row.get("result_id")
    result_revision = revision(row) if result_id else None
    if not failure and (not metrics or not result_id):
        failure = "invalid_confirmation" if result_id else "missing_confirmation"

    average, reason = (None, failure) if failure else net_average(metrics)
    multiple = paper_pool.cost_coverage(average, ref)
    if multiple is not None and not math.isfinite(multiple):
        multiple, reason = None, "invalid_average_trade"
    enforced = door["cost_coverage"] == paper_door.ENFORCE
    cost: dict[str, Any] = {
        "status": "measured" if multiple is not None else "unavailable",
        "reason": reason, "avg_trade_pct": average, "coverage": multiple,
        "min_coverage": floor, "round_trip_cost": ref, "min_net_trade_pct": (floor - 1) * ref,
        "verdict": None, "result_id": result_id,
    }
    if multiple is not None:
        cost["verdict"] = "PASS"
        if floor > 0 and multiple < floor:
            cost["verdict"] = "FAIL" if enforced else "LOW"
            cost["detail"] = (
                f"Thin edge: gross movement covers {multiple:.2f}× the {ref:.2%} reference round trip "
                f"({average:+.3%} net per trade, minimum {floor:g}×)."
            )
    elif failure in {"lookup_failed", "policy_unavailable"}:
        cost["status"] = "error"

    if not failure:
        try:
            fit = evaluate_portfolio_fit(strategy_id, metrics, config, expected_result_id=result_id)
            if not isinstance(fit, dict):
                failure = "lookup_failed"
            elif fit.get("status") != "error" and (
                fit.get("result_id") != result_id or fit.get("result_revision") != result_revision
            ):
                failure = "confirmation_changed" if fit.get("result_id") else "invalid_confirmation"
        except Exception:
            log.warning("Cannot read paper comparison evidence for %s", strategy_id, exc_info=True)
            failure = "lookup_failed"
    if failure in {"confirmation_changed", "invalid_confirmation"}:
        # A corrected row or unbound result cannot support even a negative
        # cost decision. The whole confirmation needs fresh evaluation.
        cost.update(status="unavailable", reason=failure, avg_trade_pct=None, coverage=None, verdict=None)
        cost.pop("detail", None)
    if failure:
        missing = {"status": "error" if failure in {"lookup_failed", "policy_unavailable"} else "unavailable",
                   "reason": failure, "verdict": None}
        fit = {**missing, "side_expectancy": dict(missing)}
    if not isinstance(fit.get("side_expectancy"), dict):
        fit["side_expectancy"] = {"status": "unavailable", "reason": "missing_side_expectancy"}
    fit["min_replacement_sharpe_lift"] = door["min_replacement_sharpe_lift"]
    side = fit["side_expectancy"]
    receipt: dict[str, Any] = {
        "policy_revision": policy_revision, "workflow_id": row.get("workflow_id"),
        "required_tests": required,
        "result_id": result_id, "result_revision": result_revision,
        "peer_result_ids": fit.get("peer_result_ids", {}),
        "projection_revisions": fit.get("projection_revisions", {}),
        "peer_result_revisions": fit.get("peer_result_revisions", {}), "checks": {},
    }
    warnings: list[str] = []
    rejections: list[tuple[str, str]] = []
    holds: list[tuple[str, str]] = []
    for (key, label, reject), check in zip(_CHECKS, (cost, fit, side), strict=True):
        check.update(policy_revision=policy_revision, enforced=door[key] == paper_door.ENFORCE)
        if failure == "policy_unavailable":
            check["detail"] = "Cannot verify the current paper policy. Read settings before retrying."
            check["enforced"] = None
        check.setdefault("result_id", result_id)
        state, why = check.get("status"), check.get("reason")
        verdict = check.get("verdict")
        code = None
        if verdict in _OBSERVED:
            # A measured violation is still real if a different peer is missing.
            code = reject
        elif state == "not_applicable" and key in _INAPPLICABLE and why == _INAPPLICABLE[key]:
            pass
        elif state == "error":
            code = "verification_failure"
        elif state != "measured" or verdict not in ("PASS", "REPLACE"):
            code = ("stale_validation" if why == "confirmation_changed" else
                    "paper_evidence_invalid" if str(why).startswith("invalid_") else "missing_evidence")
            check.update(status="unavailable", verdict=None)
        check["reason_code"] = code
        check["blocking"] = bool(code and (check["enforced"] or failure == "policy_unavailable"))
        if code:
            if not check.get("detail"):
                check["detail"] = (f"{label} failed." if code == reject else
                                   f"{label} unavailable ({str(why or 'missing evidence').replace('_', ' ')}). "
                                   "Verify the confirmation and comparison data before retrying.")
            if check["blocking"]:
                (rejections if code == reject else holds).append((check["detail"], code))
            else:
                warnings.append(check["detail"])
        receipt["checks"][key] = {
            field: check[field] for field in (
                "status", "reason", "reason_code", "verdict", "enforced", "avg_trade_pct", "coverage",
                "round_trip_cost", "min_coverage", "max_peer_corr", "max_corr_limit", "peer_count",
                "matched_peer_count", "peer_id", "min_replacement_sharpe_lift", "failing_sides",
            ) if field in check and (field != "coverage" or key == "cost_coverage")
        }
    if failure in {"confirmation_changed", "invalid_confirmation"} and not holds:
        code = "stale_validation" if failure == "confirmation_changed" else "paper_evidence_invalid"
        holds.append(("The confirmation is no longer verifiable. Refresh the workflow and review its result.", code))
    return PaperEvidence(cost, fit, receipt, next(iter(rejections or holds), None), tuple(warnings))
