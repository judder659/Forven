"""Independent, reproducible sizing checks against synthetic linear positions.

Run `python -m scripts.verify_portfolio_bounds` from an isolated source copy.
No profile, network, private data or execution adapter is required. The audit
recomputes obligations from the original inputs, outside the allocator.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from random import Random

from forven.portfolio.allocation import allocate
from forven.portfolio.examples import account, batch, intent, markets, policy
from forven.portfolio.models import (
    AllocationDecision,
    Batch,
    EntryIntent,
    Exposure,
    Pool,
    VenuePosition,
)

SEED = 20261223
BATCHES = 3000
METHODS = ("constrained", "equal", "sequential")
MARKETS = {market.asset: market for market in markets()}


def signal(rng: Random, index: int) -> EntryIntent:
    name = rng.choice(("A17", "B04", "DX"))
    base = intent(name)
    market = MARKETS[base.asset]
    lots = {"A17": 1300, "B04": 250, "DX": 2500}[name]
    return intent(
        name,
        strategy_id=f"S{index}",
        family=rng.choice(("a", "b")),
        full_units=market.step * (1 + Decimal(rng.randrange(lots * 10)) / 10),
        full_risk_usd=Decimal(rng.randrange(2500) + 1) / 100,
        liquidity_units=market.step * rng.randrange(lots),
        strategy_cap_usd=Decimal(rng.randrange(50000)) / 100 + 1,
        stop=base.stop + Decimal(rng.randrange(10)) / 10 * market.tick,
        slip_per_unit=base.fees_per_unit * rng.randrange(101) / 100,
    )


def prior_positions() -> tuple[Exposure, Exposure]:
    opened = Exposure(
        key="existing",
        trade_id="filled",
        asset="ETH",
        side="long",
        strategy_id="prior",
        family="b",
        cluster="eth",
        stage="probation",
        units=".01",
        entry="2050",
        stop="1930",
        margin_usd="20.50",
        remaining_cost_usd=".10",
        protected=True,
    )
    pending = Exposure.model_validate(
        {
            **opened.model_dump(),
            "key": "pending",
            "kind": "pending",
            "trade_id": None,
            "units": ".006",
            "margin_usd": "12.30",
            "remaining_cost_usd": ".06",
            "reservation_id": "in-flight",
            "reserved_risk_usd": "1.00",
        }
    )
    return opened, pending


def audit(original: Batch, decisions: tuple[AllocationDecision, ...]) -> None:
    snapshot, bounds = original.snapshot, original.policy
    signals = {s.intent_id: s for s in original.intents}
    assert len(decisions) == len(signals) == len(original.intents)
    assert set(signals) == {d.intent_id for d in decisions}
    slots = risk = gross = Decimal(0)
    groups: dict[str, Decimal] = defaultdict(Decimal)
    signed: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    for decision in decisions:
        request = signals[decision.intent_id]
        market = MARKETS[request.asset]
        units = decision.approved_units
        assert (decision.outcome == "proposed") == (units > 0)
        if not units:
            assert (
                decision.risk_usd == decision.margin_usd == decision.signed_delta == 0
            )
            continue
        short = request.side == "short"
        stop = market.tick * (request.stop / market.tick).to_integral_value(
            rounding=ROUND_CEILING if short else ROUND_FLOOR
        )
        loss = units * (
            abs(request.worst_price - stop)
            + request.fees_per_unit
            + request.funding_per_unit
            + request.slip_per_unit
        )
        value = units * market.upper_price
        assert (
            loss
            == decision.risk_usd
            <= min(request.full_risk_usd * request.stage_fraction, bounds.per_order_usd)
        )
        assert (
            units % market.step == 0
            and units * request.worst_price >= market.minimum_usd
        )
        assert units <= min(
            request.liquidity_units, request.full_units * request.stage_fraction
        )
        assert decision.margin_usd == value <= request.strategy_cap_usd  # 1x fixtures
        assert decision.signed_delta == (-units if short else units)
        risk += loss
        gross += value
        slots += request.stage_fraction
        signed[request.asset, request.side] += value
        for pool in bounds.pools:
            if getattr(request, pool.dimension) == pool.value:
                groups[pool.key] += loss

    # A pre-existing excess may hold the entire book. It must not permit any addition.
    if not gross:
        return
    forward = risk
    if snapshot.exposures:
        # Independently computed from the two ETH legs above at a $2,000 mark.
        # Open: $1.30 initial, $0.80 forward. Pending reserves the full $1.
        risk += Decimal("2.30")
        forward += Decimal("1.80")
        gross += Decimal("32.80")
        signed["ETH", "long"] += Decimal("32.80")
        for key in ("asset:ETH", "family:b", "stage:probation"):
            groups[key] += Decimal("2.30")
    assert risk <= bounds.total_usd * bounds.drawdown_scale
    assert forward <= snapshot.equity_usd - max(
        snapshot.daily_floor_usd, snapshot.drawdown_floor_usd
    )
    assert gross <= min(bounds.margin_usd, bounds.gross_usd)
    assert (
        risk + gross * max(bounds.watcher_fraction, bounds.gap_fraction)
        <= bounds.stress_usd
    )
    assert not bounds.require_slots or slots <= snapshot.free_slots
    assert all(groups[p.key] <= p.limit_usd for p in bounds.pools)
    assert max(signed.values()) <= bounds.signed_asset_usd


def verify() -> dict[str, dict[str, int]]:
    if not __debug__:
        raise RuntimeError(
            "Verification requires Python assertions. Disable optimization."
        )
    rng = Random(SEED)
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    dimensions = (
        ("family", "b"),
        ("stage", "probation"),
        ("asset", "ETH"),
        ("side", "short"),
    )
    for index in range(BATCHES):
        method = METHODS[index % len(METHODS)]
        snapshot = account(
            free_slots=Decimal(rng.randrange(33)) / 4,
            daily_floor_usd=1000 - Decimal(rng.randrange(2400)) / 100,
            drawdown_floor_usd=1000 - Decimal(rng.randrange(4200)) / 100,
        )
        pools = tuple(
            Pool(
                dimension=dimension,
                value=value,
                limit_usd=Decimal(rng.randrange(1200)) / 100,
            )
            for dimension, value in dimensions
        )
        limits = policy(
            total_usd=Decimal(rng.randrange(2500)) / 100,
            per_order_usd=Decimal(rng.randrange(1500)) / 100,
            margin_usd=Decimal(rng.randrange(70000)) / 100,
            gross_usd=Decimal(rng.randrange(98000)) / 100,
            signed_asset_usd=Decimal(rng.randrange(48000)) / 100,
            stress_usd=Decimal(rng.randrange(15500)) / 100,
            pools=pools,
            allocation=method,
            drawdown_scale=rng.choice((".5", "1", ".75")),
            require_slots=rng.choice((True, False)),
        )
        signals = [signal(rng, i) for i in range(rng.randrange(1, 24))]
        shuffled = signals.copy()
        rng.shuffle(shuffled)
        committed = snapshot.model_copy(
            update={
                "exposures": prior_positions(),
                "positions": (VenuePosition(asset="ETH", signed_units=".01"),),
            }
        )
        for state, portfolio in (("flat", snapshot), ("committed", committed)):
            original = batch(*signals, policy=limits, snapshot=portfolio)
            decisions = allocate(original)
            try:
                assert decisions == allocate(
                    batch(*shuffled, policy=limits, snapshot=portfolio)
                )
                audit(original, decisions)
            except AssertionError as error:
                raise AssertionError(
                    f"Seed {SEED}, batch {index}, {method}, {state}"
                ) from error
            counts[f"{state}_{method}"].update(d.outcome for d in decisions)
    assert all(c["proposed"] and c["skipped"] for c in counts.values())
    assert all(counts[f"committed_{method}"]["held"] for method in METHODS)
    return {name: dict(values) for name, values in counts.items()}


if __name__ == "__main__":
    print(json.dumps(verify(), sort_keys=True, indent=2))
