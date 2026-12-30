"""Predeclared paired comparisons. Statistical evidence never grants order authority."""

from __future__ import annotations

from decimal import Decimal
from random import Random
from typing import Any

from forven.portfolio.history import DAY, Replay
from forven.portfolio.sizing import ZERO, decimal, fmt


def paired_lower_bound(
    daily: tuple[Decimal, ...],
    block_days: int,
    *,
    comparisons: int = 1,
    samples: int = 4000,
) -> Decimal | None:
    """Deterministic one-sided 95% moving-block percentile bound, Bonferroni adjusted.

    Resample contiguous overlapping blocks with replacement, truncating the last
    block. Do not join the end of a path to its beginning.
    """
    n = len(daily)
    if block_days < 1 or comparisons < 1 or samples < 20:
        raise ValueError("invalid_resampling")
    if n < 2 * block_days:
        return None
    # Resolve at least ten samples in the adjusted one-sided tail.
    samples = max(samples, 200 * comparisons)
    rng = Random(48_391)
    prefix = [ZERO]
    for value in daily:
        prefix.append(prefix[-1] + value)
    sums = [prefix[i + block_days] - prefix[i] for i in range(n - block_days + 1)]
    full, tail = divmod(n, block_days)
    draws = []
    for _ in range(samples):
        total = sum(rng.choices(sums, k=full), ZERO)
        if tail:
            start = rng.randrange(len(sums))
            total += prefix[start + tail] - prefix[start]
        draws.append(total / n)
    return sorted(draws)[max(0, samples // (20 * comparisons) - 1)]


def compare(
    tape: Replay,
    results: list[dict],
    adverse: list[dict],
    *,
    registration: dict | None = None,
) -> dict[str, Any]:
    """Match all days, including verified flat periods. Missing periods veto a verdict."""
    plan = tape.standards
    baseline = plan.benchmark if plan else "strict"
    candidate = plan.primary if plan else "constrained"
    arms = {r["arm"]: r for r in results}
    stressed = {r["arm"]: r for r in adverse}
    a, b = arms[candidate], arms[baseline]
    first = (
        plan.evaluation_ms if plan else tape.frames[0].batch.snapshot.as_of_ms
    ) // DAY
    last = (
        (plan.end_ms - 1) if plan else tape.frames[-1].batch.snapshot.as_of_ms
    ) // DAY
    days = tuple(range(first, last + 1))
    cost = plan.operating_cost_usd_per_day if plan else ZERO
    gaps = []
    if not plan:
        gaps.append("criteria_not_declared")
    if tape.signal_basis != "raw_triggers":
        gaps.append("position_rules_missing")
    if tape.provenance != "prospective":
        gaps.append("exploratory_data")
    elif (
        not registration
        or registration.get("reason")
        or not registration.get("trial_id")
    ):
        gaps.append((registration or {}).get("reason") or "trial_not_registered")
    observed = {frame.batch.snapshot.as_of_ms // DAY for frame in tape.frames}
    missing = sorted(set(days) - observed)
    if missing:
        gaps.append("missing_days")
    expected = set(tape.expected_scans)
    received = {f.batch.snapshot.as_of_ms for f in tape.frames}
    if tape.provenance == "prospective" and not expected:
        gaps.append("schedule_missing")
    if expected and expected != received:
        gaps.append("scan_coverage")
    if any(f.reconstructed for f in tape.frames):
        gaps.append("reconstructed_universe")
    regimes = len({f.regime for f in tape.frames if f.regime != "unknown"})
    control_flat = all(not r["fills"] and not r["remaining_positions"] and
                       not r["gaps"] and not r["safety_incidents"] for r in (b, stressed[baseline]))
    cash_test = bool(tape.pool and tape.pool.cash_comparison and control_flat)
    family_checks: list[dict] = []
    if tape.pool:
        if not (registration or {}).get("source_verified"):
            gaps.append("source_unverified")
        if tape.provenance == "prospective":
            from forven.portfolio.trials import protocol
            try:
                if protocol(tape).trial_id != (registration or {}).get("trial_id"):
                    gaps.append("trial_changed")
            except ValueError:
                gaps.append("trial_plan_incomplete")
        if any(f.watcher_down for f in tape.frames):
            gaps.append("watcher_outage")
        families = set.intersection(*[
            {name for name, stats in report["by_family"].items() if stats.get("fills")}
            for report in (a, stressed[candidate])])
        if len(families) < tape.pool.min_families:
            gaps.append("too_few_families")
        for family in sorted(families):
            family_checks.append({"family": family, "excluding_family_usd": fmt(
                decimal(a["net_usd"]) - decimal(a["family_pnl_usd"].get(family, "0"))
                - decimal(b["net_usd"]) + decimal(b["family_pnl_usd"].get(family, "0"))
                - cost * len(days)
            )})
    for report in (a, b, stressed[candidate], stressed[baseline]):
        if report["gaps"]:
            gaps.append("incomplete_evidence")
        if report["safety_incidents"]:
            gaps.append("safety_incident")
        if not report["fills"] and not (cash_test and report["arm"] == baseline):
            gaps.append("zero_fills")
        if report["remaining_positions"]:
            gaps.append("open_at_cutoff")
    block = plan.block_days if plan else 1
    longest = max(
        r["longest_holding_ms"] for r in (a, b, stressed[candidate], stressed[baseline])
    )
    if longest > block * DAY:
        gaps.append("blocks_shorter_than_holdings")
    effective = len(days) // block
    if plan:
        if effective < plan.min_blocks:
            gaps.append("too_few_blocks")
        if regimes < plan.min_regimes:
            gaps.append("too_few_regimes")
        for report in (a, stressed[candidate]):
            if (
                not report["eligible"]
                or decimal(report["participation"]) < plan.min_participation
            ):
                gaps.append("participation_low")
            if decimal(report["max_drawdown"]) > plan.max_drawdown:
                gaps.append("drawdown_limit")
            if decimal(report["tail_loss_usd"]) > plan.max_tail_loss_usd:
                gaps.append("tail_limit")
            if (
                report["p95_latency_ms"] is None
                or report["p95_latency_ms"] > plan.max_p95_latency_ms
            ):
                gaps.append("latency_limit")
            if (
                report["shortfall_bps"] is None
                or decimal(report["shortfall_bps"]) > plan.max_shortfall_bps
            ):
                gaps.append("shortfall_limit")

    # Missing periods and unverifiable prices or cash flows are not flat days.
    # Individual simulations retain their diagnostics, but withhold estimates
    # that imply a complete and like-for-like observation window.
    paths = (a, b, stressed[candidate], stressed[baseline])
    if any(str(day) not in path["daily_usd"] for path in paths for day in days):
        gaps.append("unpaired_days")
    comparable = not set(gaps).intersection(
        {
            "unpaired_days",
            "missing_days",
            "schedule_missing",
            "scan_coverage",
            "incomplete_evidence",
            "reconstructed_universe",
            "watcher_outage",
        }
    )

    def pair(x: dict, y: dict) -> tuple[Decimal, ...]:
        return tuple(
            decimal(x["daily_usd"][str(day)]) - decimal(y["daily_usd"][str(day)]) - cost
            for day in days
        )

    def diagnostic(name: str) -> dict:
        # Keep secondary comparisons descriptive. They do not replace the
        # registered benchmark or supply additional chances to pass a test.
        cash = {"daily_usd": dict.fromkeys(map(str, days), "0")}
        normal, higher = (
            (cash, cash) if name == "cash" else (arms[name], stressed[name])
        )
        ready = comparable and all(
            not path.get("gaps") and all(str(day) in path["daily_usd"] for day in days)
            for path in (normal, higher)
        )
        if not ready:
            return {"benchmark": name, "available": False}
        differences = pair(a, normal)
        stress = pair(stressed[candidate], higher)
        best = max(differences)
        total = sum(differences, ZERO)
        return {
            "benchmark": name,
            "available": True,
            "daily_usd": fmt(total / len(days)),
            "adverse_daily_usd": fmt(sum(stress, ZERO) / len(days)),
            "excluding_best_usd": fmt((total - best) / (len(days) - 1))
            if len(days) > 1
            else None,
            "best_day": days[differences.index(best)],
            "best_usd": fmt(best),
            "worst_usd": fmt(min(differences)),
            "ahead": sum(d > ZERO for d in differences),
            "tied": sum(d == ZERO for d in differences),
            "behind": sum(d < ZERO for d in differences),
        }

    diagnostics = [
        diagnostic(name)
        for name in dict.fromkeys((baseline, "strict", "equal", "cash"))
        if name != candidate and (name == "cash" or (name in arms and name in stressed))
    ]
    lower = mean = adverse_mean = None
    if comparable:
        cash_control = {"daily_usd": dict.fromkeys(map(str, days), "0")}
        paired = pair(a, cash_control if cash_test else b)
        adverse_paired = pair(stressed[candidate], cash_control if cash_test else stressed[baseline])
        lower = paired_lower_bound(
            paired, block, comparisons=plan.comparisons if plan else 1
        )
        mean = sum(paired, ZERO) / len(days)
        adverse_mean = sum(adverse_paired, ZERO) / len(days)
    if lower is None:
        gaps.append("uncertainty_unavailable")
    if plan and lower is not None and lower <= plan.min_daily_gain_usd:
        gaps.append("lower_bound_insufficient")
    if adverse_mean is not None and adverse_mean <= (
        plan.min_daily_gain_usd if plan else ZERO
    ):
        gaps.append("adverse_cost_sensitivity")
    if comparable and min(
        decimal(a["net_usd"]), decimal(stressed[candidate]["net_usd"])
    ) <= cost * len(days):
        gaps.append("cash_not_beaten")
    return {
        "primary": candidate,
        "diagnostics": diagnostics,
        "benchmark": "cash" if cash_test and comparable else baseline,
        **({
            "registered_control": baseline,
            "flat_control_observed": control_flat and comparable,
            "control_superiority_tested": comparable and not control_flat and bool(a["fills"]) and bool(b["fills"]),
            "family_sensitivity": family_checks,
        } if tape.pool else {}),
        "days": len(days),
        "missing_days": missing,
        "expected_scans": len(expected) if expected else None,
        "received_scans": len(received),
        "missing_scans": sorted(expected - received) if expected else None,
        "unexpected_scans": sorted(received - expected) if expected else None,
        "block_days": block,
        "effective_blocks": effective if comparable else None,
        "regimes": regimes,
        "daily_gain_usd": fmt(mean) if mean is not None else None,
        "adverse_daily_gain_usd": fmt(adverse_mean)
        if adverse_mean is not None
        else None,
        "lower_95_usd": fmt(lower) if lower is not None else None,
        "comparisons": plan.comparisons if plan else None,
        "reasons": sorted(set(gaps)),
        "result": "inconclusive" if gaps else "research_threshold_met",
        "activation_allowed": False,
    }
