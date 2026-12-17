from __future__ import annotations

import math
from typing import Any

from forven.gauntlet.models import normalize_step_key


# Fewest parameter-jitter reruns that count as evidence. The engine will not issue a
# verdict from a sweep that fell short of its plan and landed below this.
PARAM_JITTER_MIN_RERUNS = 10


def _as_float(value: object, default: float = 0.0) -> float:
    try:
        number = float(value)
        return number if math.isfinite(number) else float(default)
    except (TypeError, ValueError, OverflowError):
        return float(default)


def _as_list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def monte_carlo_tail_drawdown(payload: dict[str, Any]) -> float | None:
    """Read the observed 95th percentile as a fraction, including legacy units.

    The simulation writes an unrounded ratio and a display distribution in
    percentage points. A malformed authoritative field cannot be rescued by
    a rounded display value. The verdict threshold is never an observation.
    """
    if "max_dd_p95_ratio" in payload:
        raw = payload["max_dd_p95_ratio"]
        scale = 1.0
    elif "drawdown_distribution" in payload:
        distribution = payload["drawdown_distribution"]
        raw = distribution.get("p95") if isinstance(distribution, dict) else None
        scale = 100.0
    else:
        raw = next((payload[k] for k in ("max_dd_p95", "p95_dd", "drawdown_95th") if k in payload), None)
        scale = 1.0
    if isinstance(raw, bool):
        return None
    value = _as_float(raw, math.nan) / scale
    return value if 0.0 <= value <= 1.0 else None


def measurement_count(payload: dict[str, Any], *keys: str) -> int | None:
    raw = next((payload[key] for key in keys if key in payload), None)
    value = _as_float(raw, math.nan)
    if isinstance(raw, bool) or not value.is_integer() or value < 0:
        return None
    return int(value)


def walk_forward_sample(split: dict[str, Any]) -> dict[str, Any] | None:
    """Read native test periods and the flat fields in older reports."""
    if "out_of_sample" in split or "oos" in split:
        sample = split.get("out_of_sample", split.get("oos"))
        return sample if isinstance(sample, dict) else None
    return {key[4:]: value for key, value in split.items() if key.startswith("oos_")}


def _walk_forward_leg(sample: dict[str, Any]) -> tuple[int, float] | None:
    count = measurement_count(sample, "total_trades", "trades")
    if count is None or ("trades" in sample and measurement_count(sample, "trades") != count):
        return None
    raw = sample.get("sharpe", sample.get("sharpe_ratio"))
    score = _as_float(raw, math.nan)
    if isinstance(raw, bool) or not math.isfinite(score) or (count == 0 and score != 0):
        return None
    return count, score


