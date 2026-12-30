"""Evaluate the sole optional reservation against zero on paired, independent books."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

from forven.portfolio.history import DAY, Replay
from forven.portfolio.scorecard import paired_lower_bound
from forven.portfolio.sizing import ZERO, decimal, fmt

if TYPE_CHECKING:
    from forven.portfolio.replay import Path


def _positions(path: Path) -> dict[str, Decimal]:
    """Reconcile entry fees, every partial exit and signed funding per actual signal."""
    intents = {
        d["decision_id"]: d["intent_id"] for b in path.batches for d in b["decisions"]
    }
    result: dict[str, Decimal] = {}
    for e in path.events:
        if e["subject"] not in intents:
            continue
        key = intents[e["subject"]]
        d = e["data"]
        if e["kind"] == "fill":
            result[key] = result.get(key, ZERO) - decimal(d["fee_usd"])
        elif e["kind"] == "funding":
            result[key] -= decimal(d["cost_usd"])
        elif e["kind"] == "exit_fill":
            result[key] += decimal(d["net_usd"])
    return result


def _path(
    t: Replay, base: Path, alt: Path, days: range, gaps: list[str]
) -> tuple[dict, tuple[Decimal, ...]]:
    study, plan = t.pool, t.standards
    r = study.reservation
    a, b = alt.report, base.report
    ended = a["release_ms"]
    normal, held = _positions(base), _positions(alt)
    displaced = sorted(normal.keys() - held.keys())
    added = sorted(held.keys() - normal.keys())
    changed = sorted(k for k in normal.keys() & held.keys() if normal[k] != held[k])

    # Account differences already include trades lost to the reservation. Never charge them twice.
    def total(x: dict[str, Decimal], keys: list[str]) -> Decimal:
        return sum((x[k] for k in keys), ZERO)

    idle = {
        day: r.cap_usd
        * r.daily_idle_rate
        * max(0, min((day + 1) * DAY, ended) - max(day * DAY, r.starts_ms))
        / DAY
        for day in days
    }
    if any(
        x["remaining_positions"] or x["gaps"] or x["safety_incidents"] for x in (a, b)
    ):
        gaps.append("reservation_incomplete")
    if sum(normal.values(), ZERO) != decimal(b["net_usd"]) or sum(
        held.values(), ZERO
    ) != decimal(a["net_usd"]):
        gaps.append("reservation_unreconciled")
    if (
        a["longest_holding_ms"] > plan.block_days * DAY
        or not a["fills"]
        or not a["eligible"]
        or decimal(a["participation"]) < plan.min_participation
        or a["p95_latency_ms"] is None
        or a["p95_latency_ms"] > plan.max_p95_latency_ms
        or a["shortfall_bps"] is None
        or decimal(a["shortfall_bps"]) > plan.max_shortfall_bps
        or decimal(a["max_drawdown"]) > plan.max_drawdown
        or decimal(a["tail_loss_usd"]) > plan.max_tail_loss_usd
    ):
        gaps.append("reservation_outside_limits")
    if (
        not a["release_signal"]
        or a["release_signal"] not in held
        or a["release_signal"] in normal
    ):
        gaps.append("no_beneficiary_gain")
    fees = sum(idle.values(), ZERO)
    if decimal(a["net_usd"]) - fees <= plan.operating_cost_usd_per_day * len(days):
        gaps.append("reservation_below_cash")
    delta = ()
    if all(str(day) in x["daily_usd"] for x in (a, b) for day in days):
        delta = tuple(
            decimal(a["daily_usd"][str(day)])
            - decimal(b["daily_usd"][str(day)])
            - idle[day]
            for day in days
        )
    else:
        gaps.append("unpaired_days")
    return {
        "idle_ms": ended - r.starts_ms,
        "released_ms": ended,
        "release_signal": a["release_signal"],
        "reason": "first_signal" if a["release_signal"] else "expiry",
        "idle_cost_usd": fmt(fees),
        "displaced": displaced,
        "displaced_pnl_usd": fmt(total(normal, displaced)),
        "gained": added,
        "gained_pnl_usd": fmt(total(held, added)),
        "changed": changed,
        "changed_pnl_usd": fmt(total(held, changed) - total(normal, changed)),
        "delta_fees_usd": fmt(decimal(a["fees_usd"]) - decimal(b["fees_usd"])),
        "delta_funding_usd": fmt(decimal(a["funding_usd"]) - decimal(b["funding_usd"])),
        "delta_net_usd": fmt(sum(delta, ZERO)) if delta else None,
    }, delta


def compare(
    tape: Replay,
    baseline: tuple[Path, Path],
    alternate: tuple[Path, ...],
    primary: dict,
) -> dict[str, Any]:
    plan = tape.standards
    r = tape.pool.reservation
    result = {
        "preference": r.key,
        "beneficiary": r.strategy,
        "cap_usd": fmt(r.cap_usd),
        "activation_allowed": False,
        "default_usd": "0",
    }
    if not r.cap_usd:
        return {**result, "outcome": "disabled", "identical": True, "reasons": []}
    if len(alternate) != 2:
        raise ValueError("reservation_pair_required")
    days = range(plan.evaluation_ms // DAY, (plan.end_ms - 1) // DAY + 1)
    gaps = list(primary["reasons"])
    standard, first = _path(tape, baseline[0], alternate[0], days, gaps)
    stressed, adverse = _path(tape, baseline[1], alternate[1], days, gaps)
    lower = (
        paired_lower_bound(first, plan.block_days, comparisons=plan.comparisons)
        if first
        else None
    )
    if lower is None or lower <= plan.min_daily_gain_usd:
        gaps.append("reservation_lower_bound")
    if not adverse or sum(adverse, ZERO) <= plan.min_daily_gain_usd * len(adverse):
        gaps.append("reservation_stress")
    if len(first) < 2 or sum(first, ZERO) - max(first) <= plan.min_daily_gain_usd * (
        len(first) - 1
    ):
        gaps.append("reservation_best_day")
    return {
        **result,
        "base": standard,
        "adverse": stressed,
        "lower_95_usd": fmt(lower) if lower is not None else None,
        "outcome": "keep_zero" if gaps else "review_only",
        "reasons": sorted(set(gaps)),
    }
