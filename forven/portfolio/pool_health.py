"""Independent wallet marks, unitized cash flows and continuity checks."""

from __future__ import annotations

import sqlite3
from decimal import Decimal, localcontext
from typing import Literal

from pydantic import StrictBool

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
from forven.portfolio.ownership import Writer, advance, authorize
from forven.portfolio.pool_paper import DAY
from forven.portfolio.sizing import ONE, ZERO


class Equity(Frozen):
    through_ms: Millis
    shares: Positive
    nav: Positive
    peak: Positive
    day: Positive
    pnl_usd: Number
    flows: Number
    baseline: Positive

    @property
    def equity(self) -> Decimal:
        return self.shares * self.nav

    def floors(self, daily: Decimal, maximum: Decimal) -> tuple[Decimal, Decimal]:
        return self.shares * self.day * (ONE - daily), self.shares * self.peak * (
            ONE - maximum
        )

    @classmethod
    def open(cls, at: int, equity: Decimal) -> Equity:
        return cls(
            through_ms=at,
            shares=equity,
            nav=ONE,
            peak=ONE,
            day=ONE,
            pnl_usd=ZERO,
            flows=ZERO,
            baseline=equity,
        )

    def step(
        self,
        at: int,
        pre_flow: Decimal,
        flow: Decimal = ZERO,
        *,
        day_open: Decimal | None = None,
    ) -> Equity:
        """At UTC rollover require a verified pre-flow opening mark, including weekends."""
        if at < self.through_ms or pre_flow <= ZERO or pre_flow + flow <= ZERO:
            raise Conflict("invalid_wallet_mark")
        with localcontext() as ctx:
            ctx.prec = 96
            day = self.day
            if self.through_ms // DAY != at // DAY:
                if (
                    day_open is None
                    or day_open <= ZERO
                    or at // DAY != self.through_ms // DAY + 1
                ):
                    raise Conflict("opening_mark_missing")
                day = day_open / self.shares
            nav = pre_flow / self.shares
            shares = self.shares + flow / nav
            return Equity(
                through_ms=at,
                shares=shares,
                nav=nav,
                peak=max(self.peak, nav, day),
                day=day,
                flows=self.flows + flow,
                pnl_usd=pre_flow - self.flows - self.baseline,
                baseline=self.baseline,
            )


class Mark(Frozen):
    identifier: Key
    at_ms: Millis
    previous: Key | None
    sequence: Millis
    equity: Positive
    flow: Number
    day_open: Positive | None = None
    prices: dict[Key, Positive]
    history_complete: StrictBool
    account: Key
    cause: Literal["baseline", "mark", "deposit", "withdrawal", "external"]
    precision: Positive


def mark(
    conn: sqlite3.Connection,
    writer: Writer,
    item: Mark,
    now: int,
    *,
    journal_net: Decimal,
    positions_match: bool,
) -> Equity | None:
    """Never let an unexplained difference become an equity reset."""
    authorize(conn, writer, now)
    if (
        item.account != writer.account
        or item.at_ms > now
        or item.precision > Decimal(".01")
        or not item.history_complete
        or not positions_match
        or item.cause == "external"
        or (item.cause == "deposit") != (item.flow > 0)
        or (item.cause == "withdrawal") != (item.flow < 0)
    ):
        advance(conn, writer, now, incident="wallet_unverified")
        return None
    row = conn.execute(
        "SELECT detail FROM pool_marks WHERE account=?", (writer.account,)
    ).fetchone()
    if not row:
        if item.previous or item.cause != "baseline" or journal_net or item.flow:
            raise Conflict("baseline_required")
        state = Equity.open(item.at_ms, item.equity)
    else:
        old = Checkpoint.model_validate_json(row[0])
        if old.item == item:
            return old.performance
        if (
            item.previous != old.item.identifier
            or item.sequence != old.item.sequence + 1
            or item.cause == "baseline"
            or item.at_ms < old.item.at_ms
        ):
            advance(conn, writer, now, incident="history_gap")
            return None
        state = old.performance.step(
            item.at_ms, item.equity - item.flow, item.flow, day_open=item.day_open
        )
    diff = state.pnl_usd - journal_net
    if abs(diff) > item.precision / 2:
        event(
            conn,
            writer.account,
            identity("suspense", item.identifier),
            "unexplained_cash",
            item.identifier,
            item.at_ms,
            now,
            {"difference": diff, "journal": journal_net},
        )
        advance(conn, writer, now, incident="unexplained_cash")
        return None
    checkpoint = Checkpoint(
        item=item, performance=state, ledger_cursor=cursor(conn, writer.account)
    )
    if not event(
        conn,
        writer.account,
        identity("wallet", item.identifier),
        "wallet_mark",
        item.identifier,
        item.at_ms,
        now,
        {"checkpoint": checkpoint},
    ):
        raise Conflict("mark_reused")
    conn.execute(
        """INSERT INTO pool_marks VALUES(?,?,?) ON CONFLICT(account)
                  DO UPDATE SET at_ms=excluded.at_ms,detail=excluded.detail""",
        (writer.account, item.at_ms, encode(checkpoint)),
    )
    advance(conn, writer, now)
    return state


def cursor(conn: sqlite3.Connection, account: str) -> int:
    return conn.execute(
        "SELECT COALESCE(MAX(rowid),0) FROM pool_postings WHERE account=?", (account,)
    ).fetchone()[0]


class Checkpoint(Frozen):
    item: Mark
    performance: Equity
    ledger_cursor: Millis = 0


class Page(Frozen):
    scope: Key
    # A normalized, gapless journal cursor from the adapter, not venue order IDs.
    first: Millis
    fingerprints: tuple[Key, ...]
    complete: StrictBool
    truncated: StrictBool
    next_cursor: Key | None


def history(
    scope: str, pages: tuple[Page, ...], start: int, end: int
) -> tuple[str, ...]:
    """Overlapping pages catch boundary omissions and conflicting observations."""
    seen: dict[int, str] = {}
    cursors = set()
    if not pages or start > end:
        raise Conflict("history_missing")
    for n, p in enumerate(pages):
        if (
            p.scope != scope
            or p.truncated
            or not p.fingerprints
            or p.next_cursor in cursors
            or p.complete != (n == len(pages) - 1)
            or (p.next_cursor is None) != p.complete
            or (n and p.first not in seen)
            or (not n and p.first > start)
        ):
            raise Conflict("history_gap")
        cursors.add(p.next_cursor)
        for seq, digest in enumerate(p.fingerprints, p.first):
            if seen.setdefault(seq, digest) != digest:
                raise Conflict("history_conflict")
    if start not in seen or end not in seen or max(seen) != end:
        raise Conflict("history_incomplete")
    return tuple(seen[i] for i in range(start, end + 1))
