"""Conservative, linear risk pools. No fill or surviving hedge grants offset credit."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from forven.portfolio.models import (
    EntryIntent,
    Exposure,
    Market,
    PolicySnapshot,
    PortfolioSnapshot,
)
from forven.portfolio.sizing import ZERO


@dataclass(frozen=True)
class Book:
    limits: dict[str, Decimal]
    used: dict[str, Decimal]
    open_usd: Decimal
    reserved_usd: Decimal
    forward_usd: Decimal
    probation_usd: Decimal
    signed: dict[str, Decimal]

    def headroom(self) -> dict[str, Decimal]:
        return {
            key: max(ZERO, cap - self.used.get(key, ZERO))
            for key, cap in self.limits.items()
        }

    def overages(self) -> tuple[str, ...]:
        return tuple(
            sorted(
                key
                for key, cap in self.limits.items()
                if self.used.get(key, ZERO) > cap
            )
        )


def charges(
    subject: Exposure | EntryIntent,
    market: Market,
    policy: PolicySnapshot,
    *,
    entry_risk: Decimal,
    forward: Decimal,
    notional: Decimal,
    margin: Decimal,
    qty: Decimal,
) -> dict[str, Decimal]:
    """One unit for an intent or its entire outstanding obligation for a leg."""
    downside = max(entry_risk, forward)
    disaster = downside + notional * policy.watcher_fraction
    if market.disaster_stop:
        sign = 1 if subject.side == "long" else -1
        # Do not grant a favorable disaster stop or count the stop move twice.
        move = max(ZERO, sign * (market.mark - market.disaster_stop)) * qty
        costs = (
            subject.remaining_cost_usd
            if isinstance(subject, Exposure)
            else (
                subject.fees_per_unit + subject.slip_per_unit + subject.funding_per_unit
            )
            * qty
        )
        disaster = max(disaster, move + costs)
    charges_by_key = {
        "total": entry_risk,
        "daily": forward,
        "drawdown": forward,
        "margin": margin,
        "gross": notional,
        # An independent worst case for each side also covers a hedge exiting first.
        f"signed:{market.asset}:{subject.side}": notional,
        "gap": downside + notional * policy.gap_fraction,
        "watcher": disaster,
        f"strategy_notional:{subject.strategy_id}": notional,
    }
    for group in policy.pools:
        if getattr(subject, group.dimension) == group.value:
            charges_by_key[group.key] = downside
    return charges_by_key


def measure(snapshot: PortfolioSnapshot, policy: PolicySnapshot) -> Book:
    """Entry loss, additional marked loss and pending loss have distinct origins."""
    limits = {
        "total": policy.total_usd * policy.drawdown_scale,
        "daily": snapshot.equity_usd - snapshot.daily_floor_usd,
        "drawdown": snapshot.equity_usd - snapshot.drawdown_floor_usd,
        "margin": policy.margin_usd,
        "gross": policy.gross_usd,
        "gap": policy.stress_usd,
        "watcher": policy.stress_usd,
        **{p.key: p.limit_usd for p in policy.pools},
    }
    markets = {m.asset: m for m in snapshot.markets}
    for asset in markets:
        for side in ("long", "short"):
            limits[f"signed:{asset}:{side}"] = policy.signed_asset_usd
    used: dict[str, Decimal] = defaultdict(Decimal)
    signed: dict[str, Decimal] = defaultdict(Decimal)
    open_risk = reserved = probation = ZERO
    for leg in snapshot.exposures:
        market = markets[leg.asset]
        sign = 1 if leg.side == "long" else -1
        at_entry = (
            max(ZERO, sign * (leg.entry - leg.stop)) * leg.units
            + leg.remaining_cost_usd
        )
        forward = (
            max(ZERO, sign * (market.mark - leg.stop)) * leg.units
            + leg.remaining_cost_usd
        )
        if leg.kind == "pending":
            at_entry = forward = max(at_entry, leg.reserved_risk_usd or ZERO)
            reserved += at_entry
        else:
            open_risk += at_entry
            signed[leg.asset] += sign * leg.units
        if leg.stage == "probation":
            probation += at_entry
        for name, amount in charges(
            leg,
            market,
            policy,
            entry_risk=at_entry,
            forward=forward,
            notional=leg.units * max(market.upper_price, leg.entry),
            margin=leg.margin_usd,
            qty=leg.units,
        ).items():
            used[name] += amount
    return Book(
        limits, dict(used), open_risk, reserved, used["daily"], probation, dict(signed)
    )


def signed_extremes(
    existing: Decimal, changes: tuple[Decimal, ...]
) -> tuple[Decimal, Decimal]:
    return (
        existing + sum((min(ZERO, d) for d in changes), ZERO),
        existing + sum((max(ZERO, d) for d in changes), ZERO),
    )
