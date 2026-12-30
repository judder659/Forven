"""Whitelisted pilot status. An authenticated view cannot be used as a command."""

from __future__ import annotations
from typing import TYPE_CHECKING, Literal
from pydantic import StrictBool

from forven.exchange.pool_live.authority import Digest, Seal, Trust
from forven.portfolio.ledger import Conflict
from forven.exchange.pool_live.transport import Network
from forven.portfolio import (
    pool_ledger as ledger,
    pool_protection as stops,
    pool_lifecycle as life,
    pool_rollout as rollout,
    ownership,
)
from forven.portfolio.models import (
    Frozen,
    Key,
    Millis,
    Amount,
    Positive,
    Number,
    Side,
    identity,
)
from forven.portfolio.pool_models import Measure, Decision
from forven.portfolio.sizing import ZERO

if TYPE_CHECKING:
    from forven.exchange.pool_live.coordinator import Step
    from forven.exchange.pool_live.session import Session
    from forven.exchange.pool_live.stream import Stream


class Allocation(Frozen):
    strategy: Key
    units: Number
    charges: Number
    funding: Number


class Activity(Frozen):
    at_ms: Millis
    kind: ledger.Kind
    asset: Key
    units: Number
    price: Positive | None
    charges: Number
    funding: Number
    strategies: tuple[Key, ...]
    allocations: tuple[Allocation, ...]


def recent(s: Session) -> tuple[Activity, ...]:
    receipts = []
    by_leg = {}
    for row in s.c.execute(
        """SELECT payload FROM pool_postings WHERE account=?
        ORDER BY occurred_ms DESC,event_id DESC LIMIT 12""",
        (s.p.account,),
    ):
        p = ledger.Posting.model_validate_json(row[0])
        for x in p.parts:
            if x.leg not in by_leg:
                owner = s.c.execute(
                    "SELECT detail FROM pool_legs WHERE account=? AND leg_id=?",
                    (s.p.account, x.leg),
                ).fetchone()
                if not owner:
                    raise Conflict("missing_allocation")
                by_leg[x.leg] = ledger.Leg.model_validate_json(owner[0]).spec.strategy
        receipts.append(
            Activity(
                at_ms=p.occurred_ms,
                kind=p.kind,
                asset=p.asset,
                units=p.venue_units,
                price=p.price,
                charges=sum((x.fee for x in p.parts), ZERO),
                funding=sum((x.funding for x in p.parts), ZERO),
                strategies=tuple(by_leg[x.leg] for x in p.parts),
                allocations=tuple(
                    Allocation(
                        strategy=by_leg[x.leg],
                        units=x.delta,
                        charges=x.fee,
                        funding=x.funding,
                    )
                    for x in p.parts
                ),
            )
        )
    return tuple(receipts)


class Leg(Frozen):
    strategy: Key
    asset: Key
    side: Side
    units: Positive
    entry: Positive
    stop: Positive
    target: Positive | None
    leverage: Positive | None
    net: Number | None
    fees: Number
    funding: Number
    due_ms: Millis | None


class Market(Frozen):
    asset: Key
    long: Amount
    short: Amount
    venue: Number | None
    leverage: Positive | None
    mark: Positive | None
    stop: Positive | None
    confirmation_ms: Millis | None
    deadline_ms: Millis | None
    covered: StrictBool
    stress: Amount | None
    margin: Amount | None
    after_long_exit: Number
    after_short_exit: Number


class Strategy(Frozen):
    strategy: Key
    asset: Key
    stage: Key
    required: Millis
    credited: Millis
    tier: Positive | None
    holds: tuple[Key, ...]
    consent_until_ms: Millis | None
    reviewed: StrictBool
    consent_used: StrictBool


