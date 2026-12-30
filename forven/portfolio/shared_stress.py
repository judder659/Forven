"""Exact current-mark losses shared by entry admission and operator views."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from forven.portfolio.sizing import ONE, ZERO, decimal, positive


@dataclass(frozen=True)
class Leg:
    asset: str
    sign: int
    quantity: Decimal
    basis: Decimal
    stop: Decimal
    forward: Decimal
    costs: Decimal
    trigger: Decimal | None
    decimals: int | None


def leg(position: Mapping[str, Any], cost_bps: Decimal) -> Leg:
    asset = str(position.get("asset") or "").strip().upper()
    sign = {"long": 1, "short": -1}.get(str(position.get("direction") or "").lower())
    if not asset or not sign:
        raise ValueError("exposure_unknown")
    notional = positive(position["notional_usd"])
    qty = positive(position.get("units", notional))
    basis = positive(position.get("mark_price", notional / qty))
    risk = decimal(position.get("forward_risk_usd", position.get("risk_usd")))
    if risk < ZERO:
        raise ValueError("negative_risk")
    stop = positive(position.get("stop_price", basis - sign * risk / qty))
    if sign * (basis - stop) <= ZERO:
        raise ValueError("stop_crossed")
    costs = max(
        decimal(position.get("remaining_cost_usd", 0)),
        max(notional, qty * basis) * cost_bps / 10000,
    )
    forward = max(risk, sign * (basis - stop) * qty) + costs
    trigger = position.get("emergency_trigger")
    return Leg(
        asset,
        sign,
        qty,
        basis,
        stop,
        forward,
        costs,
        positive(trigger) if trigger else None,
        position.get("size_decimals"),
    )


def measure(
    positions: Sequence[Mapping[str, Any]],
    *,
    gap_pct: object = "0.5",
    slip_pct: object = "10",
    cost_bps: object = 0,
) -> dict[str, dict[str, Decimal]]:
    """Sum adverse outcomes on each side, including offsetting strategy legs."""
    gap = decimal(gap_pct) / 100
    slip = decimal(slip_pct) / 100
    cost = decimal(cost_bps)
    if not ZERO <= gap < ONE or not ZERO <= slip < ONE or cost < ZERO:
        raise ValueError("invalid_stress")
    groups: dict[str, list[Leg]] = defaultdict(list)
    for position in positions:
        item = leg(position, cost)
        groups[item.asset].append(item)
    result = {}
    for coin, legs in groups.items():
        metrics = dict.fromkeys(
            ("forward", "outage", "adverse", "long", "short", "legs"), ZERO
        )
        for sign, side in ((1, "long"), (-1, "short")):
            own = [x for x in legs if x.sign == sign]
            if not own:
                continue
            extreme = min if sign == 1 else max
            trigger = extreme(x.stop for x in own) * (ONE - sign * gap)
            for item in own:
                if item.trigger is not None:
                    trigger = extreme(trigger, item.trigger)
            from forven.portfolio.pool_risk import price_grid

            for item in own:
                if item.decimals is not None:
                    trigger = price_grid(trigger, item.decimals, up=sign < 0)
            fill = trigger * (ONE - sign * slip)
            for item in own:
                metrics["legs"] += ONE
                metrics[side] += item.quantity * item.basis
                metrics["forward"] += item.forward
                outage = sign * (item.basis - trigger) * item.quantity + item.costs
                adverse = sign * (item.basis - fill) * item.quantity + item.costs
                metrics["outage"] += max(outage, item.forward)
                metrics["adverse"] += max(adverse, item.forward)
        result[coin] = metrics
    return result


def exit_paths(book: Sequence[Mapping[str, Any]], cfg: Mapping[str, Any]) -> None:
    """Check every distinct net reachable by removing any subset of these legs."""
    minimum = positive(cfg["live_pool_exit_min_usd"])
    gap = positive(cfg["live_pool_disaster_gap_pct"]) / 100
    slip = positive(cfg["live_pool_stop_slip_pct"]) / 100
    nets = {ZERO}
    low = min(positive(p["mark_price"]) for p in book)
    for p in book:
        qty = positive(p["units"])
        sign = {"long": 1, "short": -1}[p["direction"]]
        if sign == 1:
            trigger = positive(p["stop_price"]) * (ONE - gap)
            if p.get("emergency_trigger"):
                trigger = min(trigger, positive(p["emergency_trigger"]))
            low = min(low, trigger * (ONE - slip))
        elif p.get("target_price"):
            low = min(low, positive(p["target_price"]))
        else:
            low = min(low, positive(p["mark_price"]) * Decimal("0.80"))
        nets |= {net + sign * qty for net in nets}
        if len(nets) > 65536:
            raise ValueError("exit_paths_unverified")
    if any(net and abs(net) * low < minimum for net in nets):
        raise ValueError(
            "exit_below_minimum: cannot protect a surviving net after a leg exits"
        )
