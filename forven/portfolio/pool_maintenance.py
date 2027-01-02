"""Single-use maintenance requests. Exchange acknowledgement never proves completion."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Literal

from pydantic import StrictBool

from forven.portfolio import pool_commands as commands
from forven.portfolio import pool_protection as guard
from forven.portfolio import pool_rollout
from forven.portfolio.ledger import Conflict, event
from forven.portfolio.models import (
    Frozen,
    Key,
    Millis,
    Number,
    Positive,
    encode,
    identity,
)
from forven.portfolio.ownership import Writer, advance, atomic, authorize, pending
from forven.portfolio.pool_ledger import legs, signed
from forven.portfolio.pool_models import Limits, Route
from forven.portfolio.pool_orders import acknowledge, order


class Inventory(Frozen):
    account: Key
    asset: Key
    as_of_ms: Millis
    net: Number
    mark: Positive
    cross: StrictBool
    leverage: Positive
    complete: StrictBool
    independent: StrictBool
    open_orders: tuple[Key, ...]
    stops: tuple[guard.Stop, ...]
    route: Route


class Action(Frozen):
    effect: Literal["leverage", "protect", "retire", "cancel", "clear_flat"]
    asset: Key
    # Exactly one of leverage, protective stop or order ID.
    leverage: Positive | None = None
    stop: guard.Stop | None = None
    order_id: Key | None = None
    intent: Key | None = None
    replace: Literal["initial", "atomic", "overlap"] | None = None


class Ticket(Frozen):
    scope: Key
    epoch: Millis
    generation: Millis
    at_ms: Millis
    expires_ms: Millis
    action: Action
    inventory: Inventory
    release: Key | None
    authority: Key
    book: Key

    @property
    def key(self) -> str:
        return identity("maintenance-v1", self)


def _inventory(conn: sqlite3.Connection, w: Writer, state: Inventory, now: int) -> None:
    book = legs(conn, w.account, asset=state.asset)
    if (
        not state.complete
        or not state.independent
        or state.account != w.account
        or state.cross != state.route.cross
        or state.route.asset != state.asset
        or not state.route.margin_supported
        or not state.cross
        and state.leverage != 1
        or not state.route.recovery_verified
        or not 0 <= now - state.as_of_ms <= 1000
        or signed(book, state.asset) != state.net
        or len(set(state.open_orders)) != len(state.open_orders)
        or len({x.order_id for x in state.stops}) != len(state.stops)
        or any(s.account != w.account or s.asset != state.asset for s in state.stops)
    ):
        raise Conflict("maintenance_inventory_unknown")


def _start(
    conn: sqlite3.Connection,
    w: Writer,
    state: Inventory,
    action: Action,
    now: int,
    version: int,
    authority: str,
    expires: int,
) -> Ticket:
    owner = authorize(conn, w, now, version=version)
    if not now < expires:
        raise Conflict("maintenance_expired")
    ticket = Ticket(
        scope=w.account,
        epoch=w.epoch,
        generation=version,
        at_ms=now,
        expires_ms=min(expires, state.as_of_ms + 1001),
        action=action,
        inventory=state,
        release=owner["snapshot_id"],
        authority=authority,
        book=guard.identity_of(legs(conn, w.account, asset=state.asset)),
    )
    if not conn.execute(
        """INSERT INTO pool_effects VALUES(?,?,?,?,?,?,NULL,NULL)
            ON CONFLICT DO NOTHING""",
        (w.account, ticket.key, state.asset, action.effect, encode(ticket), now),
    ).rowcount:
        raise Conflict("maintenance_pending")
    event(
        conn,
        w.account,
        identity("attempt", ticket.key),
        "maintenance_started",
        ticket.key,
        now,
        now,
        {"ticket": ticket},
    )
    return ticket


@atomic
def leverage(
    conn: sqlite3.Connection,
    w: Writer,
    state: Inventory,
    target: Decimal,
    cmd: commands.Command,
    actor: str,
    now: int,
) -> Ticket:
    """Never change the shared venue setting to make an individual signal fit."""
    authorize(conn, w, now, effect="leverage")
    _inventory(conn, w, state, now)
    asset = state.asset
    release = pool_rollout.active(conn, w.account)
    if (
        not release
        or release.epoch != w.epoch
        or not release.start_ms <= now < release.expires_ms
        or release.operator != actor
        or release.leverage.get(asset) != target
        or release.routes.get(asset) != identity(state.route)
        or not target.is_finite()
        or target == state.leverage
        or target % 1
        or not 1 <= target <= min(state.route.max_leverage, 3)
        or state.stops
        or state.open_orders
        or state.net
        or legs(conn, w.account, asset=asset)
        or pending(conn, w.account)
        or guard.current(conn, w.account, asset)
        or conn.execute(
            "SELECT 1 FROM pool_exits WHERE account=?", (w.account,)
        ).fetchone()
    ):
        raise Conflict("leverage_locked")
    deadline = pool_rollout.wire_deadline(conn, release, now)
    receipt = commands.commit(
        conn, w, cmd, actor, "leverage", asset, (state, target, release.key), now
    )
    return _start(
        conn,
        w,
        state,
        Action(effect="leverage", asset=asset, leverage=target),
        now,
        receipt.generation,
        receipt.command,
        min(deadline, cmd.preview.expires_ms),
    )


@atomic
def protect(
    conn: sqlite3.Connection,
    w: Writer,
    state: Inventory,
    limits: Limits,
    gap: Decimal,
    now: int,
    *,
    method: Literal["initial", "atomic", "overlap"],
    overlap_verified: bool = False,
    atomic_verified: bool = False,
) -> Ticket:
    owner = authorize(conn, w, now, effect="protect")
    _inventory(conn, w, state, now)
    asset = state.asset
    book = legs(conn, w.account, asset=asset)
    proof = conn.execute(
        """SELECT proposal FROM pool_mandates WHERE account=?
                           ORDER BY version DESC LIMIT 1""",
        (w.account,),
    ).fetchone()
    mandate = pool_rollout.Proposal.model_validate_json(proof[0]) if proof else None
    if (
        not mandate
        or mandate.protection != identity(limits, gap)
        or mandate.routes.get(asset) != identity(state.route)
    ):
        raise Conflict("stop_policy_changed")
    price = guard.expected(book, asset, limits, state.route, gap)
    if not state.net or not price or (state.mark - price) * state.net <= 0:
        raise Conflict("no_safe_trigger")
    previous = guard.current(conn, w.account, asset)
    old = previous.stop if previous else None
    if (
        method == "initial"
        and (state.stops or old)
        or method != "initial"
        and (not old or state.stops != (old,))
        or method == "overlap"
        and (not overlap_verified or old.side != ("sell" if state.net > 0 else "buy"))
        or method == "atomic"
        and not atomic_verified
        or previous
        and previous.retire
    ):
        raise Conflict("stop_transition_unsupported")
    stop = guard.Stop(
        account=w.account,
        asset=asset,
        order_id=identity(
            "hl-stop" if w.venue else "fake-stop", state, owner["generation"]
        ),
        units=abs(state.net),
        trigger=price,
        side="sell" if state.net > 0 else "buy",
        reduce_only=True,
        source="mark",
        resting=True,
        market=True,
    )
    action = Action(effect="protect", asset=asset, stop=stop, replace=method)
    # A replacement never resets the earlier deadline.
    guard.due(conn, w.account, asset, now)
    return _start(
        conn,
        w,
        state,
        action,
        now,
        advance(conn, w, now),
        identity(book, limits, gap),
        now + 1000,
    )


@atomic
def cancel(
    conn: sqlite3.Connection,
    w: Writer,
    state: Inventory,
    venue_id: str,
    now: int,
    *,
    intent: str | None = None,
) -> Ticket:
    """Cancelable objects are a specific live IOC or a proven superseded protective order."""
    authorize(conn, w, now, effect="cancel")
    _inventory(conn, w, state, now)
    asset = state.asset
    if intent:
        row = order(conn, w.account, intent)
        if (
            row["asset"] != asset
            or row["venue_id"] != venue_id
            or row["terminal_ms"] is not None
            or row["state"] not in ("acknowledged", "partial")
            or venue_id not in state.open_orders
        ):
            raise Conflict("order_not_cancelable")
        acknowledge(conn, w, intent, now, venue_id=venue_id, status="cancel_requested")
        action = Action(effect="cancel", asset=asset, order_id=venue_id, intent=intent)
    else:
        old = guard.current(conn, w.account, asset)
        if (
            not old
            or not old.stop
            or old.incident
            or old.book != guard.identity_of(legs(conn, w.account, asset=asset))
            or venue_id not in old.retire
            or old.stop not in state.stops
            or old.stop.order_id == venue_id
            or venue_id not in {s.order_id for s in state.stops}
            or (state.mark - old.stop.trigger) * state.net <= 0
        ):
            raise Conflict("replacement_unverified")
        action = Action(effect="retire", asset=asset, order_id=venue_id)
    return _start(
        conn,
        w,
        state,
        action,
        now,
        advance(conn, w, now),
        identity(state, action),
        now + 1000,
    )


@atomic
def clear_flat(
    conn: sqlite3.Connection, w: Writer, state: Inventory, now: int
) -> Ticket:
    """Retire exactly the owner's former disaster stop after independently confirmed flat."""
    authorize(conn, w, now, effect="cancel")
    _inventory(conn, w, state, now)
    old = guard.current(conn, w.account, state.asset)
    if (
        not w.venue
        or not old
        or not old.stop
        or old.retire
        or state.net
        or state.open_orders
        or pending(conn, w.account)
        or state.stops != (old.stop,)
    ):
        raise Conflict("flat_cancellation_unverified")
    return _start(
        conn,
        w,
        state,
        Action(effect="clear_flat", asset=state.asset, order_id=old.stop.order_id),
        now,
        advance(conn, w, now),
        identity(old),
        now + 1000,
    )


