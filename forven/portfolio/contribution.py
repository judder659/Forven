"""Operator-only leave-family-out and capacity replays from a validated tape."""

from __future__ import annotations

import argparse
import json
import math
import statistics
from collections import defaultdict
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

from forven.portfolio.history import DAY, Replay
from forven.portfolio.models import EntryIntent
from forven.portfolio.replay import Simulator
from forven.portfolio.scorecard import paired_lower_bound
from forven.portfolio.sizing import ZERO, fmt


def _path(tape: Replay, omit: str | None, capacity: bool, stress: bool) -> dict:
    arm = tape.standards.primary if tape.standards else "constrained"
    state = Simulator(tape, arm, adverse=stress)
    peaks = defaultdict(Decimal)
    marks = {}
    daily_prices = defaultdict(dict)
    peak_beta = None
    missing_factor = 0
    missing = 0
    initial = ZERO
    seen = set()

    def hold(i: EntryIntent) -> str | None:
        nonlocal missing
        if omit and i.family == omit:
            return "family_omitted"
        if capacity:
            q = i.first_quote
            if (
                not q
                or not q.actionable
                or q.received_ms > i.known_ms
                or i.known_ms - q.at_ms > frame.batch.policy.max_age_ms
            ):
                missing += 1
                return "capacity_unknown"
            size = q.ask_units if i.side == "long" else q.bid_units
            if (q.ask - q.bid) * 20000 > 4 * (
                q.ask + q.bid
            ) or size < i.full_units * i.stage_fraction:
                return "capacity_filtered"
        return None

    state.research_hold = hold
    for frame in tape.frames:
        state.step(frame)
        now = frame.batch.snapshot.as_of_ms
        buckets = defaultdict(Decimal)
        factor = ZERO
        complete = True
        day = now // DAY
        for m in frame.batch.snapshot.markets:
            daily_prices[m.asset][day] = m.mark
            if m.asset == "BTC":
                marks[now // DAY] = m.mark
        for p in state.positions:
            risk = p.units * (
                abs(p.price - p.stop)
                + p.intent.fees_per_unit
                + p.intent.slip_per_unit
                + p.intent.funding_per_unit
            )
            # Estimate market exposure from prior paired days only. A missing
            # beta makes this snapshot unknown, including when other legs hedge.
            asset = p.intent.asset
            if asset == "BTC":
                beta = Decimal(1)
            else:
                prices = daily_prices[asset]
                window = [
                    d
                    for d in range(day - 30, day)
                    if d in marks and d - 1 in marks and d in prices and d - 1 in prices
                ]
                x = [marks[d] / marks[d - 1] - 1 for d in window]
                y = [prices[d] / prices[d - 1] - 1 for d in window]
                beta = None
                if len(x) >= 20:
                    mean = sum(x) / len(x)
                    denom = sum((v - mean) ** 2 for v in x)
                    if denom:
                        beta = sum((u - mean) * v for u, v in zip(x, y)) / denom
            if beta is None:
                complete = False
            else:
                factor += beta * p.sign * p.units * daily_prices[asset][day]
            if p.decision_id not in seen:
                seen.add(p.decision_id)
                initial += risk
            for key in (
                "all",
                "asset/" + p.intent.asset,
                "side/" + p.intent.side,
                "cluster/" + p.intent.cluster,
            ):
                buckets[key] += risk
                peaks[key] = max(peaks[key], buckets[key])
        if not complete:
            missing_factor += 1
        elif state.positions:
            peak_beta = max(peak_beta or ZERO, abs(factor))
    r = state.finish().report
    daily = {int(k): Decimal(v) for k, v in r["daily_usd"].items()}
    series = [daily[d] for d in sorted(daily)]
    up, down = [x for x in series if x > 0], [x for x in series if x < 0]
    tail = sorted(series)[: math.ceil(0.05 * len(series))]
    worst = sorted(
        (float(x / marks[d - 1] - 1), float(daily[d]))
        for d, x in marks.items()
        if d in daily and d - 1 in marks
    )
    worst = worst[: math.ceil(0.1 * len(worst))]
    correlation = None
    if len(worst) >= 5:
        x, y = zip(*worst)
        if len(set(x)) > 1 and len(set(y)) > 1:
            correlation = statistics.correlation(x, y)
    keys = (
        "initial_usd",
        "net_usd",
        "max_drawdown",
        "fees_usd",
        "funding_usd",
        "turnover_usd",
        "gaps",
        "safety_incidents",
        "remaining_positions",
        "longest_holding_ms",
        "fills",
        "suppressed",
    )
    return {
        **{k: r[k] for k in keys},
        "daily": daily,
        "peak_stop_usd": dict(peaks),
        "peak_abs_btc_beta_usd": peak_beta,
        "unknown_factor_snapshots": missing_factor,
        "unknown_capacity": missing,
        "net_per_initial_risk": Decimal(r["net_usd"]) / initial if initial else None,
        "worst_btc_decile_correlation": correlation,
        "mean_up_day_usd": statistics.mean(up) if up else None,
        "mean_down_day_usd": statistics.mean(down) if down else None,
        "hit_rate": len(up) / len(series) if series else None,
        "expected_shortfall_usd": max(ZERO, -statistics.mean(tail)) if tail else None,
        "worst_week_usd": min(
            (sum(series[i : i + 7]) for i in range(len(series) - 6)), default=None
        ),
    }


def compare(tape: Replay) -> dict[str, Any]:
    """Every decision and exit is recomputed. A gated opportunity cannot become a fill."""
    groups = sorted({i.family for f in tape.frames for i in f.batch.intents})
    plan = tape.standards
    block = plan.block_days if plan else 7
    trials = max(len(groups) + 1, plan.comparisons if plan else 1)
    expected = set(tape.expected_scans)
    actual = {f.batch.snapshot.as_of_ms for f in tape.frames}
    days = set(
        range(
            (plan.evaluation_ms if plan else min(actual)) // DAY,
            ((plan.end_ms - 1) if plan else max(actual)) // DAY + 1,
        )
    )
    issues = []
    if tape.provenance != "prospective" or not plan:
        issues.append("exploratory")
    if tape.signal_basis != "raw_triggers" or any(
        f.reconstructed or f.watcher_down for f in tape.frames
    ):
        issues.append("incomplete_triggers")
    if expected != actual or days != {t // DAY for t in actual}:
        issues.append("missing_schedule")
    if plan and len(days) < plan.min_blocks * block:
        issues.append("insufficient_blocks")
    if tape.adverse_fee_bps < 2 * tape.fee_bps:
        issues.append("cost_stress_insufficient")
    comparisons = []
    with localcontext() as ctx:
        ctx.prec = 48
        base, adverse = (_path(tape, None, False, s) for s in (False, True))
        for group in [*groups, None]:
            other, stress = (
                _path(tape, group, group is None, s) for s in (False, True)
            )
            a, b, c, d = (
                (base, other, adverse, stress)
                if group
                else (other, base, stress, adverse)
            )
            reasons = list(issues)
            for p in (a, b, c, d):
                if (
                    set(p["daily"]) != days
                    or p["gaps"]
                    or p["safety_incidents"]
                    or p["remaining_positions"]
                    or p["unknown_capacity"]
                    or p["longest_holding_ms"] > block * DAY
                ):
                    reasons.append("incomplete_or_unsafe")
            if a["fills"] == 0:
                reasons.append("no_fills")
            if plan and (
                Decimal(a["max_drawdown"]) > plan.max_drawdown
                or (a["expected_shortfall_usd"] or ZERO) > plan.max_tail_loss_usd
            ):
                reasons.append("risk_limit")
            lower = None
            if all(set(x["daily"]) == days for x in (a, b, c, d)):
                delta = tuple(a["daily"][day] - b["daily"][day] for day in sorted(days))
                lower = paired_lower_bound(delta, block, comparisons=trials)
            stressed = Decimal(c["net_usd"]) - Decimal(d["net_usd"])
            if (
                lower is None
                or lower <= (plan.min_daily_gain_usd if plan else ZERO)
                or stressed <= 0
            ):
                reasons.append("advantage_unproven")
            comparisons.append(
                dict(
                    family=group,
                    comparison="family" if group else "capacity_filter",
                    delta_usd=Decimal(a["net_usd"]) - Decimal(b["net_usd"]),
                    mean_incremental_daily_return=(
                        Decimal(a["net_usd"]) - Decimal(b["net_usd"])
                    )
                    / (len(days) * Decimal(a["initial_usd"]))
                    if all(set(p["daily"]) == days for p in (a, b))
                    else None,
                    adverse_delta_usd=stressed,
                    adjusted_lower_daily_usd=lower,
                    reasons=sorted(set(reasons)),
                    counterfactual=other,
                    stress=stress,
                )
            )
    return dict(
        authority="research_only",
        tape=tape.run_id,
        block_days=block,
        trials=trials,
        baseline=base,
        adverse=adverse,
        comparisons=comparisons,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tape", type=Path)
    args = parser.parse_args()
    print(
        json.dumps(
            compare(Replay.model_validate_json(args.tape.read_bytes())),
            default=fmt,
            allow_nan=False,
        )
    )


if __name__ == "__main__":
    main()
