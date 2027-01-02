"""Protection readback and replacement are independent of the entry scheduler."""

from __future__ import annotations

from decimal import Decimal

from forven.exchange.pool_live import journal, wire
from forven.exchange.pool_live.collect import Cut
from forven.exchange.pool_live.facts import client_id
from forven.exchange.pool_live.session import Session
from forven.portfolio import pool_ledger as ledger, pool_orders as orders
from forven.portfolio import pool_maintenance as maintenance
from forven.portfolio import pool_protection as stops
from forven.portfolio.ledger import Conflict
from forven.portfolio.ownership import advance, authorize
from forven.portfolio.sizing import ONE, fmt
from forven.portfolio.pool_risk import worst_fill


def _due(s: Session, leg: ledger.Leg, observed: int, now: int) -> None:
    if observed > now or not leg.units:
        raise Conflict("invalid_trigger_time")
    if leg.opened_ms is None or observed < leg.opened_ms:
        return
    changed = s.c.execute(
        """INSERT INTO pool_exits VALUES(?,?,?,?,'trigger')
           ON CONFLICT(account,leg_id) DO UPDATE SET
             units=excluded.units,reason='trigger',due_ms=MIN(pool_exits.due_ms,excluded.due_ms)
           WHERE pool_exits.units<>excluded.units OR excluded.due_ms<pool_exits.due_ms""",
        (s.p.account, leg.spec.key, observed, fmt(leg.units)),
    )
    if changed.rowcount:
        advance(s.c, s.writer, now)


def queue_triggers(
    s: Session, prices: dict[str, Decimal], at: int, *, asset: str | None = None
) -> None:
    book = ledger.legs(s.c, s.p.account, asset=asset)
    for key in stops.virtual_triggers(book, prices):
        _due(s, book[key], at, at)


def pending_entries(s: Session) -> tuple[tuple[str, int | None, ledger.LegSpec], ...]:
    """Cover the gap between a submitted IOC and knowledge of its first fill."""
    out = []
    for intent, sent, raw in s.c.execute(
        """SELECT intent,sent_ms,claim FROM pool_orders
           WHERE account=? AND terminal_ms IS NULL AND effect='open'""",
        (s.p.account,),
    ):
        claim = orders.Claim.model_validate_json(raw)
        if not claim.start or claim.wire.intent != intent:
            raise Conflict("opening_claim_missing")
        out.append((intent, sent, claim.start))
    return tuple(out)


def observe_mark(
    s: Session,
    asset: str,
    price: Decimal,
    seen: int,
    now: int,
    pending: tuple[tuple[str, int | None, ledger.LegSpec], ...],
) -> None:
    """Remember a crossing, never infer a fill from it. Use the original receipt time."""
    book = ledger.legs(s.c, s.p.account, asset=asset)
    for key in stops.virtual_triggers(book, {asset: price}):
        _due(s, book[key], seen, now)
    for intent, sent, spec in pending:
        if (
            sent is not None
            and sent <= seen
            and spec.asset == asset
            and stops.triggered(spec, price)
        ):
            s.c.execute(
                "INSERT OR IGNORE INTO hl_crossings VALUES(?,?,?,?)",
                (s.p.account, intent, seen, fmt(price)),
            )


def resolve_crossings(s: Session, now: int) -> None:
    rows = s.c.execute(
        """SELECT x.intent,x.at_ms,x.mark,o.leg_id,o.terminal_ms
        FROM hl_crossings x JOIN pool_orders o USING(account,intent)
        WHERE x.account=? ORDER BY x.at_ms,x.intent""",
        (s.p.account,),
    ).fetchall()
    if not rows:
        return
    book = ledger.legs(s.c, s.p.account)
    for intent, seen, mark, key, terminal in rows:
        leg = book.get(key)
        if leg:
            if not stops.triggered(leg.spec, Decimal(mark)):
                raise Conflict("trigger_terms_changed")
            _due(s, leg, seen, now)
        if terminal is not None:
            journal.audit(
                s.c,
                now,
                "crossing_resolved",
                {
                    "intent": intent,
                    "observed_ms": seen,
                    "mark": mark,
                    "post_fill": bool(
                        leg and leg.opened_ms is not None and leg.opened_ms <= seen
                    ),
                },
            )
            s.c.execute(
                "DELETE FROM hl_crossings WHERE account=? AND intent=? AND at_ms=?",
                (s.p.account, intent, seen),
            )


def _done(s: Session, ticket: maintenance.Ticket, cut: Cut) -> bool:
    a = ticket.action
    v = cut.view
    inv = wire.inventory(v, s.m, a.asset)
    if a.effect == "protect":
        ready = a.stop in inv.stops
        if ready and a.replace == "atomic":
            old = ticket.inventory.stops[0]
            ready = old.order_id not in v.order_oids and all(
                x.logical != old.order_id for x in journal.owned(s.c).values()
            )
    elif a.effect == "leverage":
        ready = inv.leverage == a.leverage
    elif a.effect == "cancel":
        ready = a.order_id not in inv.open_orders
    else:
        ready = a.order_id not in v.order_oids and client_id(
            a.order_id
        ) not in journal.owned(s.c)
    if not ready:
        if (
            v.at_ms - ticket.at_ms >= 10_000
            and not authorize(s.c, s.writer, v.at_ms)["incident"]
        ):
            advance(s.c, s.writer, v.at_ms, incident="maintenance_outcome_unknown")
        return False
    return maintenance.settle(
        s.c,
        s.writer,
        ticket,
        inv,
        v.at_ms,
        limits=s.m.limits,
        gap=s.m.policy.gap_fraction,
    )