def validate(
    conn: sqlite3.Connection, w: Writer, ticket: Ticket, now: int, *, dispatch: bool
) -> None:
    a = ticket.action
    row = conn.execute(
        "SELECT proof,settled_ms FROM pool_effects WHERE account=? AND effect_id=?",
        (w.account, ticket.key),
    ).fetchone()
    if (
        not row
        or row[0] != encode(ticket)
        or row[1] is not None
        or ticket.scope != w.account
        or now < ticket.at_ms
    ):
        raise Conflict("unknown_maintenance")
    if dispatch:
        effect = "cancel" if a.effect in ("retire", "clear_flat") else a.effect
        owner = authorize(conn, w, now, effect=effect, version=ticket.generation)
        _inventory(conn, w, ticket.inventory, now)
        if a.effect == "leverage":
            release = pool_rollout.active(conn, w.account)
            if (
                not release
                or release.key != ticket.release
                or release.epoch != w.epoch
                or release.leverage.get(a.asset) != a.leverage
                or not release.start_ms <= now < release.expires_ms
            ):
                raise Conflict("leverage_locked")
            pool_rollout.evidence_current(conn, release, now)
        if (
            ticket.epoch != w.epoch
            or now >= ticket.expires_ms
            or owner["snapshot_id"] != ticket.release
            or ticket.book != guard.identity_of(legs(conn, w.account, asset=a.asset))
        ):
            raise Conflict("maintenance_changed")
    else:
        authorize(conn, w, now)