def walk_forward_measurements(metrics: dict[str, Any]) -> tuple[dict[str, float], str | None]:
    """Recover the unrounded observations and reconcile them before probation.

    The robustness worker averages every leg, including inactive ones. The
    minimum-trade filter is separate and applies only to the consistency vote.
    Older flat reports have no training legs and retain their recorded decay.
    """
    from forven.strategies.execution_costs import confirmation_funding_complete, selection_funding_incomplete

    splits = _as_list(metrics.get("splits"))
    if len(splits) < 2 or any(
        key in metrics and measurement_count(metrics, key) != len(splits)
        for key in ("n_folds", "fold_count")
    ):
        return {}, "Restore the measured walk-forward periods and their matching count."
    contract = metrics.get("execution_contract")
    funding = isinstance(contract, dict) and contract.get("include_funding") is True
    native = contract is not None or any(isinstance(s, dict) and "in_sample" in s for s in splits)
    if selection_funding_incomplete(metrics):
        return {}, "Backfill missing funding costs and recheck the same walk-forward periods."
    total = 0
    training: list[float] = []
    testing: list[float] = []
    for split in splits:
        sample = walk_forward_sample(split) if isinstance(split, dict) else None
        leg = _walk_forward_leg(sample) if sample else None
        if not leg:
            return {}, "Verify the out-of-sample trade count and Sharpe in each walk-forward period."
        count, score = leg
        if funding and count and not confirmation_funding_complete(sample):
            return {}, "Verify funding costs for every active walk-forward test period."
        total += count
        testing.append(score)
        if native:
            train = split.get("in_sample")
            leg = _walk_forward_leg(train) if isinstance(train, dict) else None
            if not leg:
                return {}, "Verify the trade count and Sharpe for each walk-forward training period."
            if funding and leg[0] and not confirmation_funding_complete(train):
                return {}, "Verify funding costs for every active walk-forward training period."
            training.append(leg[1])
    aggregate = metrics.get("aggregate_oos", {})
    if not isinstance(aggregate, dict):
        return {}, "Restore the walk-forward out-of-sample summary."
    reported = [
        measurement_count(source, field)
        for source, fields in ((metrics, ("total_oos_trades", "oos_trades")), (aggregate, ("total_trades", "trades")))
        for field in fields if field in source
    ]
    if not total or not reported or any(count != total for count in reported):
        return {}, "Verify the total out-of-sample trade count against the walk-forward periods."
    if funding and not confirmation_funding_complete(aggregate):
        return {}, "Verify funding costs for the full walk-forward test."
    try:
        measured = {"avg_oos_sharpe": math.fsum(testing) / len(testing)}
        if training:
            avg_is = math.fsum(training) / len(training)
            measured["avg_is_sharpe"] = avg_is
            measured["degradation"] = 1 - measured["avg_oos_sharpe"] / avg_is if avg_is > 0 else 1.0
    except OverflowError:
        return {}, "Verify the Sharpe values in the walk-forward periods."
    # The worker writes its averages and degradation to five decimal places.
    for key, value in measured.items():
        raw = metrics.get(key)
        if isinstance(raw, bool) or not math.isclose(
            value, _as_float(raw, math.nan), rel_tol=0, abs_tol=0.00000500001,
        ):
            return {}, "Reconcile the walk-forward averages and degradation with the measured periods."
    return measured, None


def jitter_retention_rate(payload: dict[str, Any]) -> float | None:
    """Read the share retaining the required Sharpe, preserving a measured zero."""
    # A positive Sharpe can still mean that nearly all of the edge vanished.
    # pct_positive_sharpe is a diagnostic, never a retained-edge measurement.
    legacy = "pass_rate" not in payload
    raw = payload.get("stable_pct" if legacy else "pass_rate")
    if isinstance(raw, bool):
        return None
    rate = _as_float(raw, math.nan)
    if legacy and rate > 1.0:
        rate /= 100.0
    return rate if 0.0 <= rate <= 1.0 else None