def barrier(
    cut: Cut, inv: maintenance.Inventory, price: Decimal | None, slip: Decimal
) -> str | None:
    if not inv.net:
        return None
    if price is None or (inv.mark - price) * inv.net <= 0:
        return "emergency_trigger_crossed"
    liq = cut.view.liquidation.get(inv.asset)
    if liq and not inv.cross:
        sign = 1 if inv.net > 0 else -1
        price = worst_fill(inv.mark, price * (ONE - sign * slip), sign, inv.route)
    if liq and (price - liq) * inv.net <= 0:
        return "liquidation_before_protection"
    return None


def unreachable(s: Session, cut: Cut, asset: str) -> bool:
    inv = wire.inventory(cut.view, s.m, asset)
    book = ledger.legs(s.c, s.p.account, asset=asset)
    if ledger.signed(book, asset) != inv.net:
        raise Conflict("independent_position_mismatch")
    price = stops.expected(book, asset, s.m.limits, inv.route, s.m.policy.gap_fraction)
    return barrier(cut, inv, price, s.m.limits.stop_slip) is not None


def refresh(s: Session, cut: Cut) -> tuple[str, ...]:
    """Rebuild all coverage from venue facts after any fills, even during a pause."""
    v = cut.view
    c, w = s.c, s.writer
    resolve_crossings(s, v.at_ms)
    queue_triggers(s, v.marks, v.at_ms)
    busy = set()
    for (raw,) in c.execute(
        "SELECT proof FROM pool_effects WHERE account=? AND settled_ms IS NULL",
        (w.account,),
    ).fetchall():
        ticket = maintenance.Ticket.model_validate_json(raw)
        _done(s, ticket, cut)
        busy.add(ticket.action.asset)
    required = []
    for asset in sorted(v.positions):
        if asset in busy:
            continue
        inv = wire.inventory(v, s.m, asset)
        book = ledger.legs(c, w.account, asset=asset)
        if ledger.signed(book, asset) != inv.net:
            advance(c, w, v.at_ms, incident="independent_position_mismatch")
            continue
        if not book and not inv.stops and not stops.current(c, w.account, asset):
            continue
        price = stops.expected(
            book, asset, s.m.limits, inv.route, s.m.policy.gap_fraction
        )
        old = stops.current(c, w.account, asset)
        if not inv.net and inv.stops:
            required.append(asset)
            continue
        blocked = barrier(cut, inv, price, s.m.limits.stop_slip)
        if inv.net and (
            blocked
            or len(inv.stops) != 1
            or inv.stops[0].units != abs(inv.net)
            or inv.stops[0].trigger != price
            or inv.stops[0].side != ("sell" if inv.net > 0 else "buy")
        ):
            stops.due(c, w.account, asset, v.at_ms)
            if old and old.stop and not inv.stops:
                # Never assume a disappeared trigger was canceled. Wait for its exact terminal status.
                status = cut.lookups.get(client_id(old.stop.order_id))
                if not status or status.status not in (
                    "canceled",
                    "reduceOnlyCanceled",
                ):
                    advance(c, w, v.at_ms, incident="owned_stop_missing")
                    continue
                c.execute(
                    "UPDATE pool_protection SET receipt=NULL,verified_ms=NULL WHERE account=? AND asset=?",
                    (w.account, asset),
                )
                advance(c, w, v.at_ms, incident="owned_stop_cancelled")
            if blocked and not authorize(c, w, v.at_ms)["incident"]:
                # A trigger already crossed cannot be counted as resting cover.
                # A known existing stop is left in place during any reduction.
                advance(c, w, v.at_ms, incident=blocked)
            required.append(asset)
            continue
        proof = stops.Readback(
            account=w.account,
            asset=asset,
            net=inv.net,
            observed_ms=v.at_ms,
            complete=True,
            independent=True,
            stops=inv.stops,
            virtual_legs=tuple(sorted(book)),
            mark=inv.mark,
            replacement="unchanged" if inv.net else "flat",
        )
        stops.verify(
            c, w, proof, v.at_ms, s.m.limits, inv.route, s.m.policy.gap_fraction
        )
    return tuple(required)


def plan(s: Session, cut: Cut, asset: str) -> maintenance.Ticket:
    inv = wire.inventory(cut.view, s.m, asset)
    now = s.clock()
    if not inv.net:
        return maintenance.clear_flat(s.c, s.writer, inv, now)
    price = stops.expected(
        ledger.legs(s.c, s.p.account, asset=asset),
        asset,
        s.m.limits,
        inv.route,
        s.m.policy.gap_fraction,
    )
    if blocked := barrier(cut, inv, price, s.m.limits.stop_slip):
        raise Conflict(blocked)
    return maintenance.protect(
        s.c,
        s.writer,
        inv,
        s.m.limits,
        s.m.policy.gap_fraction,
        now,
        method="atomic" if inv.stops else "initial",
        atomic_verified=s.m.atomic_replace,
    )