@atomic
def settle(
    conn: sqlite3.Connection,
    w: Writer,
    ticket: Ticket,
    state: Inventory,
    now: int,
    *,
    limits: Limits,
    gap: Decimal,
    overlap_verified: bool = False,
) -> bool:
    """Reconcile the outcome independently, including a prior epoch's unknown attempt."""
    validate(conn, w, ticket, now, dispatch=False)
    _inventory(conn, w, state, now)
    a = ticket.action
    if (
        state.as_of_ms <= ticket.at_ms
        or state.asset != a.asset
        or state.route != ticket.inventory.route
    ):
        raise Conflict("maintenance_stale_readback")
    ok = False
    if a.effect == "leverage":
        ok = (
            state.leverage == a.leverage
            and not state.net
            and not state.open_orders
            and not state.stops
        )
    elif a.effect == "cancel":
        row = order(conn, w.account, a.intent)
        ok = row["terminal_ms"] is not None and a.order_id not in state.open_orders
    else:
        proof = guard.Readback(
            account=w.account,
            asset=a.asset,
            net=state.net,
            observed_ms=state.as_of_ms,
            complete=state.complete,
            independent=state.independent,
            stops=state.stops,
            mark=state.mark,
            virtual_legs=tuple(sorted(legs(conn, w.account, asset=a.asset))),
            replacement="flat"
            if a.effect == "clear_flat"
            else a.replace or "unchanged",
            overlap_proven=overlap_verified,
        )
        coverage = guard.verify(conn, w, proof, now, limits, state.route, gap)
        # A verified late repair settles the venue effect, never the incident.
        # Keep the durable reduce-only latch and withhold trial credit.
        confirmed = not coverage.incident or (
            w.venue is not None
            and coverage.incident == "protection_late"
            and coverage.confirmed_ms == state.as_of_ms
        )
        ok = (
            confirmed
            and a.effect == "clear_flat"
            and not state.net
            and not state.stops
            and not coverage.stop
            or confirmed
            and coverage.stop is not None
            and (
                a.effect == "protect"
                and coverage.stop == a.stop
                or a.effect == "retire"
                and not coverage.retire
                and a.order_id not in {x.order_id for x in state.stops}
            )
        )
    if not ok:
        advance(conn, w, now, incident="maintenance_unverified")
        return False
    conn.execute(
        "UPDATE pool_effects SET settled_ms=?,outcome=? WHERE account=? AND effect_id=?",
        (now, identity(state), w.account, ticket.key),
    )
    event(
        conn,
        w.account,
        identity("effect", ticket.key),
        "maintenance_verified",
        ticket.key,
        state.as_of_ms,
        now,
        {"readback": state},
    )
    advance(conn, w, now)
    return True