def validate_robustness_payload(step_key: object, payload: dict[str, Any]) -> dict[str, Any]:
    normalized = normalize_step_key(step_key)
    if not isinstance(payload, dict):
        return {"ok": False, "reason": "robustness payload is not an object"}
    if payload.get("error"):
        return {"ok": False, "reason": str(payload.get("error"))}

    if normalized == "walk_forward":
        splits = _as_list(payload.get("splits"))
        folds = _as_list(payload.get("folds"))
        fold_count = int(_as_float(payload.get("n_folds") or payload.get("fold_count") or len(splits) or len(folds), 0.0))
        if fold_count < 2:
            return {"ok": False, "reason": "walk-forward needs at least 2 folds with out-of-sample evidence", "reason_code": "insufficient_evidence"}
        return {"ok": True, "reason": "walk-forward payload has fold evidence"}

    if normalized == "monte_carlo":
        simulations = measurement_count(payload, "n_simulations", "simulations", "num_simulations")
        paths = _as_list(payload.get("equity_paths_sample"))
        has_sample = any(isinstance(path, list) and len(path) > 1 for path in paths)
        if simulations == 0 or ((simulations or 0) < 100 and not has_sample):
            return {"ok": False, "reason": "Monte Carlo needs simulation-count or sampled path evidence"}
        min_trades = int(_as_float(payload.get("min_trades") or payload.get("_min_trades"), 10.0))
        trade_count = measurement_count(payload, "n_trades", "trade_count", "total_trades")
        if trade_count is None:
            return {"ok": False, "reason": "Monte Carlo requires a measured baseline trade count"}
        if trade_count < max(1, min_trades):
            return {"ok": False, "reason": f"Monte Carlo needs at least {min_trades} baseline trades", "reason_code": "insufficient_evidence"}
        if monte_carlo_tail_drawdown(payload) is None:
            return {"ok": False, "reason": "Monte Carlo requires a measured 95th-percentile drawdown"}
        return {"ok": True, "reason": "Monte Carlo payload has simulation evidence"}

    if normalized == "parameter_jitter":
        # A strategy with no numeric params to jitter cannot be parameter-overfit;
        # the analysis records an explicit NOT_APPLICABLE verdict (no reruns, no
        # pass rate). That IS the evidence — demanding iterations here would
        # convert "test does not apply" into a failed gate for every composite.
        if payload.get("not_applicable") is True:
            if str(payload.get("verdict") or "").strip().upper() != "NOT_APPLICABLE" or any(
                payload.get(key) is not None for key in ("pass_rate", "stable_pct", "pct_positive_sharpe")
            ) or any(payload.get(key) for key in ("n_measured", "iterations_completed", "n_variants", "iterations")):
                return {"ok": False, "reason": "parameter jitter has conflicting not-applicable evidence"}
            return {"ok": True, "reason": "parameter jitter not applicable (no numeric parameters)"}
        # Count the reruns that finished, not the ones planned: a sweep cut short by
        # its deadline passed here on 4 of 15. n_measured (reruns with a Sharpe) is
        # exact; older rows fall back to iterations_completed, then the plan.
        keys = ("n_measured", "iterations_completed", "n_iterations", "iterations", "samples", "n_variants", "variants")
        iterations = _as_float(next((payload[key] for key in keys if key in payload), None))
        if (not iterations.is_integer() or iterations < PARAM_JITTER_MIN_RERUNS
                or jitter_retention_rate(payload) is None):
            return {"ok": False, "reason": "parameter jitter needs iterations and stability/pass-rate evidence"}
        return {"ok": True, "reason": "parameter jitter payload has stability evidence"}

    if normalized == "cost_stress":
        # Align with what _run_cost_stress actually emits: `original`, `stressed`
        # (each a metrics dict) and `degradation_pct`. The old key list matched on
        # `degradation_pct`, which is ALWAYS present (initialized to 0.0), so the check
        # was vacuous — it verified nothing about whether the stressed rerun ran. Require
        # a real stressed metrics dict with a finite Sharpe.
        stressed = payload.get("stressed")
        if not isinstance(stressed, dict) or not isinstance(payload.get("original"), dict):
            return {"ok": False, "reason": "cost stress missing original/stressed rerun metrics"}
        trades = stressed.get("total_trades")
        count = _as_float(trades)
        if isinstance(trades, bool) or count <= 0 or not count.is_integer():
            return {"ok": False, "reason": "cost stress stressed-rerun has no trade evidence",
                    "reason_code": "insufficient_evidence"}
        s_sharpe = stressed.get("sharpe_ratio", stressed.get("sharpe"))
        try:
            ok_sharpe = not isinstance(s_sharpe, bool) and math.isfinite(float(s_sharpe))
        except (TypeError, ValueError, OverflowError):
            ok_sharpe = False
        if not ok_sharpe:
            return {"ok": False, "reason": "cost stress stressed-rerun has no finite Sharpe"}
        return {"ok": True, "reason": "cost stress payload has original+stressed rerun metrics"}

    if normalized == "regime_split":
        regimes = _as_list(payload.get("regimes"))
        # The engine lists every observed regime for display, including
        # buckets below its trade floor. Zero qualifying regimes stays zero.
        n_regimes = _as_float(payload.get("n_regimes", len(regimes)))
        if not n_regimes.is_integer() or n_regimes < 2:
            return {"ok": False, "reason": "regime split needs at least 2 regimes to be meaningful", "reason_code": "insufficient_evidence"}
        return {"ok": True, "reason": "regime split payload has multi-regime evidence"}

    return {"ok": False, "reason": f"unknown robustness step: {step_key}"}
