"""Reconcile the raw overlapping account history against the private economic book."""

from __future__ import annotations

from decimal import Decimal
from fractions import Fraction
from itertools import groupby

from forven.exchange.pool_live import journal, settlement
from forven.exchange.pool_live.collect import Cut
from forven.exchange.pool_live.facts import MICRO, Cash, Expected, Funding, Trade
from forven.exchange.pool_live.session import Session
from forven.portfolio import (
    pool_exits,
    pool_health,
    pool_ledger as ledger,
    pool_settle,
)
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import encode, identity
from forven.portfolio.ownership import advance, authorize
from forven.portfolio.pool_paper import DAY
from forven.portfolio.sizing import ZERO

CANCELLED = frozenset(
    (
        "canceled",
        "marginCanceled",
        "vaultWithdrawalCanceled",
        "openInterestCapCanceled",
        "selfTradeCanceled",
        "reduceOnlyCanceled",
        "siblingFilledCanceled",
        "delistedCanceled",
        "liquidatedCanceled",
        "scheduledCancel",
        "iocCancel",
        "marketOrderNoLiquidityRejected",
        "iocCancelRejected",
    )
)
REJECTED = frozenset(
    (
        "rejected",
        "tickRejected",
        "minTradeNtlRejected",
        "perpMarginRejected",
        "reduceOnlyRejected",
        "badAloPxRejected",
        "badTriggerPxRejected",
        "marketOrderNoLiquidityRejected",
    )
)
OVERLAP_MS = 120_000


def since(s: Session) -> int:
    through = s.c.execute("SELECT through_ms FROM hl_identity WHERE id=1").fetchone()[0]
    start = s.c.execute(
        "SELECT at_ms FROM hl_audit WHERE kind='cut_start' ORDER BY id LIMIT 1"
    ).fetchone()
    return max(start[0], through - OVERLAP_MS) if start else s.clock() - 65_000


def _fresh(s: Session, item: Trade | Funding | Cash, now: int) -> bool:
    raw = encode(item)
    row = s.c.execute("SELECT payload FROM hl_facts WHERE id=?", (item.key,)).fetchone()
    if row:
        if row[0] != raw:
            raise Conflict("venue_fact_changed")
        return False
    s.c.execute(
        "INSERT INTO hl_facts VALUES(?,?,?,?,?)",
        (item.key, type(item).__name__, item.at_ms, now, raw),
    )
    return True