def _absent(
    conn: sqlite3.Connection, w: Writer, ticket: Ticket, state: Inventory, now: int
) -> None:
    """Only called under the recording endpoint lock after an exact negative lookup."""
    validate(conn, w, ticket, now, dispatch=False)
    _inventory(conn, w, state, now)
    if (
        state.as_of_ms < ticket.expires_ms
        or ticket.book != guard.identity_of(legs(conn, w.account, asset=state.asset))
        or state.model_dump(exclude={"as_of_ms", "mark"})
        != ticket.inventory.model_dump(exclude={"as_of_ms", "mark"})
    ):
        raise Conflict("absence_unproven")
    action = ticket.action
    if action.effect == "cancel":
        row = order(conn, w.account, action.intent)
        if (
            row["state"] != "cancel_requested"
            or row["terminal_ms"]
            or row["venue_id"] != action.order_id
        ):
            raise Conflict("absence_unproven")
        # The parent may still fill. Clear only the failed cancellation.
        conn.execute(
            "UPDATE pool_orders SET state=? WHERE account=? AND intent=?",
            (
                "partial" if Decimal(row["filled"]) else "acknowledged",
                w.account,
                action.intent,
            ),
        )
    conn.execute(
        "UPDATE pool_effects SET settled_ms=?,outcome=? WHERE account=? AND effect_id=?",
        (now, identity("never_sent", state), w.account, ticket.key),
    )
    event(
        conn,
        w.account,
        identity("effect", ticket.key),
        "maintenance_never_sent",
        ticket.key,
        state.as_of_ms,
        now,
        {"readback": state, "source": "recording_index"},
    )
    advance(conn, w, now, incident="maintenance_never_sent")
