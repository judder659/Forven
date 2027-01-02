"""Transactional batch claims and a final, writer-specific effect boundary.

No callback performs remote I/O in a write transaction. A possibly transmitted
claim is never reissued. Reconciliation is the only way to release it.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from forven.exchange.pool_adapter import Lease, RecordingVenue

from pydantic import StrictBool

from forven.live_pool import admit, collar
from forven.portfolio import pool_lifecycle as life
from forven.portfolio import pool_protection as protection
from forven.portfolio import pool_rollout as rollout
from forven.portfolio.ledger import Conflict, event
from forven.portfolio.models import (
    Amount,
    Batch,
    Exposure,
    Fraction,
    Frozen,
    Key,
    Market,
    Millis,
    Number,
    Positive,
    Quote,
    encode,
    identity,
)
from forven.portfolio.ownership import (
    Writer,
    advance,
    atomic,
    authorize,
    pending,
)
from forven.portfolio.pool_ledger import Leg, LegSpec, legs, signed
from forven.portfolio.pool_models import (
    Collateral,
    Decision,
    Preference,
    Route,
    Settings,
)
from forven.portfolio.pool_risk import price_grid
from forven.portfolio.sizing import ZERO


class Boundary(Frozen):
    account: Key
    epoch: int
    generation: int
    observed_ms: Millis
    heartbeat_ms: Millis
    nonce_ms: Millis
    signer: Key
    feed_ok: StrictBool
    no_foreign_orders: StrictBool
    no_gaps: StrictBool
    reserve_for_protection: StrictBool
    # Verified readback, per coin. No auto-increase or inferred leverage.
    cross_leverage: dict[Key, Positive]
    positions: dict[Key, Number]
    quotes: dict[Key, Quote]
    decisions: dict[Key, life.Access]
    runtime: rollout.Runtime | None = None
    collateral: Collateral | None = None


class Due(Frozen):
    leg: Key
    units: Positive
    due_ms: Millis


class Wire(Frozen):
    scope: Key
    epoch: int
    signer: Key
    client_id: Key
    intent: Key
    asset: Key
    effect: Literal["open", "exit", "flatten"]
    side: Literal["buy", "sell"]
    units: Positive
    limit: Positive
    stop: Positive | None
    reduce_only: StrictBool
    leverage: Positive
    expires_ms: Millis
    evidence: Key
    tif: Literal["Ioc"] = "Ioc"

    @property
    def delta(self) -> Decimal:
        return self.units if self.side == "buy" else -self.units


class Reopen(Frozen):
    batch: Batch
    settings: Settings
    runtime: rollout.Runtime
    stress: Amount


class Claim(Frozen):
    wire: Wire
    step: Positive
    policy: Key
    batch: Key
    proof: Key
    market: Market
    route: Route
    start: LegSpec | None = None
    due: tuple[Due, ...] = ()
    continuing: StrictBool = False
    prior_net: Number
    increase: StrictBool
    reference: Positive
    max_ioc: Fraction
    minimum: Positive
    small_route: Key | None = None
    reopening: Reopen | None = None


class Reservation(Frozen):
    scope: Key
    generation: int
    batch: Key
    decisions: tuple[Decision, ...]
    wires: tuple[Wire, ...]


def order(conn: sqlite3.Connection, scope: str, intent: str) -> sqlite3.Row:
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute(
        "SELECT * FROM pool_orders WHERE account=? AND intent=?", (scope, intent)
    ).fetchone()
    if not row:
        raise Conflict("order_not_owned")
    return row


def insert(
    conn: sqlite3.Connection, writer: Writer, claim: Claim, generation: int, now: int
) -> None:
    w = claim.wire
    if w.scope != writer.account or w.epoch != writer.epoch or not now < w.expires_ms:
        raise Conflict("invalid_claim")
    key = claim.start.key if claim.start else claim.due[0].leg
    added = conn.execute(
        """INSERT INTO pool_orders(account,intent,client_id,epoch,generation,state,asset,
                        leg_id,effect,claim,filled) VALUES(?,?,?,?,?,'reserved',?,?,?,?,'0')
                        ON CONFLICT DO NOTHING""",
        (
            writer.account,
            w.intent,
            w.client_id,
            w.epoch,
            generation,
            w.asset,
            key,
            w.effect,
            encode(claim),
        ),
    )
    if not added.rowcount:
        raise Conflict("intent_already_claimed")
    event(
        conn,
        writer.account,
        identity("reserved", w.intent),
        "reserved",
        w.intent,
        now,
        now,
        {"claim": claim},
    )


def validate_boundary(
    conn: sqlite3.Connection,
    writer: Writer,
    boundary: Boundary,
    now: int,
    generation: int,
    *,
    new_risk: bool,
) -> sqlite3.Row:
    owner = authorize(conn, writer, now, version=generation)
    if (
        boundary.account != writer.account
        or boundary.epoch != writer.epoch
        or boundary.generation != generation
        or boundary.signer != writer.signer
        or not 0 <= now - boundary.observed_ms <= 1000
        or not 0 <= now - boundary.nonce_ms <= 1000
        or not boundary.no_foreign_orders
        or not boundary.no_gaps
        or not boundary.feed_ok
    ):
        raise Conflict("unverified_boundary")
    assets = legs(conn, writer.account)
    if any(
        signed(assets, coin) != boundary.positions.get(coin)
        for coin in set(boundary.positions) | {x.spec.asset for x in assets.values()}
    ):
        raise Conflict("independent_position_mismatch")
    if new_risk and (
        not boundary.reserve_for_protection
        or protection.alarms(
            conn,
            writer.account,
            now,
            heartbeat=boundary.heartbeat_ms,
            feed_current=boundary.feed_ok,
        )
        or any(
            not protection.verified(conn, writer.account, coin, now=now)
            for coin in boundary.positions
        )
    ):
        raise Conflict("protection_not_ready")
    return owner


def exposure(leg: Leg, market: Market, covered: bool) -> Exposure:
    s = leg.spec
    return Exposure(
        key=s.key,
        strategy_id=s.strategy,
        asset=s.asset,
        side=s.side,
        family=s.family,
        cluster=s.cluster,
        stage=s.stage,
        units=leg.units,
        entry=leg.entry,
        stop=s.stop,
        margin_usd=market.upper_price * leg.units / market.coin_leverage,
        remaining_cost_usd=s.cost_per_unit * leg.units,
        kind="carry" if s.carry else "open",
        protected=covered,
        trade_id=s.key,
    )


def remaining_schedules(
    book: dict[str, Leg], markets: dict[str, Market]
) -> dict[str, tuple[Decimal, ...]]:
    """Project outstanding ladder rungs from actual lots, never requested lots."""
    from forven.portfolio.sizing import floor_lots

    schedules = {}
    for key, leg in book.items():
        if not leg.spec.partial_exits:
            if len(leg.spec.exits) > 1:
                raise Conflict("exit_schedule_unavailable")
            continue
        step = markets[leg.spec.asset].step
        partials = tuple(
            floor_lots(leg.opened * f, step) for f in leg.spec.partial_exits
        )
        rungs = (*partials, leg.opened - sum(partials, ZERO))
        if min(rungs) <= ZERO:
            raise Conflict("partial_exit_untradeable")
        prior = leg.closed
        remaining = []
        for rung in rungs:
            applied = min(prior, rung)
            prior -= applied
            if applied < rung:
                remaining.append(rung - applied)
        if sum(remaining, ZERO) != leg.units:
            raise Conflict("exit_schedule_changed")
        schedules[key] = tuple(remaining)
    return schedules


def guard_exit_due(leg: Leg, batch: Batch, now: int) -> str | None:
    r = leg.spec.rules
    if (
        r
        and r.max_holding_ms
        and leg.opened_ms is not None
        and now - leg.opened_ms >= r.max_holding_ms
    ):
        return "time"
    if (
        r
        and r.exit_on_opposite
        and any(
            i.strategy_id == leg.spec.strategy
            and i.asset == leg.spec.asset
            and i.side != leg.spec.side
            and i.source == "scanner"
            and i.known_ms <= now < i.expires_ms
            and i.bar_ms >= (leg.opened_ms or 0)
            for i in batch.intents
        )
    ):
        return "signal"
    return None


def check_collateral(batch: Batch, settings: Settings, boundary: Boundary) -> None:
    s = batch.snapshot
    if not boundary.collateral:
        raise Conflict("collateral_unverified")
    room = boundary.collateral.capacity(
        boundary.account,
        s.as_of_ms,
        s.equity_usd,
        boundary.positions,
        {m.asset: m.mark for m in s.markets},
        boundary.cross_leverage,
    )
    if room != (
        s.equity_usd if settings.venue_room_usd is None else settings.venue_room_usd
    ):
        raise Conflict("collateral_changed")


def _check_book(
    conn: sqlite3.Connection,
    scope: str,
    batch: Batch,
    boundary: Boundary,
    settings: Settings,
) -> None:
    check_collateral(batch, settings, boundary)
    book = legs(conn, scope)
    markets = {m.asset: m for m in batch.snapshot.markets}
    if any(x.spec.asset not in markets for x in book.values()):
        raise Conflict("incomplete_market_coverage")
    if settings.remaining_exits != remaining_schedules(book, markets):
        raise Conflict("exit_schedule_changed")
    if {x.key: x for x in batch.snapshot.exposures} != {
        k: exposure(
            x, markets[x.spec.asset], protection.verified(conn, scope, x.spec.asset)
        )
        for k, x in book.items()
    }:
        raise Conflict("journal_changed")
    if any(
        m.asset not in boundary.positions
        or m.coin_leverage != boundary.cross_leverage.get(m.asset)
        or m.quote != boundary.quotes.get(m.asset)
        for m in markets.values()
    ):
        raise Conflict("market_changed")
    if protection.virtual_triggers(
        book, {k: m.mark for k, m in markets.items()}
    ) or any(guard_exit_due(leg, batch, boundary.observed_ms) for leg in book.values()):
        raise Conflict("exit_due")


def check_reopen(
    conn: sqlite3.Connection, writer: Writer, claim: Claim, boundary: Boundary, now: int
) -> None:
    """No implicit permission to reopen on an exit, including at the recording sink."""
    proof = claim.reopening
    if (
        not proof
        or proof.runtime != boundary.runtime
        or not boundary.reserve_for_protection
        or not 0 <= now - boundary.heartbeat_ms < 60_000
        or not claim.route.can_reopen
        or not claim.route.protection_verified
        or not claim.route.recovery_verified
    ):
        raise Conflict("exit_authority_changed")
    check_collateral(proof.batch, proof.settings, boundary)
    release = rollout.check_entry(
        conn,
        writer,
        boundary.runtime,
        proof.batch,
        proof.settings,
        (),
        now,
        reopening=True,
        continuing=claim.continuing,
    )
    if (
        proof.stress > release.max_loss_usd
        or claim.wire.units * claim.market.upper_price
        > proof.batch.snapshot.equity_usd * proof.settings.limits.order_notional
        or release.routes.get(claim.wire.asset) != identity(claim.route)
        or release.leverage.get(claim.wire.asset) != claim.wire.leverage
    ):
        raise Conflict("reopening_exceeds_authority")


def check_depth(wires: tuple[Wire, ...], boundary: Boundary) -> None:
    """A batch cannot simultaneously consume one top-of-book quantity twice."""
    used: dict[tuple[str, str], Decimal] = {}
    for wire in wires:
        key = wire.asset, wire.side
        used[key] = used.get(key, ZERO) + wire.units
        q = boundary.quotes.get(wire.asset)
        if not q or used[key] > (q.ask_units if wire.side == "buy" else q.bid_units):
            raise Conflict("depth_consumed")


def check_wire(wire: Wire, claim: Claim, boundary: Boundary, now: int) -> None:
    """Last price, side, precision, quantity, signer, leverage and depth check."""
    m = claim.market
    q = boundary.quotes.get(wire.asset)
    buy = wire.side == "buy"
    if (
        wire != claim.wire
        or wire.scope != boundary.account
        or wire.signer != boundary.signer
        or wire.epoch != boundary.epoch
        or now >= wire.expires_ms
        or wire.asset != m.asset
        or wire.units % claim.step
        or wire.leverage != boundary.cross_leverage.get(wire.asset)
        or wire.limit != price_grid(wire.limit, claim.route.size_decimals, up=not buy)
        or wire.stop
        and wire.stop != price_grid(wire.stop, claim.route.size_decimals, up=not buy)
        or wire.asset not in boundary.positions
        or not q
        or not q.actionable
        or q != m.quote
        or not q.at_ms <= q.received_ms <= now <= q.at_ms + 1000
        or (
            q.ask > wire.limit or q.ask_units < wire.units
            if buy
            else q.bid < wire.limit or q.bid_units < wire.units
        )
    ):
        raise Conflict("wire_changed")
    old = boundary.positions[wire.asset]
    sign = 1 if buy else -1
    if (
        not claim.route.margin_supported
        or not claim.route.recovery_verified
        or not claim.route.protection_verified
        or wire.leverage > min(claim.route.max_leverage, 3)
        or wire.leverage != m.coin_leverage
        or wire.leverage < 1
        or wire.leverage % 1
        or claim.route.asset != wire.asset
        or claim.route.revision != m.revision
        or claim.max_ioc > Decimal(".02")
        or sign * (wire.limit - claim.reference) > claim.reference * claim.max_ioc
        or claim.step != Decimal(1).scaleb(-claim.route.size_decimals)
        or claim.step != m.step
        or wire.limit > m.upper_price
    ):
        raise Conflict("wire_outside_mandate")
    if wire.effect == "open":
        if (
            not claim.start
            or claim.start.stop != wire.stop
            or wire.stop is None
            or sign * (m.mark - wire.stop) <= 0
        ):
            raise Conflict("wire_stop_changed")
        low = min(wire.limit, claim.reference, m.mark)
    else:
        low = min(wire.limit, m.mark, q.bid)
    if wire.units * low < max(m.minimum_usd, claim.minimum, Decimal(10)):
        if (
            wire.effect == "open"
            or not wire.reduce_only
            or claim.increase
            or not claim.due
            or old + wire.delta
            or not claim.route.allows_residual(wire.units)
            or claim.small_route
            != identity(
                "exact_small_exit",
                wire.scope,
                claim.route,
                wire.asset,
                claim.due,
                sign,
                wire.units,
                wire.limit,
                old,
                old + wire.delta,
            )
        ):
            raise Conflict("wire_below_minimum")
    if (
        old != claim.prior_net
        or wire.reduce_only
        and (old * wire.delta >= 0 or abs(old) < wire.units)
    ):
        raise Conflict("venue_effect_changed")


def preference_for(
    conn: sqlite3.Connection, scope: str, batch: Batch, settings: Settings
) -> Preference | None:
    proposal = rollout.active(conn, scope)
    if (
        not proposal
        or not proposal.reservation
        or not proposal.reservation.active(batch.snapshot.as_of_ms)
    ):
        return None
    r = proposal.reservation
    used = conn.execute(
        "SELECT batch FROM pool_hold_releases WHERE account=? AND preference=?",
        (scope, r.key),
    ).fetchone()
    return r if not used or used[0] == identity(batch, settings) else None


def evaluate(
    conn: sqlite3.Connection, account: str, batch: Batch, settings: Settings
) -> tuple[Decision, ...]:
    return admit(
        batch, settings, preference=preference_for(conn, account, batch, settings)
    )


@atomic
def reserve(
    conn: sqlite3.Connection,
    writer: Writer,
    batch: Batch,
    settings: Settings,
    boundary: Boundary,
    now: int,
    *,
    expected: tuple[Decision, ...],
) -> Reservation:
    """Reserve the deterministic set, under one account compare-and-swap."""
    snap = batch.snapshot
    owner = validate_boundary(
        conn, writer, boundary, now, snap.generation, new_risk=True
    )
    authorize(conn, writer, now, effect="open")
    if (
        not writer.accepts(batch)
        or owner["policy"] != identity(batch.policy, settings.limits)
        or now < snap.as_of_ms
        or now >= batch.deadline_ms
        or pending(conn, writer.account)
    ):
        raise Conflict("reservation_unavailable")
    if conn.execute(
        "SELECT 1 FROM pool_exits WHERE account=? LIMIT 1", (writer.account,)
    ).fetchone():
        raise Conflict("exit_pending")
    _check_book(conn, writer.account, batch, boundary, settings)
    preference = preference_for(conn, writer.account, batch, settings)
    decisions = evaluate(conn, writer.account, batch, settings)
    proposal = rollout.check_entry(
        conn, writer, boundary.runtime, batch, settings, decisions, now
    )
    release_expiry = min(
        owner["expires_ms"], rollout.wire_deadline(conn, proposal, now)
    )
    if decisions != expected:
        raise Conflict("preview_changed")
    requests = {i.intent_id: i for i in batch.intents}
    paths = {r.asset: r for r in settings.routes}
    markets = {m.asset: m for m in snap.markets}
    accepted = [d for d in decisions if d.status == "accepted"]
    batch_id = identity(batch, settings)
    generation = snap.generation
    wires = []
    # Validate the whole set before claiming any consent or writing a send.
    for d in accepted:
        if d.strategy not in boundary.decisions:
            raise Conflict("missing_strategy_authority")
        access = boundary.decisions[d.strategy]
        if access.policy != d.policy:
            raise Conflict("policy_changed")
        state = life.require(conn, writer, d.strategy, access, now)
        if state.stage != "exception":
            life.check_entry(
                conn,
                writer,
                access,
                d,
                settings.requests[d.intent],
                requests[d.intent],
                paths[d.asset],
                now,
            )
    released = False
    if preference:
        candidate = next(
            (
                i
                for i in batch.intents
                if preference.applies(i.strategy_id, i.result_revision, i.asset)
            ),
            None,
        )
        if candidate:
            released = bool(
                conn.execute(
                    """INSERT INTO pool_hold_releases VALUES(?,?,?,?,?)
                        ON CONFLICT DO NOTHING""",
                    (
                        writer.account,
                        preference.key,
                        batch_id,
                        candidate.intent_id,
                        now,
                    ),
                ).rowcount
            )
            if released:
                event(
                    conn,
                    writer.account,
                    identity("release_hold", preference.key),
                    "hold_released",
                    candidate.intent_id,
                    now,
                    now,
                    {"batch": batch_id, "beneficiary": preference.strategy},
                )
    if accepted or released:
        generation = advance(conn, writer, now)
    for d in accepted:
        access = boundary.decisions[d.strategy]
        i, t, m, r = (
            requests[d.intent],
            settings.requests[d.intent],
            markets[d.asset],
            paths[d.asset],
        )
        size = d.fit.selected
        state = life.check_entry(conn, writer, access, d, t, i, r, now, claim=True)
        spec = LegSpec(
            key=d.intent,
            strategy=d.strategy,
            binding=state.binding,
            asset=d.asset,
            side=d.side,
            stop=size.stop,
            family=i.family,
            cluster=i.cluster,
            stage=i.stage,
            cost_per_unit=size.cost_per_unit,
            tier=size.tier,
            strategy_leverage=i.leverage,
            target=size.target,
            exits=size.exits,
            partial_exits=t.partial_exits,
            rules=t.contract.position_rules,
        )
        w = Wire(
            scope=writer.account,
            epoch=writer.epoch,
            signer=boundary.signer,
            client_id=identity(writer.account, writer.epoch, d.intent)[:32],
            intent=d.intent,
            asset=d.asset,
            effect="open",
            side="buy" if d.side == "long" else "sell",
            units=size.units,
            limit=size.limit,
            stop=size.stop,
            reduce_only=False,
            leverage=m.coin_leverage,
            expires_ms=min(
                d.expires_ms,
                access.expires_ms,
                release_expiry,
                m.quote.at_ms + 1000,
                state.grant.expires_ms if state.grant else d.expires_ms,
            ),
            evidence=d.key,
        )
        claim = Claim(
            wire=w,
            step=m.step,
            policy=d.policy,
            batch=batch_id,
            proof=identity(access),
            market=m,
            route=r,
            start=spec,
            prior_net=boundary.positions[d.asset],
            increase=True,
            reference=t.reference,
            max_ioc=min(
                settings.limits.max_ioc, collar(abs(t.reference - i.stop) / t.reference)
            ),
            minimum=size.min_entry,
        )
        check_wire(w, claim, boundary, now)
        signal_key = identity(
            writer.account,
            i.strategy_id,
            i.result_revision,
            i.asset,
            i.side,
            i.timeframe,
            i.bar_ms,
            i.ordinal,
        )
        if not conn.execute(
            "INSERT INTO pool_signals VALUES(?,?,?) ON CONFLICT DO NOTHING",
            (writer.account, signal_key, w.intent),
        ).rowcount:
            raise Conflict("signal_already_claimed")
        insert(conn, writer, claim, generation, now)
        wires.append(w)
    check_depth(tuple(wires), boundary)
    event(
        conn,
        writer.account,
        identity("admission", batch_id),
        "admission",
        batch_id,
        snap.as_of_ms,
        now,
        {"decisions": decisions, "batch": batch, "settings": settings},
    )
    return Reservation(
        scope=writer.account,
        generation=generation,
        batch=batch_id,
        decisions=decisions,
        wires=tuple(wires),
    )


@atomic
def begin_send(
    conn: sqlite3.Connection,
    writer: Writer,
    claim_set: Reservation,
    boundary: Boundary,
    now: int,
    *,
    batch: Batch | None = None,
    settings: Settings | None = None,
) -> tuple[Wire, ...]:
    """Commit uncertainty before the only transport call. No retries on recovery."""
    entries = any(w.effect == "open" for w in claim_set.wires)
    owner = validate_boundary(
        conn, writer, boundary, now, claim_set.generation, new_risk=entries
    )
    if (
        entries
        and conn.execute(
            "SELECT 1 FROM pool_exits WHERE account=? LIMIT 1", (writer.account,)
        ).fetchone()
    ):
        raise Conflict("exit_due")
    if not claim_set.wires or claim_set.scope != writer.account:
        raise Conflict("missing_wires")
    actual = {
        r[0]
        for r in conn.execute(
            "SELECT intent FROM pool_orders WHERE account=? AND state='reserved'",
            (writer.account,),
        )
    }
    if actual != {w.intent for w in claim_set.wires} or len(actual) != len(
        claim_set.wires
    ):
        raise Conflict("partial_batch")
    if entries:
        if (
            batch is None
            or settings is None
            or not writer.accepts(batch)
            or identity(batch, settings) != claim_set.batch
            or evaluate(conn, writer.account, batch, settings) != claim_set.decisions
        ):
            raise Conflict("stale_admission")
        _check_book(conn, writer.account, batch, boundary, settings)
        rollout.check_entry(
            conn, writer, boundary.runtime, batch, settings, claim_set.decisions, now
        )
        approved = {d.intent: d for d in claim_set.decisions if d.status == "accepted"}
        if set(approved) != actual:
            raise Conflict("decisions_changed")
        requests = {i.intent_id: i for i in batch.intents}
    for w in claim_set.wires:
        row = order(conn, writer.account, w.intent)
        claim = Claim.model_validate_json(row["claim"])
        if (
            row["sent_ms"] is not None
            or row["generation"] != claim_set.generation
            or claim.batch != claim_set.batch
            or owner["policy"] != claim.policy
            and w.effect == "open"
        ):
            raise Conflict("claim_changed")
        authorize(
            conn,
            writer,
            now,
            effect=w.effect,
            increases_net=claim.increase,
            continuing_exit=claim.continuing,
        )
        check_wire(w, claim, boundary, now)
        if entries:
            d = approved[w.intent]
            access = boundary.decisions.get(d.strategy)
            if not access or identity(access) != claim.proof or d.key != w.evidence:
                raise Conflict("access_changed")
            life.check_entry(
                conn,
                writer,
                access,
                d,
                settings.requests[d.intent],
                requests[d.intent],
                claim.route,
                now,
            )
        elif claim.increase:
            validate_boundary(
                conn, writer, boundary, now, claim_set.generation, new_risk=True
            )
            check_reopen(conn, writer, claim, boundary, now)
    check_depth(claim_set.wires, boundary)
    advance(conn, writer, now)
    for w in claim_set.wires:
        conn.execute(
            "UPDATE pool_orders SET state='sending',sent_ms=? WHERE account=? AND intent=?",
            (now, writer.account, w.intent),
        )
        protection.due(conn, writer.account, w.asset, now)
        event(
            conn,
            writer.account,
            identity("sending", w.intent),
            "sending",
            w.intent,
            now,
            now,
            {
                "wire": w,
                "nonce_ms": boundary.nonce_ms,
                "generation": claim_set.generation,
            },
        )
    return claim_set.wires


def acknowledge(
    conn: sqlite3.Connection,
    writer: Writer,
    intent: str,
    now: int,
    *,
    venue_id: str | None,
    status: Literal["accepted", "unknown", "rejected", "cancel_requested"],
) -> str:
    authorize(conn, writer, now)
    row = order(conn, writer.account, intent)
    if row["sent_ms"] is None:
        raise Conflict("not_sent")
    if row["terminal_ms"] is not None:
        return "terminal"
    if (
        venue_id
        and row["venue_id"]
        and row["venue_id"] != venue_id
        or status == "accepted"
        and not venue_id
        or venue_id
        and conn.execute(
            "SELECT 1 FROM pool_orders WHERE account=? AND venue_id=? AND intent!=?",
            (writer.account, venue_id, intent),
        ).fetchone()
    ):
        advance(conn, writer, now, incident="venue_id_conflict")
        return "incident"
    current = row["state"]
    state = {
        "accepted": "partial" if Decimal(row["filled"]) else "acknowledged",
        "rejected": "unknown",
        "unknown": "unknown",
        "cancel_requested": "cancel_requested",
    }[status]
    if current in ("unknown", "cancel_requested") and status == "accepted":
        state = current
    if current == state and (not venue_id or venue_id == row["venue_id"]):
        return state
    if state in ("unknown", "cancel_requested"):
        protection.due(conn, writer.account, row["asset"], now)
    conn.execute(
        "UPDATE pool_orders SET state=?,venue_id=COALESCE(venue_id,?) WHERE account=? AND intent=?",
        (state, venue_id, writer.account, intent),
    )
    event(
        conn,
        writer.account,
        identity("ack", intent, venue_id, status, now),
        "response",
        intent,
        now,
        now,
        {"status": status, "venue_id": venue_id, "state": state},
    )
    advance(conn, writer, now)
    return state


@atomic
def unsent(
    conn: sqlite3.Connection, writer: Writer, intent: str, now: int, reason: str
) -> None:
    authorize(conn, writer, now)
    row = order(conn, writer.account, intent)
    if row["state"] != "reserved" or row["sent_ms"] is not None:
        raise Conflict("send_possible")
    conn.execute(
        "UPDATE pool_orders SET state='abandoned',terminal_ms=? WHERE account=? AND intent=?",
        (now, writer.account, intent),
    )
    claim = Claim.model_validate_json(row["claim"])
    if claim.start:
        life.discard_unsent(conn, writer, claim.start.strategy, intent, now)
    event(
        conn,
        writer.account,
        identity("unsent", intent),
        "abandoned",
        intent,
        now,
        now,
        {"reason": reason},
    )
    advance(conn, writer, now)


class Recorder:
    """One isolated transport. Never instantiate a network client from this module."""

    def __init__(self, endpoint: RecordingVenue, lease: Lease, host: str) -> None:
        self.endpoint = endpoint
        self.lease = lease
        self.host = host
        self.sent: list[Wire] = []

    def dispatch(
        self,
        conn: sqlite3.Connection,
        writer: Writer,
        reservation: Reservation,
        boundary: Boundary,
        now: int,
        *,
        batch: Batch | None = None,
        settings: Settings | None = None,
        outcomes: tuple[Literal["ok", "lost", "rejected"], ...] | None = None,
    ) -> tuple[str, ...]:
        from forven.exchange.pool_adapter import payload

        if conn.in_transaction:
            raise Conflict("commit_reservation_first")
        self.endpoint.verify(self.lease, writer, self.host)
        if outcomes is None:
            outcomes = ("ok",) * len(reservation.wires)
        if len(outcomes) != len(reservation.wires):
            raise Conflict("outcome_count")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            wires = begin_send(
                conn, writer, reservation, boundary, now, batch=batch, settings=settings
            )
        self.endpoint.accept(
            conn,
            writer,
            self.lease,
            self.host,
            reservation,
            boundary,
            now,
            tuple(payload(w) for w in wires),
            batch=batch,
            settings=settings,
        )
        self.sent.extend(wires)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            return tuple(
                acknowledge(
                    conn,
                    writer,
                    w.intent,
                    now,
                    venue_id=identity("fake", w.client_id) if outcome == "ok" else None,
                    status={
                        "ok": "accepted",
                        "lost": "unknown",
                        "rejected": "rejected",
                    }[outcome],
                )
                for w, outcome in zip(wires, outcomes, strict=True)
            )
