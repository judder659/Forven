"""Isolated asset-target experiment. Pure event folding, no production adapter.

One book covers one simulated account and coin. It never writes a trade, a
probation result or an exchange order. Signed units are positive for buys.
Price-weighted value and fees are positive for either side. Funding is signed.
An internal transfer to carry is a movement of inventory, never a fill.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_DOWN, localcontext
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, model_validator

from forven.portfolio.execution import Fill
from forven.portfolio.models import (
    Amount,
    Batch,
    Frozen,
    Key,
    Millis,
    Number,
    Positive,
    Scope,
    encode,
    identity,
)
from forven.portfolio.sizing import ZERO, fmt


class Leg(Frozen):
    trade_id: Key
    strategy_id: Key
    signed_units: Number
    value_usd: Amount
    fees_usd: Number = ZERO
    funding_usd: Number = ZERO


class Seed(Frozen):
    scope: Scope
    asset: Key
    step: Positive
    tick: Positive
    minimum_usd: Positive
    generation: Millis
    legs: tuple[Leg, ...]
    carry: Number = ZERO

    @model_validator(mode="after")
    def isolated(self) -> Seed:
        if self.scope.network != "simulation" or self.scope.wallet == "unknown":
            raise ValueError("simulation_only")
        if len({leg.trade_id for leg in self.legs}) != len(self.legs):
            raise ValueError("duplicate_leg")
        if self.carry % self.step or any(
            not leg.signed_units
            or leg.signed_units % self.step
            or not leg.value_usd
            or leg.trade_id == "carry"
            for leg in self.legs
        ):
            raise ValueError("invalid_inventory")
        return self


class Change(Frozen):
    request_id: Key
    trade_id: Key
    strategy_id: Key
    signed_units: Number
    kind: Literal["exit", "entry", "carry"]
    limit: Positive | None = None
    expires_ms: Millis | None = None
    approved_generation: Millis | None = None
    asset: Key | None = None
    scope_id: Key | None = None
    # The proposal is evidence, never authority on its own. Retain the
    # original batch so replay can independently reproduce the approval.
    origin: Batch | None = None
    intent_id: Key | None = None


def approved(batch: Batch, intent_id: str, trade_id: str) -> Change:
    """Read an individually feasible simulated order from the same allocator used by A."""
    from forven.portfolio.allocation import allocate

    if batch.snapshot.scope.network != "simulation" or batch.mode not in {
        "replay",
        "rehearsal",
        "paper",
        "shadow",
    }:
        raise ValueError("simulation_only")
    decision = next((d for d in allocate(batch) if d.intent_id == intent_id), None)
    if not decision or decision.outcome != "proposed":
        raise ValueError("individual_authorization_required")
    return Change(
        request_id=decision.decision_id,
        trade_id=trade_id,
        strategy_id=decision.strategy_id,
        signed_units=decision.signed_delta,
        kind="entry",
        limit=decision.worst_price,
        expires_ms=decision.expires_ms,
        approved_generation=batch.snapshot.generation,
        asset=decision.asset,
        scope_id=batch.snapshot.scope.key,
        origin=batch,
        intent_id=decision.intent_id,
    )


class Request(Frozen):
    kind: Literal["request"] = "request"
    event_id: Key
    generation: Millis
    as_of_ms: Millis
    venue_units: Number
    limit: Positive
    changes: tuple[Change, ...]


class Report(Frozen):
    kind: Literal["fill"] = "fill"
    order_id: Key
    fill: Fill
    funding_usd: Number = ZERO


class Terminal(Frozen):
    kind: Literal["terminal"] = "terminal"
    event_id: Key
    order_id: Key
    cumulative: Amount
    venue_units: Number


class Stop(Frozen):
    kind: Literal["stop"] = "stop"
    event_id: Key
    generation: Millis
    order_id: Key
    trade_id: Key
    # A replacement is acknowledged before the old order is retired.
    replaces: Key | None = None


class Observation(Frozen):
    kind: Literal["observation"] = "observation"
    event_id: Key
    generation: Millis
    state: Literal["disconnect", "operator_reconciled", "stop_retired"]
    venue_units: Number | None = None
    stop_id: Key | None = None


Event = Annotated[
    Request | Report | Terminal | Stop | Observation, Field(discriminator="kind")
]
_EVENTS = TypeAdapter(tuple[Event, ...])


class Plan(Frozen):
    phase: Literal[
        "hold", "working", "reduce", "flatten", "increase", "carry", "settle_carry"
    ]
    current: Number
    working: Number
    target: Number
    order_units: Number
    allocations: tuple[tuple[str, Number], ...] = ()
    reason: Key | None = None


class Attribution(Frozen):
    fill_id: Key
    trade_id: Key
    signed_units: Number
    value_usd: Positive
    fee_usd: Number
    funding_usd: Number


def shares(
    weights: dict[str, Decimal], units: Decimal, step: Decimal
) -> dict[str, Decimal]:
    """Largest remainder by lot, stable trade ID as the final tie break."""
    if not weights or step <= ZERO or units <= ZERO or units % step:
        raise ValueError("invalid_lots")
    if any(weight <= ZERO or weight % step for weight in weights.values()):
        raise ValueError("invalid_weight")
    lots = {key: int(weight / step) for key, weight in sorted(weights.items())}
    total = sum(lots.values())
    count = int(units / step)
    if count > total:
        raise ValueError("overfill")
    assigned = {key: divmod(count * weight, total) for key, weight in lots.items()}
    extra = sorted(lots, key=lambda key: (-assigned[key][1], key))[
        : count - sum(q for q, _ in assigned.values())
    ]
    winners = set(extra)
    return {
        key: (q + int(key in winners)) * step
        for key, (q, _) in assigned.items()
        if q or key in winners
    }


def attribute(
    weights: dict[str, Decimal], step: Decimal, event: Report
) -> tuple[Attribution, ...]:
    """Conserve quantity, value, net fees and funding to the exact decimal remainder."""
    direction = 1 if all(q > 0 for q in weights.values()) else -1
    if any(direction * q <= 0 for q in weights.values()):
        raise ValueError("opposing_fills_require_separate_execution")
    fill = event.fill
    amounts = shares({key: abs(q) for key, q in weights.items()}, fill.units, step)
    left_fee = fees = fill.fee_usd - fill.rebate_usd
    left_funding = event.funding_usd
    credits = []

    def split_money(total: Decimal, weight: Decimal) -> Decimal:
        quantum = Decimal(1).scaleb(min(-18, total.as_tuple().exponent))
        with localcontext() as context:
            context.prec = 96
            return (total * weight / fill.units).quantize(quantum, rounding=ROUND_DOWN)

    for idx, (key, qty) in enumerate(amounts.items()):
        last = idx == len(amounts) - 1
        fee = left_fee if last else split_money(fees, qty)
        fund = left_funding if last else split_money(event.funding_usd, qty)
        credits.append(
            Attribution(
                fill_id=fill.fill_id,
                trade_id=key,
                signed_units=direction * qty,
                value_usd=fill.price * qty,
                fee_usd=fee,
                funding_usd=fund,
            )
        )
        left_fee -= fee
        left_funding -= fund
    if (
        sum((c.signed_units for c in credits), ZERO) != direction * fill.units
        or sum((c.value_usd for c in credits), ZERO) != fill.price * fill.units
        or sum((c.fee_usd for c in credits), ZERO) != fees
        or sum((c.funding_usd for c in credits), ZERO) != event.funding_usd
    ):
        raise ValueError("conservation_failed")
    return tuple(credits)


@dataclass
class Book:
    seed: Seed
    generation: int = field(init=False)
    legs: dict[str, Leg] = field(init=False)
    carry: Decimal = field(init=False)
    working: dict[str, dict[str, Decimal]] = field(default_factory=dict, init=False)
    orders: dict[str, Request] = field(default_factory=dict, init=False)
    stops: dict[str, str] = field(default_factory=dict, init=False)
    receipts: list[Attribution] = field(default_factory=list, init=False)
    consumed: set[str] = field(default_factory=set, init=False)
    consumed_intents: set[str] = field(default_factory=set, init=False)
    unmatched: set[str] = field(default_factory=set, init=False)
    conflicts: set[str] = field(default_factory=set, init=False)
    cumulative: dict[str, Decimal] = field(default_factory=dict, init=False)
    events: list[Event] = field(default_factory=list, init=False)
    seen: dict[str, str] = field(default_factory=dict, init=False)
    incident: str | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.seed = Seed.model_validate(self.seed)
        self.generation = self.seed.generation
        self.legs = {leg.trade_id: leg for leg in self.seed.legs}
        self.carry = self.seed.carry

    @property
    def current(self) -> Decimal:
        return self.carry + sum((leg.signed_units for leg in self.legs.values()), ZERO)

    @property
    def outstanding(self) -> Decimal:
        return sum((q for order in self.working.values() for q in order.values()), ZERO)

    def _authorized(self, changes: list[Change], at_ms: int) -> bool:
        """Reprice one coherent batch against this exact asset book."""
        from forven.portfolio.allocation import allocate

        origin = changes[0].origin
        if (
            origin is None
            or origin.mode == "observe"
            or origin.snapshot.scope != self.seed.scope
            or origin.snapshot.as_of_ms > at_ms
            or origin.snapshot.generation != self.generation
            or any(c.origin != origin for c in changes)
        ):
            return False
        market = next(
            (m for m in origin.snapshot.markets if m.asset == self.seed.asset), None
        )
        if not market or (market.step, market.tick, market.minimum_usd) != (
            self.seed.step,
            self.seed.tick,
            self.seed.minimum_usd,
        ):
            return False
        actual = {
            (trade_id, leg.strategy_id): leg.signed_units
            for trade_id, leg in self.legs.items()
            if leg.signed_units
        }
        recorded = {}
        carry = ZERO
        for exposure in origin.snapshot.exposures:
            if exposure.asset != self.seed.asset:
                continue
            units = exposure.units if exposure.side == "long" else -exposure.units
            if exposure.kind == "carry":
                carry += units
            elif (
                exposure.kind == "pending"
                or not exposure.trade_id
                or (exposure.trade_id, exposure.strategy_id) in recorded
            ):
                return False
            else:
                recorded[exposure.trade_id, exposure.strategy_id] = units
        if actual != recorded or carry != self.carry:
            return False
        decisions = {
            d.decision_id: d for d in allocate(origin) if d.outcome == "proposed"
        }
        for change in changes:
            proof = decisions.get(change.request_id)
            if (
                not proof
                or change.intent_id != proof.intent_id
                or change.intent_id in self.consumed_intents
                or change.strategy_id != proof.strategy_id
                or change.asset != proof.asset
                or change.signed_units != proof.signed_delta
                or change.limit != proof.worst_price
                or change.expires_ms != proof.expires_ms
            ):
                return False
        return True

    def plan(self, request: Request) -> Plan:
        current, working = self.current, self.outstanding
        changes = sorted(request.changes, key=lambda c: c.trade_id)
        # A replay of a working request must not add its original units to the
        # remaining quantity a second time.
        fresh = [c for c in changes if c.request_id not in self.consumed]
        delta = sum((c.signed_units for c in fresh), ZERO)
        target = current + working + delta

        def hold(reason: str) -> Plan:
            return Plan(
                phase="hold",
                current=current,
                working=working,
                target=target,
                order_units=0,
                reason=reason,
            )

        if request.generation != self.generation:
            return hold("generation_changed")
        if abs(current - request.venue_units) >= self.seed.step:
            return hold("position_mismatch")
        if not changes or request.limit % self.seed.tick:
            return hold("invalid_terms")
        if len({c.trade_id for c in changes}) != len(changes) or len(
            {c.request_id for c in changes}
        ) != len(changes):
            return hold("duplicate_leg")
        if len(fresh) != len(changes):
            if self.working and not fresh:
                return Plan(
                    phase="working",
                    current=current,
                    working=working,
                    target=target,
                    order_units=0,
                )
            return hold("consumed_request")
        if any(not c.signed_units or c.signed_units % self.seed.step for c in changes):
            return hold("invalid_lots")
        if any(c.kind == "exit" for c in changes):
            # Urgent exits have priority. An entry is never netted internally
            # against an exit and must be repriced and authorized afterward.
            changes = [c for c in changes if c.kind == "exit"]
            changes = [
                c for c in changes if c.signed_units * changes[0].signed_units > 0
            ]
        if len({c.kind for c in changes}) != 1 or any(
            c.signed_units * changes[0].signed_units <= 0 for c in changes
        ):
            return hold("individual_execution_required")
        kind = changes[0].kind
        if self.incident:
            return hold(self.incident)
        if self.working and (
            kind != "exit"
            or any(
                c.trade_id in order for c in changes for order in self.working.values()
            )
        ):
            return hold("outstanding_order")
        for change in changes:
            leg = self.legs.get(change.trade_id)
            qty = change.signed_units
            if kind == "exit":
                if (
                    not leg
                    or leg.strategy_id != change.strategy_id
                    or qty * leg.signed_units >= 0
                    or abs(qty) > abs(leg.signed_units)
                ):
                    return hold("exit_not_owned")
            elif kind == "carry":
                if change.trade_id != "carry" or qty != -self.carry:
                    return hold("carry_changed")
            else:
                if (
                    leg
                    or change.trade_id == "carry"
                    or change.scope_id != self.seed.scope.key
                    or change.asset != self.seed.asset
                    or change.approved_generation != self.generation
                    or not change.expires_ms
                    or request.as_of_ms >= change.expires_ms
                    or not change.limit
                    or (request.limit - change.limit) * qty > 0
                ):
                    return hold("authorization_changed")
                if abs(qty) * request.limit < self.seed.minimum_usd:
                    return hold("individual_minimum")
        if kind == "entry" and not self._authorized(changes, request.as_of_ms):
            return hold("authorization_changed")
        delta = sum((c.signed_units for c in changes), ZERO)
        direction = 1 if delta > 0 else -1
        amount = abs(delta)
        phase = "increase"
        if current * delta < 0:
            phase = "flatten" if amount >= abs(current) else "reduce"
            amount = min(amount, abs(current))
        if kind == "carry":
            phase = "settle_carry"
        if amount * request.limit < self.seed.minimum_usd and not (
            current * delta < 0 and amount == abs(current)
        ):
            if kind == "exit":
                phase = "carry"
            else:
                return hold("below_minimum")
        if not amount or amount % self.seed.step:
            return hold("untradeable_residual")
        split = shares(
            {c.trade_id: abs(c.signed_units) for c in changes}, amount, self.seed.step
        )
        units = ZERO if phase == "carry" else amount * direction
        return Plan(
            phase=phase,
            current=current,
            working=working,
            target=target,
            order_units=units,
            allocations=tuple((k, direction * q) for k, q in split.items()),
            reason="recheck_remainder"
            if abs(delta) != amount or len(changes) != len(fresh)
            else None,
        )

    def _move(
        self, key: str, strategy: str, qty: Decimal, credit: Attribution | None
    ) -> None:
        if key == "carry":
            self.carry += qty
            return
        leg = self.legs.get(key) or Leg(
            trade_id=key, strategy_id=strategy, signed_units=0, value_usd=0
        )
        after = leg.signed_units + qty
        if leg.signed_units * qty < 0:
            value = leg.value_usd * abs(after) / abs(leg.signed_units)
        else:
            value = leg.value_usd + (credit.value_usd if credit else ZERO)
        self.legs[key] = Leg(
            trade_id=key,
            strategy_id=strategy,
            signed_units=after,
            value_usd=value,
            fees_usd=leg.fees_usd + (credit.fee_usd if credit else ZERO),
            funding_usd=leg.funding_usd + (credit.funding_usd if credit else ZERO),
        )

    def _order(self, request: Request) -> None:
        plan = self.plan(request)
        if plan.phase in ("working", "hold"):
            raise ValueError(plan.reason or "already_working")
        if request.event_id in self.stops or request.event_id in self.orders:
            raise ValueError("duplicate_order")
        selected = dict(plan.allocations)
        self.consumed.update(
            c.request_id for c in request.changes if c.trade_id in selected
        )
        self.consumed_intents.update(
            c.intent_id
            for c in request.changes
            if c.kind == "entry" and c.trade_id in selected and c.intent_id
        )
        self.orders[request.event_id] = request
        if plan.phase == "carry":
            for key, qty in selected.items():
                self._move(key, self.legs[key].strategy_id, qty, None)
                self.carry -= qty
            return
        self.working[request.event_id] = selected
        self.cumulative[request.event_id] = ZERO

    def _fill(self, event: Report) -> None:
        oid, fill = event.order_id, event.fill
        if fill.at_ms > fill.received_ms or fill.price % self.seed.tick:
            raise ValueError("invalid_execution")
        stop = self.stops.get(oid)
        if stop:
            leg = self.legs[stop]
            if not leg.signed_units:
                raise ValueError("stop_already_flat")
            offered = {stop: -leg.signed_units}
            preferred = {stop: leg.strategy_id}
        else:
            offered = self.working.get(oid)
            if not offered:
                raise ValueError("unknown_order")
            request = self.orders[oid]
            if fill.at_ms < request.as_of_ms:
                raise ValueError("fill_before_send")
            preferred = {c.trade_id: c.strategy_id for c in request.changes}
            if (fill.price - request.limit) * next(iter(offered.values())) > 0:
                self.incident = "execution_outside_limit"
        credits = attribute(offered, self.seed.step, event)
        # Validate the whole vector before mutating any leg.
        for credit in credits:
            leg = self.legs.get(credit.trade_id)
            if leg and (
                not leg.signed_units
                or leg.signed_units * (leg.signed_units + credit.signed_units) < 0
            ):
                raise ValueError("exit_race")
        before = self.current
        for credit in credits:
            key = credit.trade_id
            self._move(key, preferred[key], credit.signed_units, credit)
            self.receipts.append(credit)
            offered[key] -= credit.signed_units
            if not offered[key]:
                del offered[key]
        self.cumulative[oid] = self.cumulative.get(oid, ZERO) + fill.units
        if stop:
            # A fill during replacement invalidates both stop sizes. The old
            # and new IDs stay known until affirmative cancel receipts arrive.
            self.incident = "stop_fired"
        elif not offered:
            del self.working[oid]
        if self.current != before + sum((c.signed_units for c in credits), ZERO):
            raise AssertionError("inventory_not_conserved")

    def _observe(self, event: Observation) -> None:
        if event.state == "disconnect":
            self.incident = "disconnected"
            return
        if event.state == "stop_retired":
            if event.stop_id not in self.stops:
                raise ValueError("stop_unknown")
            del self.stops[event.stop_id]
            return
        if (
            event.venue_units is None
            or abs(event.venue_units - self.current) >= self.seed.step
            or self.working
            or self.unmatched
            or any(not self.legs[k].signed_units for k in self.stops.values())
        ):
            raise ValueError("reconciliation_incomplete")
        self.incident = None

    def apply(self, event: Event) -> bool:
        """Accept receipts while disconnected. Never retry a working request."""
        if isinstance(event, Report):
            key = "fill:" + event.fill.fill_id
            digest = identity(
                event.order_id,
                event.funding_usd,
                event.fill.model_dump(mode="json", exclude={"received_ms"}),
            )
        else:
            key = "event:" + event.event_id
            digest = identity(event)
        if key in self.seen:
            if self.seen[key] != digest and digest not in self.conflicts:
                self.conflicts.add(digest)
                self.unmatched.add(key)
                self.incident = "identity_conflict"
                self.events.append(event)
                self.generation += 1
            return False
        with localcontext() as ctx:
            ctx.prec = 96
            if isinstance(event, Request):
                self._order(event)
            elif isinstance(event, Report):
                try:
                    self._fill(event)
                except ValueError as error:
                    # Preserve the unmatched evidence. No automatic correction
                    # and no fictional allocation to the surviving strategies.
                    self.incident = str(error)
                    self.unmatched.add(key)
            elif isinstance(event, Terminal):
                if (
                    event.order_id not in self.cumulative
                    or self.cumulative[event.order_id] != event.cumulative
                    or abs(self.current - event.venue_units) >= self.seed.step
                ):
                    self.incident = "terminal_mismatch"
                else:
                    self.working.pop(event.order_id, None)
            elif event.generation != self.generation:
                raise ValueError("generation_changed")
            elif isinstance(event, Stop):
                if (
                    event.order_id in self.stops
                    or event.order_id in self.orders
                    or event.order_id in self.cumulative
                    or event.trade_id not in self.legs
                    or not self.legs[event.trade_id].signed_units
                    or (
                        event.replaces is not None
                        and self.stops.get(event.replaces) != event.trade_id
                    )
                ):
                    raise ValueError("invalid_stop")
                self.stops[event.order_id] = event.trade_id
            else:
                self._observe(event)
        self.seen[key] = digest
        self.events.append(event)
        self.generation += 1
        return True

    def export(self) -> str:
        return encode(
            {
                "version": 1,
                "seed": self.seed,
                "events": self.events,
                "digest": identity(self.seed, self.events),
            }
        )

    @classmethod
    def restore(cls, archive: str) -> Book:
        import json

        raw = json.loads(archive)
        if (
            not isinstance(raw, dict)
            or set(raw) != {"version", "seed", "events", "digest"}
            or raw["version"] != 1
            or raw["digest"] != identity(raw["seed"], raw["events"])
        ):
            raise ValueError("archive_changed")
        book = cls(Seed.model_validate(raw["seed"]))
        for event in _EVENTS.validate_python(raw["events"]):
            book.apply(event)
        return book

    def totals(self) -> dict:
        return {
            "current": fmt(self.current),
            "working": fmt(self.outstanding),
            "carry": fmt(self.carry),
            "generation": self.generation,
            "incident": self.incident,
            "fill_count": len({r.fill_id for r in self.receipts}),
            "legs": [self.legs[k].model_dump(mode="json") for k in sorted(self.legs)],
            "fills": [row.model_dump(mode="json") for row in self.receipts],
            "fees_usd": fmt(sum((r.fee_usd for r in self.receipts), ZERO)),
            "funding_usd": fmt(sum((r.funding_usd for r in self.receipts), ZERO)),
            "value_usd": fmt(sum((r.value_usd for r in self.receipts), ZERO)),
        }