class Choice(Frozen):
    strategy: Key
    at_ms: Millis
    decision: Key
    fit: Key
    reasons: tuple[Key, ...]
    tier: Positive | None
    normal: Amount | None
    requested: Amount | None
    minimum: Amount | None
    exit_value: Amount | None
    loss: Amount | None
    side: Side
    units: Amount | None
    initial: Amount | None
    forward: Amount | None
    costs: Amount | None
    stop: Positive | None
    min_exit: Positive | None

    @classmethod
    def build(cls, d: Decision, at: int) -> Choice:
        n = d.fit.normal
        chosen = d.fit.selected
        shown = chosen or n
        return cls(
            strategy=d.strategy,
            at_ms=at,
            decision=d.status,
            fit=d.fit.status,
            reasons=d.reasons or d.fit.reasons,
            tier=chosen.tier if chosen else None,
            normal=n.notional if n else None,
            requested=chosen.notional if chosen else None,
            minimum=n.min_entry if n else None,
            exit_value=shown.exit_notional if shown else None,
            loss=shown.stress if shown else None,
            side=d.side,
            units=shown.units if shown else None,
            initial=shown.initial if shown else None,
            forward=shown.forward if shown else None,
            costs=shown.cost_per_unit * shown.units if shown else None,
            stop=shown.stop if shown else None,
            min_exit=shown.min_exit if shown else None,
        )


class PairReview(Frozen):
    long: Key
    short: Key
    amount: Positive
    mark: Positive
    digest: Digest


class Card(Frozen):
    packet: Digest
    release: Digest
    session: Digest
    at_ms: Millis
    epoch: Millis
    prior_revision: Millis
    scope: Digest
    prior_state: Key
    book: Digest
    incident: Key | None
    first_observation_ms: Millis | None
    previous_request: Digest | None
    previous_result: Key | None
    exceptional_risk: dict[Digest, Digest]
    matches: dict[Key, PairReview] = {}


class Display(Frozen):
    card: Card
    version: Literal[1] = 1
    network: Network
    account: Digest
    session: Digest
    packet: Digest
    build: Digest
    at_ms: Millis
    state: ownership.Posture
    active: StrictBool
    incident: Key | None
    blockers: tuple[Key, ...]
    last_result: Key | None
    controls_ms: Millis | None
    lease_until_ms: Millis | None
    watch_ms: Millis | None
    watch_until_ms: Millis | None
    outstanding_funding: Millis
    observation_ms: Millis | None
    observation_kind: Literal["full", "recovery", "unobserved"]
    feed_ms: Millis | None
    feed_current: StrictBool
    connected: StrictBool
    gaps: Millis
    request_room: Millis
    days: Millis
    eligible_signals: Millis
    max_loss: Positive
    max_stress: Positive
    due_count: Millis
    effective_ms: Millis
    expires_ms: Millis
    protect_until_ms: Millis
    pending: StrictBool
    equity: Positive | None
    available: Amount | None
    checks: tuple[Measure, ...]
    markets: tuple[Market, ...]
    legs: tuple[Leg, ...]
    roster: tuple[Strategy, ...]
    choices: tuple[Choice, ...]
    activity: tuple[Activity, ...]

    @property
    def key(self) -> str:
        return identity("hl-display-v1", self)


class Published(Frozen):
    view: Display
    seal: Seal


