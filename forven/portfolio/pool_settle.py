"""Venue facts are authoritative even when they arrive late or reveal an incident."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Literal

from pydantic import StrictBool

from forven.portfolio import pool_lifecycle as life
from forven.portfolio import pool_protection as protection
from forven.portfolio.ledger import Conflict, event
from forven.portfolio.models import (
    Amount,
    Frozen,
    Key,
    Millis,
    Number,
    Positive,
    identity,
)
from forven.portfolio.ownership import Writer, advance, atomic, authorize
from forven.portfolio.pool_ledger import (
    Part,
    Posting,
    apportion,
    existing,
    legs,
    post,
    signed,
)
from forven.portfolio.pool_models import unsized_return
from forven.portfolio.pool_orders import Claim, order
from forven.portfolio.sizing import ZERO, fmt


class Fill(Frozen):
    trade_id: Key
    venue_id: Key
    client_id: Key
    intent: Key
    scope: Key
    asset: Key
    side: Literal["buy", "sell"]
    at_ms: Millis
    units: Positive
    price: Positive
    fee: Number
    cash_step: Positive

    @property
    def event_id(self) -> str:
        return identity("venue_trade", self.asset, self.trade_id)


class Terminal(Frozen):
    venue_id: Key
    client_id: Key
    intent: Key
    scope: Key
    status: Literal["filled", "cancelled", "rejected", "self_trade_cancel"]
    through_ms: Millis
    observed_ms: Millis
    total: Amount
    trades: tuple[Key, ...]
    net: Number
    independently_verified: StrictBool
    complete_history: StrictBool


def _parts(claim: Claim, done: Decimal, f: Fill) -> tuple[Part, ...]:
    sign = 1 if f.side == "buy" else -1
    if claim.start:
        return (
            Part(
                leg=claim.start.key, delta=f.units * sign, fee=f.fee, start=claim.start
            ),
        )
    left = f.units
    pieces = {}
    for due in sorted(claim.due, key=lambda d: (d.due_ms, d.leg)):
        skip = min(done, due.units)
        done -= skip
        units = min(due.units - skip, left)
        if units:
            pieces[due.leg] = units
            left -= units
    if left or done:
        raise Conflict("fill_exceeds_due")
    charges = apportion(f.fee, {k: v * f.price for k, v in pieces.items()}, f.cash_step)
    return tuple(Part(leg=k, delta=v * sign, fee=charges[k]) for k, v in pieces.items())


def _unassigned(conn: sqlite3.Connection, writer: Writer, f: Fill, now: int) -> str:
    """Keep the full economic observation even when attribution is impossible."""
    post(
        conn,
        writer,
        Posting(
            event_id=f.event_id,
            parent=f.intent,
            occurred_ms=f.at_ms,
            kind="suspense",
            asset=f.asset,
            price=f.price,
            parts=(),
            venue_units=f.units * (1 if f.side == "buy" else -1),
            venue_cash=-f.fee,
        ),
        now,
    )
    event(
        conn,
        writer.account,
        identity("raw", f.event_id),
        "unassigned_fill",
        f.intent,
        f.at_ms,
        now,
        {"fill": f},
    )
    protection.due(conn, writer.account, f.asset, f.at_ms)
    return "incident"


@atomic
def fill(conn: sqlite3.Connection, writer: Writer, f: Fill, now: int) -> str:
    authorize(conn, writer, now)
    scope = writer.account
    if f.scope != scope or f.at_ms > now:
        raise Conflict("invalid_receipt")
    if existing(conn, scope, f.event_id):
        saved = conn.execute(
            "SELECT payload FROM portfolio_events WHERE scope=? AND event_id=?",
            (scope, identity("raw", f.event_id)),
        ).fetchone()
        from forven.portfolio.models import encode

        if saved and saved[0] == encode({"fill": f}):
            return "duplicate"
        advance(conn, writer, now, incident="conflicting_fill")
        return "incident"
    try:
        row = order(conn, scope, f.intent)
    except Conflict:
        return _unassigned(conn, writer, f, now)
    claim = Claim.model_validate_json(row["claim"])
    w = claim.wire
    previously = Decimal(row["filled"])
    total = previously + f.units
    if (
        f.asset != w.asset
        or f.client_id != w.client_id
        or f.side != w.side
        or row["venue_id"]
        and row["venue_id"] != f.venue_id
        or row["sent_ms"] is None
        or f.at_ms < row["sent_ms"]
        or total > w.units
        or f.units % claim.step
        or f.fee % f.cash_step
        or conn.execute(
            "SELECT 1 FROM pool_orders WHERE account=? AND venue_id=? AND intent!=?",
            (scope, f.venue_id, f.intent),
        ).fetchone()
    ):
        return _unassigned(conn, writer, f, now)
    bounded = (
        f.price <= w.limit if w.side == "buy" else f.price >= w.limit
    ) and f.at_ms <= w.expires_ms
    parts = _parts(claim, previously, f)
    cover = protection.current(conn, scope, f.asset)
    posting = Posting(
        event_id=f.event_id,
        parent=w.intent,
        occurred_ms=f.at_ms,
        kind="forced" if w.effect == "flatten" else "fill",
        asset=f.asset,
        price=f.price,
        parts=parts,
        venue_units=f.units * (1 if f.side == "buy" else -1),
        venue_cash=-f.fee,
        arrived=claim.market.quote is not None,
        bounded=bounded,
        stop_ok=not cover or not cover.deadline or now <= cover.deadline,
    )
    try:
        post(conn, writer, posting, now)
    except Conflict:
        return _unassigned(conn, writer, f, now)
    event(
        conn,
        scope,
        identity("raw", f.event_id),
        "pool_fill",
        w.intent,
        f.at_ms,
        now,
        {"fill": f},
    )
    late = row["terminal_ms"] is not None
    state = (
        "unknown"
        if late or row["state"] in ("unknown", "cancel_requested")
        else ("filled_pending" if total == w.units else "partial")
    )
    conn.execute(
        """UPDATE pool_orders SET state=?,filled=?,venue_id=?,terminal_ms=NULL
                 WHERE account=? AND intent=?""",
        (state, fmt(total), f.venue_id, scope, f.intent),
    )
    if not claim.start:
        for part in parts:
            owed = conn.execute(
                "SELECT units FROM pool_exits WHERE account=? AND leg_id=?",
                (scope, part.leg),
            ).fetchone()
            if not owed or Decimal(owed[0]) < abs(part.delta):
                advance(conn, writer, now, incident="exit_ownership_changed")
                continue
            remaining = Decimal(owed[0]) - abs(part.delta)
            if remaining:
                conn.execute(
                    "UPDATE pool_exits SET units=?,reason='exit_partial' WHERE account=? AND leg_id=?",
                    (fmt(remaining), scope, part.leg),
                )
            else:
                conn.execute(
                    "DELETE FROM pool_exits WHERE account=? AND leg_id=?",
                    (scope, part.leg),
                )
    protection.due(conn, scope, w.asset, f.at_ms)
    if late:
        advance(conn, writer, now, incident="late_after_terminal")
    return state


@atomic
def terminal(conn: sqlite3.Connection, writer: Writer, t: Terminal, now: int) -> bool:
    """Release only an independently confirmed remainder. An ack never closes a claim."""
    authorize(conn, writer, now)
    scope = writer.account
    if t.scope != scope:
        raise Conflict("invalid_receipt")
    try:
        row = order(conn, scope, t.intent)
    except Conflict:
        advance(conn, writer, now, incident="terminal_not_owned")
        return False
    claim = Claim.model_validate_json(row["claim"])
    w = claim.wire
    trades = conn.execute(
        """SELECT event_id,occurred_ms FROM pool_postings WHERE account=?
                         AND json_extract(payload,'$.parent')=? AND kind IN ('fill','forced')""",
        (scope, t.intent),
    ).fetchall()
    if (
        t.scope != scope
        or t.client_id != w.client_id
        or row["venue_id"]
        and row["venue_id"] != t.venue_id
        or conn.execute(
            "SELECT 1 FROM pool_orders WHERE account=? AND venue_id=? AND intent!=?",
            (scope, t.venue_id, t.intent),
        ).fetchone()
        or row["sent_ms"] is None
        or not row["sent_ms"] <= t.through_ms <= t.observed_ms <= now
        or not t.independently_verified
        or not t.complete_history
        or t.total != Decimal(row["filled"])
        or (t.status == "filled") != (t.total == w.units)
        or t.status == "rejected"
        and t.total
        or len(t.trades) != len(trades)
        or {identity("venue_trade", w.asset, k) for k in t.trades}
        != {r[0] for r in trades}
        or any(r[1] > t.through_ms for r in trades)
        or signed(legs(conn, scope), w.asset) != t.net
    ):
        advance(conn, writer, now, incident="terminal_unverified")
        return False
    if row["terminal_ms"] is not None:
        if row["state"] != t.status or row["terminal_ms"] != t.through_ms:
            advance(conn, writer, now, incident="terminal_changed")
            return False
        return True
    conn.execute(
        "UPDATE pool_orders SET state=?,terminal_ms=?,venue_id=? WHERE account=? AND intent=?",
        (t.status, t.through_ms, t.venue_id, scope, t.intent),
    )
    event(
        conn,
        scope,
        identity("terminal", t),
        "terminal",
        t.intent,
        t.through_ms,
        now,
        {"terminal": t},
    )
    # Cancellation of a parent may also cancel its children. Read every stop back.
    if t.status != "filled" or not protection.verified(conn, scope, w.asset):
        protection.due(conn, scope, w.asset, t.through_ms)
    advance(conn, writer, now)
    if not t.total and claim.start:
        life.settle(
            conn,
            writer,
            claim.start.strategy,
            life.Cycle(
                cycle_id=claim.start.key,
                binding=claim.start.binding,
                closed_ms=t.through_ms,
                units=0,
                adverse_usd=0,
                net_usd=0,
                cost_usd=0,
                budget_usd=0,
                arrival_known=True,
                bounded=True,
                protected=False,
                intended_exit=False,
                reconciled=True,
                telemetry=True,
            ),
            now,
        )
    return True


def complete_cycle(
    conn: sqlite3.Connection,
    writer: Writer,
    leg_id: str,
    now: int,
    *,
    funding_complete: bool,
    wallet_match: bool,
    exit_verified: bool,
) -> life.Progress:
    """Attribution follows confirmed fills only. Missing costs stay on hold."""
    scope = writer.account
    owner = authorize(conn, writer, now)
    leg = legs(conn, scope, closed=True).get(leg_id)
    if (
        not leg
        or leg.units
        or leg.spec.carry
        or conn.execute(
            "SELECT 1 FROM pool_orders WHERE account=? AND asset=? AND terminal_ms IS NULL",
            (scope, leg.spec.asset),
        ).fetchone()
    ):
        raise Conflict("cycle_not_flat")
    rows = conn.execute(
        """SELECT payload FROM pool_postings WHERE account=? AND
            json_extract(payload,'$.asset')=? AND kind IN ('fill','forced','adjustment')""",
        (scope, leg.spec.asset),
    )
    slip = ZERO
    complete = True
    when = 0
    forced = leg.forced
    for row in rows:
        p = Posting.model_validate_json(row[0])
        for part in p.parts:
            if part.leg != leg_id:
                continue
            when = max(when, p.occurred_ms)
            if p.kind != "fill":
                forced = True
                continue
            claim = Claim.model_validate_json(order(conn, scope, p.parent)["claim"])
            if not claim.market.quote:
                complete = False
            else:
                slip += part.delta * (p.price - claim.market.quote.mid)
    cycle = life.Cycle(
        cycle_id=leg_id,
        binding=leg.spec.binding,
        closed_ms=when,
        units=leg.opened,
        adverse_usd=leg.initial_loss,
        net_usd=leg.net(ZERO),
        opening_value=leg.open_value,
        strategy_leverage=leg.spec.strategy_leverage,
        gross_return=unsized_return(
            leg.net(ZERO), leg.open_value, leg.spec.strategy_leverage
        )
        if leg.spec.strategy_leverage and funding_complete and wallet_match
        else None,
        cost_usd=leg.fees - leg.funding + slip if funding_complete else None,
        budget_usd=leg.spec.cost_per_unit * leg.opened,
        arrival_known=leg.arrived and complete,
        bounded=leg.bounded,
        protected=leg.stop_ok
        and not owner["incident"]
        and protection.verified(conn, scope, leg.spec.asset),
        intended_exit=exit_verified,
        reconciled=wallet_match,
        telemetry=funding_complete,
        forced=forced,
    )
    return life.settle(conn, writer, leg.spec.strategy, cycle, now)
