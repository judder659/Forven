"""Owned exits precede every increase. A virtual exit may increase venue risk."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Literal

from pydantic import StrictBool

from forven.portfolio import pool_commands as commands
from forven.portfolio import pool_protection as protection
from forven.portfolio import pool_rollout
from forven.portfolio.ledger import Conflict, event
from forven.portfolio.models import Batch, Frozen, Key, Millis, identity
from forven.portfolio.ownership import (
    Writer,
    advance,
    atomic,
    authorize,
    pending,
)
from forven.portfolio.pool_ledger import Part, Posting, legs, post, signed
from forven.portfolio.pool_models import Settings
from forven.portfolio.pool_orders import (
    Boundary,
    Claim,
    Due,
    Reopen,
    Reservation,
    Wire,
    check_reopen,
    check_wire,
    exposure,
    insert,
    remaining_schedules,
    validate_boundary,
)
from forven.portfolio.pool_risk import measure, price_grid
from forven.portfolio.sizing import ONE, ZERO, fmt


class Permit(Frozen):
    account: Key
    asset: Key
    authorization: Key
    expires_ms: Millis
    reason: Literal["stop", "target", "signal", "time", "flatten", "residual"]
    continuing: StrictBool
    increase: StrictBool
    # The exact route is proven independently. An exemption cannot be inferred from side or size.
    small_route: Key | None = None


def _hold(
    conn: sqlite3.Connection,
    writer: Writer,
    due: tuple[Due, ...],
    now: int,
    reason: str,
) -> None:
    for d in due:
        row = conn.execute(
            "SELECT due_ms,units FROM pool_exits WHERE account=? AND leg_id=?",
            (writer.account, d.leg),
        ).fetchone()
        if row and (row[0] != d.due_ms or Decimal(row[1]) != d.units):
            raise Conflict("exit_obligation_changed")
        conn.execute(
            """INSERT INTO pool_exits VALUES(?,?,?,?,?)
                     ON CONFLICT(account,leg_id) DO UPDATE SET reason=excluded.reason""",
            (writer.account, d.leg, d.due_ms, fmt(d.units), reason),
        )
    event(
        conn,
        writer.account,
        identity("exit", due, reason, now),
        "exit_due",
        due[0].leg,
        now,
        now,
        {"due": due, "reason": reason},
    )


@atomic
def reserve_exit(
    conn: sqlite3.Connection,
    writer: Writer,
    batch: Batch,
    settings: Settings,
    boundary: Boundary,
    due: tuple[Due, ...],
    permit: Permit,
    now: int,
) -> Reservation | None:
    permit = Permit.model_validate(permit)
    batch = Batch.model_validate(batch)
    settings = Settings.model_validate(settings)
    owner = validate_boundary(
        conn, writer, boundary, now, boundary.generation, new_risk=False
    )
    scope = writer.account
    asset = permit.asset
    s = batch.snapshot
    m = next((m for m in s.markets if m.asset == asset), None)
    route = next((r for r in settings.routes if r.asset == asset), None)
    inventory = legs(conn, scope)
    if (
        permit.account != scope
        or not writer.accepts(batch)
        or not due
        or len({d.leg for d in due}) != len(due)
        or any(
            d.due_ms > now
            or d.leg not in inventory
            or d.units > inventory[d.leg].units
            or inventory[d.leg].spec.asset != asset
            for d in due
        )
        or len({inventory[d.leg].spec.sign for d in due}) != 1
    ):
        raise Conflict("invalid_due_legs")
    due = tuple(sorted(due, key=lambda x: (x.due_ms, x.leg)))
    if (
        pending(conn, scope)
        or not m
        or not route
        or not m.quote
        or not route.margin_supported
        or route.revision != m.revision
        or not route.recovery_verified
        or m.step != ONE.scaleb(-route.size_decimals)
        or not 0 <= now - m.at_ms <= batch.policy.max_age_ms
        or now >= permit.expires_ms
        or not s.reconciled
    ):
        _hold(conn, writer, due, now, "exit_reconciliation")
        advance(conn, writer, now)
        return None
    sign = -inventory[due[0].leg].spec.sign
    units = sum((x.units for x in due), ZERO)
    old = signed(inventory, asset)
    new = old + sign * units
    if writer.venue and old * new < 0 and route.can_reopen:
        # The first IOC may only reduce the verified venue net to zero. Keep
        # the FULL outstanding quantity in pool_exits. Fill allocation consumes
        # the sorted prefix, so any remainder requires a new cut, protection
        # readback and independently authorized reopening from a flat venue.
        units = abs(old)
        new = ZERO
    increase = abs(new) > abs(old)
    effect = "flatten" if permit.reason == "flatten" else "exit"
    if (
        any(x.units % m.step for x in due)
        or new * old < 0
        or effect == "flatten"
        and new
    ):
        _hold(conn, writer, due, now, "unverified_reversal")
        advance(conn, writer, now)
        return None
    reopening = None
    deadline = permit.expires_ms
    try:
        authorize(
            conn,
            writer,
            now,
            effect=effect,
            increases_net=increase,
            continuing_exit=permit.continuing,
        )
        if increase:
            validate_boundary(
                conn, writer, boundary, now, boundary.generation, new_risk=True
            )
            if (
                not permit.increase
                or not route.can_reopen
                or not route.protection_verified
                or owner["policy"] != identity(batch.policy, settings.limits)
                or not batch.policy.effective_ms <= now < batch.policy.expires_ms
                or not 0 <= now - s.as_of_ms <= batch.policy.max_age_ms
            ):
                raise Conflict("net_increase_forbidden")
            release = pool_rollout.check_entry(
                conn,
                writer,
                boundary.runtime,
                batch,
                settings,
                (),
                now,
                reopening=True,
                continuing=permit.continuing,
            )
            deadline = min(
                deadline,
                owner["expires_ms"],
                batch.policy.expires_ms,
                pool_rollout.wire_deadline(conn, release, now),
            )
            markets = {a.asset: a for a in s.markets}
            if (
                s.generation != boundary.generation
                or any(
                    a.quote != boundary.quotes.get(a.asset)
                    or a.coin_leverage != boundary.cross_leverage.get(a.asset)
                    or not 0 <= now - a.at_ms <= min(1000, batch.policy.max_age_ms)
                    for a in s.markets
                )
                or set(
                    protection.virtual_triggers(
                        inventory, {k: v.mark for k, v in markets.items()}
                    )
                )
                - {d.leg for d in due}
            ):
                raise Conflict("exit_context_changed")
            remaining = []
            survivors = {}
            remove = {d.leg: d.units for d in due}
            for key, leg in inventory.items():
                if leg.spec.asset not in markets:
                    raise Conflict("incomplete_venue_book")
                leg = leg.model_copy(
                    update={"closed": leg.closed + remove.get(key, ZERO)}
                )
                if leg.units:
                    survivors[key] = leg
                    remaining.append(exposure(leg, markets[leg.spec.asset], True))
            after = measure(
                s,
                batch.policy,
                settings.limits,
                settings.routes,
                tuple(remaining),
                schedules=remaining_schedules(survivors, markets),
                venue_room_usd=settings.venue_room_usd,
            )
            if after.reasons or after.get("pool_stress") > release.max_loss_usd:
                raise Conflict("unsafe_reopening")
            reopening = Reopen(
                batch=batch,
                settings=settings,
                runtime=boundary.runtime,
                stress=after.get("pool_stress"),
            )
    except Conflict as exc:
        _hold(conn, writer, due, now, str(exc))
        advance(conn, writer, now)
        return None
    limit = price_grid(
        m.mark * (ONE + sign * settings.limits.max_ioc),
        route.size_decimals,
        up=sign < 0,
    )
    minimum = max(m.minimum_usd, settings.limits.exit_min)
    if min(limit, m.mark, m.quote.bid) * units < minimum:
        # Require both exact lot certification in the signed route matrix and
        # a newly derived commitment to this price, exposure and fill split.
        # A general partial-recovery attestation is never enough.
        release = pool_rollout.active(conn, scope)
        exact = identity(
            "exact_small_exit", scope, route, asset, due, sign, units, limit, old, new
        )
        if (
            new
            or increase
            or old != boundary.positions.get(asset)
            or not route.allows_residual(units)
            or not release
            or release.routes.get(asset) != identity(route)
            or permit.small_route not in (None, exact)
        ):
            _hold(conn, writer, due, now, "minimum_exit")
            advance(conn, writer, now)
            return None
        permit = permit.model_copy(update={"small_route": exact})
    intent = identity("due", scope, due, permit.authorization, owner["generation"])
    batch_id = identity("exit", batch, permit, due, owner["generation"])
    wire = Wire(
        scope=scope,
        epoch=writer.epoch,
        signer=boundary.signer,
        client_id=identity(scope, writer.epoch, intent)[:32],
        intent=intent,
        asset=asset,
        effect=effect,
        side="buy" if sign > 0 else "sell",
        units=units,
        limit=limit,
        stop=None,
        reduce_only=not increase,
        leverage=m.coin_leverage,
        expires_ms=min(deadline, m.quote.at_ms + 1000),
        evidence=identity(permit, due),
    )
    claim = Claim(
        wire=wire,
        step=m.step,
        policy=owner["policy"],
        batch=batch_id,
        proof=identity(permit),
        market=m,
        route=route,
        due=due,
        continuing=permit.continuing,
        prior_net=old,
        increase=increase,
        reference=m.mark,
        max_ioc=settings.limits.max_ioc,
        minimum=minimum,
        small_route=permit.small_route,
        reopening=reopening,
    )
    try:
        if increase:
            check_reopen(conn, writer, claim, boundary, now)
        check_wire(wire, claim, boundary, now)
    except Conflict as exc:
        _hold(conn, writer, due, now, str(exc))
        advance(conn, writer, now)
        return None
    _hold(conn, writer, due, now, "closing")
    generation = advance(conn, writer, now)
    insert(conn, writer, claim, generation, now)
    return Reservation(
        scope=scope, generation=generation, batch=batch_id, decisions=(), wires=(wire,)
    )


def match_facts(
    conn: sqlite3.Connection, scope: str, asset: str, mark: Decimal
) -> dict:
    """First stable exact pair only. Unproven partial matching is disabled."""
    if pending(conn, scope) or mark <= 0:
        raise Conflict("match_not_reconciled")
    inventory = legs(conn, scope, asset=asset)
    for a, x in sorted(inventory.items()):
        if x.spec.sign != 1 or x.spec.carry:
            continue
        for b, y in sorted(inventory.items()):
            if y.spec.sign == -1 and not y.spec.carry and x.units == y.units:
                return {
                    "long": a,
                    "short": b,
                    "amount": x.units,
                    "mark": mark,
                    "book": identity(inventory),
                    "net": signed(inventory, asset),
                    "reason": "emergency_offset",
                }
    raise Conflict("no_exact_offset")


@atomic
def match(
    conn: sqlite3.Connection,
    writer: Writer,
    boundary: Boundary,
    asset: str,
    mark: Decimal,
    actor: str,
    command: commands.Command,
    now: int,
) -> commands.Receipt:
    if result := commands.duplicate(conn, writer, command, actor):
        return result
    owner = validate_boundary(
        conn, writer, boundary, now, boundary.generation, new_risk=False
    )
    quote = boundary.quotes.get(asset)
    if (
        owner["state"] not in ("reduce_only", "flatten")
        or not quote
        or not quote.actionable
        or not quote.bid <= mark <= quote.ask
        or not 0 <= now - quote.received_ms <= 1000
        or boundary.positions.get(asset) != 0
    ):
        raise Conflict("match_requires_flat_verified_venue")
    scope = writer.account
    facts = match_facts(conn, scope, asset, mark)
    if facts["net"] != 0:
        raise Conflict("net_mismatch")
    result = commands.commit(conn, writer, command, actor, "match", asset, facts, now)
    post(
        conn,
        writer,
        Posting(
            event_id=identity("match", command.request_id),
            occurred_ms=now,
            kind="adjustment",
            asset=asset,
            parent=command.request_id,
            price=mark,
            venue_units=0,
            venue_cash=0,
            parts=(
                Part(leg=facts["long"], delta=-facts["amount"]),
                Part(leg=facts["short"], delta=facts["amount"]),
            ),
        ),
        now,
    )
    conn.execute(
        "DELETE FROM pool_exits WHERE account=? AND leg_id IN (?,?)",
        (scope, facts["long"], facts["short"]),
    )
    protection.due(conn, scope, asset, now)
    return result


def forced_reduction(
    conn: sqlite3.Connection,
    writer: Writer,
    asset: str,
    units: Decimal,
    price: Decimal,
    fee: Decimal,
    external_id: str,
    cause: Literal["stop", "liquidation", "adl", "external"],
    occurred_ms: int,
    now: int,
    *,
    cash_step: Decimal = Decimal(".000001"),
) -> bool:
    """Post verified reductions only. Foreign increases and ambiguous fills stay in suspense."""
    from forven.portfolio.pool_ledger import apportion, existing

    scope = writer.account
    authorize(conn, writer, now)
    inventory = legs(conn, scope, asset=asset)
    net = signed(inventory, asset)
    event_id = identity("forced_trade", asset, external_id)
    previous = existing(conn, scope, event_id)
    if previous:
        if (
            previous.venue_units,
            previous.price,
            previous.venue_cash,
            previous.occurred_ms,
            previous.parent,
        ) != (units, price, -fee, occurred_ms, cause):
            advance(conn, writer, now, incident="forced_receipt_changed")
        return False
    parts = ()
    if units * net < 0 and abs(units) <= abs(net) and cause != "external":
        remaining = abs(units)
        assigned = {}
        for k, x in sorted(inventory.items()):
            if x.signed * net > 0 and remaining:
                assigned[k] = min(remaining, x.units)
                remaining -= assigned[k]
        fees = apportion(fee, assigned, cash_step)
        parts = tuple(
            Part(leg=k, delta=n * (1 if units > 0 else -1), fee=fees[k])
            for k, n in assigned.items()
        )
    result = post(
        conn,
        writer,
        Posting(
            event_id=event_id,
            occurred_ms=occurred_ms,
            kind="forced" if parts else "suspense",
            asset=asset,
            parent=cause,
            price=price,
            parts=parts,
            venue_units=units,
            venue_cash=-fee,
        ),
        now,
    )
    protection.due(conn, scope, asset, occurred_ms)
    return result