def snapshot(
    s: Session,
    stream: Stream,
    step: Step | None,
    *,
    card: Card,
    blockers: tuple[str, ...],
    choices: tuple[Choice, ...],
    result: str | None,
    room: int,
) -> Display:
    now = s.clock()
    net = stream.status(now)
    account = s.p.account
    state, incident = s.c.execute(
        "SELECT state,incident FROM pool_owners WHERE account=?", (account,)
    ).fetchone()
    active = rollout.active(s.c, account)
    v = step.cut.view if step else None
    marks = v.marks if v else {}
    book = ledger.legs(s.c, account)
    due = dict(
        s.c.execute("SELECT leg_id,due_ms FROM pool_exits WHERE account=?", (account,))
    )
    legs = tuple(
        Leg(
            strategy=x.spec.strategy,
            asset=x.spec.asset,
            side=x.spec.side,
            units=x.units,
            entry=x.entry,
            stop=x.spec.stop,
            target=x.spec.target,
            leverage=x.spec.strategy_leverage,
            net=x.net(marks[x.spec.asset]) if x.spec.asset in marks else None,
            fees=x.fees,
            funding=x.funding,
            due_ms=due.get(k),
        )
        for k, x in book.items()
        if x.units
    )
    markets = []
    for asset in s.p.routes:
        proof = stops.current(s.c, account, asset)
        risk = (
            next((x for x in step.frame.risk.coins if x.asset == asset), None)
            if step and step.frame
            else None
        )
        long = sum(
            (x.units for x in legs if x.asset == asset and x.side == "long"), ZERO
        )
        short = sum(
            (x.units for x in legs if x.asset == asset and x.side == "short"), ZERO
        )
        markets.append(
            Market(
                stress=risk.stress if risk else None,
                margin=risk.margin if risk else None,
                after_long_exit=-short,
                after_short_exit=long,
                asset=asset,
                long=long,
                short=short,
                venue=v.positions.get(asset) if v else None,
                leverage=v.leverage.get(asset) if v else None,
                mark=marks.get(asset),
                stop=proof.stop.trigger if proof and proof.stop else None,
                confirmation_ms=proof.confirmed_ms if proof else None,
                deadline_ms=proof.deadline if proof else None,
                covered=bool(
                    v
                    and stops.verified(s.c, account, asset)
                    and ledger.signed(book, asset) == v.positions.get(asset)
                ),
            )
        )
    roster = []
    for c in s.m.cohort:
        a = life.get(s.c, account, c.tracking.strategy)
        roster.append(
            Strategy(
                strategy=c.tracking.strategy,
                asset=c.tracking.asset,
                stage=a.stage if a else "paper",
                required=c.tracking.policy.required_cycles,
                credited=a.credited if a else 0,
                tier=a.pinned if a else None,
                holds=a.holds if a else ("qualification_required",),
                consent_until_ms=a.grant.expires_ms if a and a.grant else None,
                consent_used=bool(a and a.grant and a.grant.used_intent),
                reviewed=c.tracking.key in card.exceptional_risk,
            )
        )
    return Display(
        card=card,
        network=s.network,
        session=s.id,
        packet=s.key,
        build=s.build,
        account=account,
        at_ms=now,
        state=state,
        active=bool(active and active.key == s.release),
        incident=incident,
        blockers=tuple(dict.fromkeys(blockers)),
        last_result=result,
        controls_ms=s._pulse_ms or None,
        watch_ms=s._watch_ms or None,
        watch_until_ms=s._watch_until_ms or None,
        outstanding_funding=s.c.execute(
            "SELECT COUNT(*) FROM hl_offset_funding WHERE proof IS NULL"
        ).fetchone()[0],
        lease_until_ms=s.lease.seal.expires_ms if s.lease else None,
        observation_ms=v.at_ms if v else None,
        observation_kind="unobserved"
        if not step
        else "recovery"
        if step.cut.recovery
        else "full",
        feed_ms=net["mark_ms"],
        feed_current=net["current"],
        connected=net["reconciled"],
        gaps=net["gaps"],
        request_room=room,
        days=len(s.packet.study.days),
        eligible_signals=len(s.packet.study.signals),
        max_loss=s.p.max_loss_usd,
        max_stress=s.p.stress_fraction,
        due_count=len(due),
        effective_ms=s.p.start_ms,
        expires_ms=s.p.expires_ms,
        protect_until_ms=s.m.protect_until_ms,
        pending=ownership.pending(s.c, account),
        equity=v.collateral.equity if v else None,
        available=v.collateral.available if v else None,
        checks=step.frame.risk.checks if step and step.frame else (),
        markets=tuple(markets),
        legs=legs,
        roster=tuple(roster),
        choices=choices,
        activity=recent(s),
    )


def verify(
    view: Published,
    trust: Trust,
    now: int,
    *,
    packet: str | None = None,
    build: str | None = None,
) -> Display:
    v = view.view
    view.seal.check(trust, "display", v.key, now)
    if (
        not v.at_ms <= view.seal.issued_ms <= now < v.at_ms + 5000
        or view.seal.expires_ms > v.at_ms + 5000
        or v.network != trust.target.network
        or v.account != trust.target.account.key
        or packet
        and v.packet != packet
        or build
        and v.build != build
        or v.session != v.card.session
        or v.card.packet != v.packet
        or v.card.scope != v.account
        or v.card.prior_state != v.state
        or v.card.incident != v.incident
        or not 0 <= v.at_ms - v.card.at_ms <= 1000
    ):
        raise Conflict("display_scope_mismatch")
    return v