def _allocate(amount: Decimal, quantities: dict[str, Decimal]) -> dict[str, Decimal]:
    """Pro-rate the observed signed transfer across offsets. Conserve exact settlement quanta."""
    net = sum(quantities.values(), ZERO)
    if not net or amount % MICRO:
        raise Conflict("unattributable_funding")
    count = int(amount / MICRO)
    exact = {k: count * Fraction(v) / Fraction(net) for k, v in quantities.items()}
    whole = {k: v.numerator // v.denominator for k, v in exact.items()}
    for k in sorted(exact, key=lambda k: (whole[k] - exact[k], k))[
        : count - sum(whole.values())
    ]:
        whole[k] += 1
    return {k: v * MICRO for k, v in whole.items()}


def _funding(s: Session, f: Funding, now: int) -> None:
    at = ledger.rebuild(s.c, s.p.account, f.at_ms)
    positions = {
        k: x.signed for k, x in at.items() if x.spec.asset == f.asset and x.units
    }
    if (
        sum(positions.values(), ZERO) != f.units
        or not f.units
        or f.amount
        and (not f.rate or f.amount * f.units * f.rate >= 0)
    ):
        raise Conflict("funding_position_mismatch")
    allocated = _allocate(f.amount, positions)
    ledger.post(
        s.c,
        s.writer,
        ledger.Posting(
            event_id=f.key,
            occurred_ms=f.at_ms,
            kind="funding",
            asset=f.asset,
            parent=f.source,
            venue_units=0,
            venue_cash=f.amount,
            parts=tuple(
                ledger.Part(leg=k, funding=v) for k, v in sorted(allocated.items())
            ),
        ),
        now,
    )
    settlement.correct(s, f.key, allocated, now)


def _trade(s: Session, f: Trade, by_oid: dict[str, Expected], now: int) -> None:
    w = s.writer
    expected = by_oid.get(f.oid)
    qty = f.units if f.direction == "buy" else -f.units
    if expected and not expected.trigger and not f.forced:
        row = s.c.execute(
            "SELECT intent FROM pool_orders WHERE account=? AND client_id=?",
            (w.account, expected.logical),
        ).fetchone()
        if not row:
            raise Conflict("owned_intent_missing")
        pool_settle.fill(
            s.c,
            w,
            pool_settle.Fill(
                trade_id=f.key,
                venue_id=f.oid,
                client_id=expected.logical,
                intent=row[0],
                scope=w.account,
                asset=f.asset,
                side=f.direction,
                at_ms=f.at_ms,
                units=f.units,
                price=f.price,
                fee=f.fee,
                cash_step=MICRO,
            ),
            now,
        )
        return
    if (
        expected
        and expected.trigger
        and (
            f.asset != expected.asset
            or f.direction != expected.direction
            or f.units > expected.units
        )
    ):
        raise Conflict("unexpected_stop_execution")
    pool_exits.forced_reduction(
        s.c,
        w,
        f.asset,
        qty,
        f.price,
        f.fee,
        f.key,
        "liquidation"
        if f.forced
        else "stop"
        if expected and expected.trigger
        else "external",
        f.at_ms,
        now,
    )
    advance(s.c, w, now, incident="forced_execution")


def _terminal(s: Session, cut: Cut, owned: dict[str, Expected], now: int) -> None:
    for cloid, z in cut.lookups.items():
        if not z or z.status == "open" or z.at_ms > cut.through_ms:
            continue
        e = owned[cloid]
        if e.trigger:
            if z.status in CANCELLED or z.status in REJECTED or z.status == "filled":
                journal.terminal(s.c, (cloid,), now)
            elif z.status == "triggered":
                # A trigger alone is not proof that the child executed.
                found = s.c.execute(
                    """SELECT 1 FROM hl_facts WHERE kind='Trade'
                    AND json_extract(payload,'$.oid')=? LIMIT 1""",
                    (z.oid,),
                ).fetchone()
                if found:
                    journal.terminal(s.c, (cloid,), now)
                else:
                    advance(s.c, s.writer, now, incident="trigger_child_unknown")
            else:
                raise Conflict("unrecognized_stop_status")
            continue
        row = s.c.execute(
            "SELECT intent,filled FROM pool_orders WHERE account=? AND client_id=?",
            (s.p.account, e.logical),
        ).fetchone()
        if not row:
            raise Conflict("unowned_terminal")
        intent, qty = row[0], Decimal(row[1])
        if z.status == "filled":
            status = "filled"
        elif z.status == "selfTradeCanceled":
            status = "self_trade_cancel"
        elif z.status in REJECTED:
            status = "rejected"
        elif z.status in CANCELLED:
            status = "cancelled"
        else:
            raise Conflict("unrecognized_order_status")
        trades = tuple(
            x[0]
            for x in s.c.execute(
                """SELECT id FROM hl_facts
             WHERE kind='Trade' AND json_extract(payload,'$.oid')=? ORDER BY at_ms,id""",
                (z.oid,),
            )
        )
        if (
            (status == "filled" and (z.left or qty != e.units))
            or status != "filled"
            and qty + z.left != e.units
        ):
            # The status can arrive before the fills stream catches up.
            continue
        t = pool_settle.Terminal(
            venue_id=z.oid,
            client_id=e.logical,
            intent=intent,
            scope=s.p.account,
            status=status,
            through_ms=cut.through_ms,
            observed_ms=cut.view.at_ms,
            total=qty,
            trades=trades,
            net=cut.view.positions[e.asset],
            independently_verified=True,
            complete_history=True,
        )
        if pool_settle.terminal(s.c, s.writer, t, now):
            journal.terminal(s.c, (cloid,), now)


def accept(s: Session, cut: Cut) -> Decimal | None:
    """Apply history once, independent of the order response. A missing tail cannot release a claim."""
    c, w = s.c, s.writer
    now = cut.view.at_ms
    authorize(c, w, now)
    cut.current(s.clock(), s.m.max_mark_age_ms)
    prior = c.execute("SELECT through_ms FROM hl_identity WHERE id=1").fetchone()[0]
    if (
        cut.view.account != w.account
        or prior
        and (cut.since_ms > since(s) or cut.through_ms < prior)
        or not prior
        and cut.through_ms - cut.since_ms < 60_000
    ):
        raise Conflict("history_continuity_unknown")
    if not prior:
        if (
            cut.trades
            or cut.flows
            or cut.funding
            or any(cut.view.positions.values())
            or cut.view.orders
            or cut.view.working
        ):
            raise Conflict("flat_quiet_account_required")
        journal.audit(c, cut.since_ms, "cut_start", {"through_ms": cut.through_ms})
    for cloid, status in cut.lookups.items():
        if status:
            journal.bind(c, cloid, status.oid)
    owned = journal.owned(c, all_orders=True)
    by_oid = {e.oid: e for e in owned.values() if e.oid}
    current = {x.key for x in (*cut.trades, *cut.flows, *cut.funding)}
    if any(
        row[0] not in current
        for row in c.execute(
            "SELECT id FROM hl_facts WHERE at_ms BETWEEN ? AND ?",
            (cut.since_ms, cut.through_ms),
        )
    ):
        raise Conflict("history_event_missing")
    items = sorted(
        (f for f in (*cut.trades, *cut.funding, *cut.flows) if _fresh(s, f, now)),
        key=lambda x: x.at_ms,
    )
    flows = []
    for stamp, bucket in groupby(items, key=lambda x: x.at_ms):
        group = list(bucket)
        trades = [x for x in group if isinstance(x, Trade)]
        for f in group:
            if isinstance(f, Cash):
                flows.append(f)
            if isinstance(f, Funding):
                if any(t.asset == f.asset for t in trades):
                    raise Conflict("funding_order_ambiguous")
                _funding(s, f, now)
        while trades:
            book = ledger.legs(c, w.account)
            matches = [f for f in trades if ledger.signed(book, f.asset) == f.start]
            if not matches or len({f.asset for f in matches}) != len(matches):
                raise Conflict("fill_sequence_unknown")
            for trade in matches:
                _trade(s, trade, by_oid, now)
                trades.remove(trade)
        if stamp < prior:
            advance(c, w, now, incident="late_history_event")
    _terminal(s, cut, owned, now)
    settlement.reconcile(s, prior, cut.through_ms, now)
    c.execute("UPDATE hl_identity SET through_ms=? WHERE id=1", (cut.through_ms,))
    if flows and (len(items) > 1 or ledger.legs(c, w.account)):
        # Keep real fills, stops and exit supervision alive. A post-transfer
        # balance is insufficient to price a cash flow while exposed.
        quarantine(
            s,
            cut,
            "cash_sequence_unresolved" if len(items) > 1 else "cash_valuation_required",
        )
    if journal.quarantined(c):
        return None
    return flows[0].amount if flows else ZERO


def quarantine(s: Session, cut: Cut, reason: str) -> None:
    if not journal.quarantined(s.c):
        advance(s.c, s.writer, cut.view.at_ms, incident=reason)
        journal.audit(
            s.c,
            cut.view.at_ms,
            "cash_quarantine",
            {"reason": reason, "through_ms": cut.through_ms, "history": cut.history},
        )


def mark(s: Session, cut: Cut, flow: Decimal | None) -> pool_health.Mark:
    v = cut.view
    saved = s.c.execute(
        "SELECT detail FROM pool_marks WHERE account=?", (s.p.account,)
    ).fetchone()
    old = pool_health.Checkpoint.model_validate_json(saved[0]) if saved else None
    day_open = None
    if old and old.item.at_ms // DAY != v.at_ms // DAY:
        if not 0 <= v.at_ms - old.item.at_ms <= 60_000:
            quarantine(s, cut, "opening_mark_missing")
            flow = None
        elif flow is not None:
            # Keep the stricter floor across the roll, before any newly observed flow.
            day_open = max(v.collateral.equity - flow, old.item.equity)
    return pool_health.Mark(
        identifier=identity(v.key, cut.history, cut.through_ms),
        at_ms=v.at_ms,
        previous=old.item.identifier if old else None,
        sequence=old.item.sequence + 1 if old else 1,
        equity=v.collateral.equity,
        flow=flow if flow is not None else ZERO,
        day_open=day_open,
        prices=v.marks,
        history_complete=True,
        account=s.p.account,
        cause="external"
        if flow is None
        else "baseline"
        if not old
        else "deposit"
        if flow > 0
        else "withdrawal"
        if flow < 0
        else "mark",
        precision=MICRO * max(2, len(v.positions) * 2),
    )


HOUR = 3_600_000


def funding_complete(s: Session, leg: str, asset: str) -> bool:
    """One attributable transfer per UTC funding boundary during the life of a leg.

    A flat venue book supplies no proof of either offset's hypothetical cash
    flows. Do not silently credit that pair with two zero-cost trial cycles.
    """
    row = s.c.execute(
        "SELECT closed_ms FROM pool_legs WHERE account=? AND leg_id=? AND asset=?",
        (s.p.account, leg, asset),
    ).fetchone()
    item = ledger.legs(s.c, s.p.account, closed=True).get(leg)
    if (
        not row
        or not row[0]
        or not item
        or item.opened_ms is None
        or item.opened_ms > row[0]
    ):
        return False
    start, end = item.opened_ms, row[0]
    if start % HOUR == 0 or end % HOUR == 0:
        return False
    if start // HOUR == end // HOUR:
        return True
    stamps = []
    for (payload,) in s.c.execute(
        """SELECT payload FROM pool_postings WHERE account=? AND kind='funding'
        AND json_extract(payload,'$.asset')=? AND json_extract(payload,'$.occurred_ms') BETWEEN ? AND ?""",
        (s.p.account, asset, start, end),
    ):
        p = ledger.Posting.model_validate_json(payload)
        if any(a.leg == leg for a in p.parts):
            stamps.append(p.occurred_ms // HOUR)
    return sorted(stamps) == list(range(start // HOUR + 1, end // HOUR + 1))
