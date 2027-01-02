"""Signed, decimal base-unit inventory. No exchange calls or inferred executions."""

from __future__ import annotations

import sqlite3
from decimal import Decimal, localcontext
from fractions import Fraction
from typing import Literal

from pydantic import StrictBool, model_validator

from forven.portfolio.ledger import Conflict
from forven.portfolio.models import (
    Amount,
    Frozen,
    Key,
    Millis,
    Number,
    Positive,
    Side,
    encode,
    identity,
)
from forven.portfolio.models import Fraction as Rate
from forven.portfolio.ownership import Writer, advance, authorize
from forven.portfolio.profiles import PositionRules
from forven.portfolio.sizing import ZERO

Kind = Literal["fill", "adjustment", "funding", "fee", "residual", "forced", "suspense"]


class LegSpec(Frozen):
    key: Key
    strategy: Key
    binding: Key
    asset: Key
    side: Side
    stop: Positive
    family: Key
    cluster: Key
    stage: Key
    cost_per_unit: Amount
    tier: Positive
    strategy_leverage: Positive | None = None
    carry: StrictBool = False
    target: Positive | None = None
    exits: tuple[Positive, ...] = ()
    partial_exits: tuple[Rate, ...] = ()
    rules: PositionRules | None = None

    @property
    def sign(self) -> int:
        return 1 if self.side == "long" else -1


class Leg(Frozen):
    spec: LegSpec
    opened: Amount = ZERO
    closed: Amount = ZERO
    open_value: Amount = ZERO
    close_value: Amount = ZERO
    fees: Number = ZERO
    funding: Number = ZERO
    initial_loss: Amount = ZERO
    forced: StrictBool = False
    arrived: StrictBool = True
    bounded: StrictBool = True
    stop_ok: StrictBool = True
    last_ms: Millis
    opened_ms: Millis | None = None

    @property
    def units(self) -> Decimal:
        return self.opened - self.closed

    @property
    def signed(self) -> Decimal:
        return self.spec.sign * self.units

    @property
    def entry(self) -> Decimal:
        return self.open_value / self.opened

    @property
    def realized(self) -> Decimal:
        return self.spec.sign * (
            self.close_value
            - (self.open_value if not self.units else self.closed * self.entry)
        )

    def marked(self, price: Decimal) -> Decimal:
        return (
            self.spec.sign * (self.close_value - self.open_value) + self.signed * price
        )

    def net(self, price: Decimal) -> Decimal:
        return self.marked(price) - self.fees + self.funding


class Part(Frozen):
    leg: Key
    # Positive means buy, negative means sell.
    delta: Number = ZERO
    fee: Number = ZERO
    funding: Number = ZERO
    start: LegSpec | None = None


class Posting(Frozen):
    event_id: Key
    occurred_ms: Millis
    kind: Kind
    asset: Key
    parent: Key
    price: Positive | None = None
    parts: tuple[Part, ...]
    venue_units: Number
    venue_cash: Number
    arrived: StrictBool = True
    bounded: StrictBool = True
    stop_ok: StrictBool = True

    @model_validator(mode="after")
    def valid(self) -> Posting:
        if len({p.leg for p in self.parts}) != len(self.parts):
            raise ValueError("repeated_leg")
        if self.kind == "suspense":
            if self.parts:
                raise ValueError("suspense_unattributed")
            return self
        if (
            not self.parts
            or sum((p.delta for p in self.parts), ZERO) != self.venue_units
        ):
            raise ValueError("inventory_conservation")
        if sum((p.funding - p.fee for p in self.parts), ZERO) != self.venue_cash:
            raise ValueError("cash_conservation")
        if self.kind in ("fill", "adjustment", "forced", "residual"):
            if not self.price or any(p.delta == 0 for p in self.parts):
                raise ValueError("price_and_units_required")
            if self.kind == "adjustment":
                if self.venue_units or self.venue_cash or len(self.parts) != 2:
                    raise ValueError("adjustment_not_flat")
            elif not all(p.delta * self.venue_units > 0 for p in self.parts):
                raise ValueError("fill_direction")
        elif any(p.delta or p.start for p in self.parts):
            raise ValueError("cash_only")
        return self


def apportion(
    total: Decimal, weights: dict[str, Decimal], step: Decimal
) -> dict[str, Decimal]:
    """Conserve rebates and charges down to a currency step. Round by largest remainder."""
    if not weights or step <= 0 or total % step or min(weights.values()) <= 0:
        raise Conflict("unallocatable_cash")
    divisor = sum((Fraction(x) for x in weights.values()), Fraction(0))
    count = int(abs(total) / step)
    exact = {k: count * Fraction(w) / divisor for k, w in weights.items()}
    quanta = {k: int(x) for k, x in exact.items()}
    remaining = count - sum(quanta.values())
    for k in sorted(weights, key=lambda k: (quanta[k] - exact[k], k))[:remaining]:
        quanta[k] += 1
    return {k: n * step * (-1 if total < 0 else 1) for k, n in quanta.items()}


def legs(
    conn: sqlite3.Connection,
    account: str,
    *,
    asset: str | None = None,
    closed: bool = False,
) -> dict[str, Leg]:
    rows = conn.execute(
        """SELECT leg_id,detail FROM pool_legs
            WHERE account=? AND (? IS NULL OR asset=?) AND (? OR closed_ms IS NULL)
            ORDER BY leg_id""",
        (account, asset, asset, closed),
    )
    return {r[0]: Leg.model_validate_json(r[1]) for r in rows}


def signed(inventory: dict[str, Leg], asset: str) -> Decimal:
    return sum((x.signed for x in inventory.values() if x.spec.asset == asset), ZERO)


def apply(book: dict[str, Leg], posting: Posting) -> dict[str, Leg]:
    updated = dict(book)
    with localcontext() as ctx:
        ctx.prec = 96
        for p in posting.parts:
            old = book.get(p.leg)
            if not old:
                if not p.start or p.start.key != p.leg or p.delta * p.start.sign <= 0:
                    raise Conflict("unowned_fill")
                old = Leg(spec=p.start, last_ms=posting.occurred_ms)
            elif p.start and p.start != old.spec:
                raise Conflict("leg_identity_changed")
            if old.spec.asset != posting.asset:
                raise Conflict("wrong_asset")
            changes = {
                "fees": old.fees + p.fee,
                "funding": old.funding + p.funding,
                "last_ms": max(posting.occurred_ms, old.last_ms),
            }
            if p.delta:
                px = posting.price
                n = p.delta * old.spec.sign
                if n > 0:
                    if (
                        not p.start
                        or old.closed
                        or posting.kind not in ("fill", "residual")
                    ):
                        raise Conflict("unexpected_leg_increase")
                    changes.update(
                        opened=old.opened + n,
                        open_value=old.open_value + n * px,
                        opened_ms=min(
                            old.opened_ms
                            if old.opened_ms is not None
                            else posting.occurred_ms,
                            posting.occurred_ms,
                        ),
                        initial_loss=old.initial_loss + n * abs(px - old.spec.stop),
                    )
                elif -n <= old.units:
                    changes.update(
                        closed=old.closed - n, close_value=old.close_value - n * px
                    )
                else:
                    raise Conflict("exit_exceeds_leg")
            changes.update(
                forced=old.forced or posting.kind in ("adjustment", "forced"),
                arrived=old.arrived and posting.arrived,
                bounded=old.bounded and posting.bounded,
                stop_ok=old.stop_ok and posting.stop_ok,
            )
            updated[p.leg] = Leg.model_validate({**old.model_dump(), **changes})
        return updated


def existing(conn: sqlite3.Connection, scope: str, event_id: str) -> Posting | None:
    row = conn.execute(
        "SELECT payload FROM pool_postings WHERE account=? AND event_id=?",
        (scope, event_id),
    ).fetchone()
    return Posting.model_validate_json(row[0]) if row else None


def post(conn: sqlite3.Connection, writer: Writer, posting: Posting, now: int) -> bool:
    """Insert fact and projection together. Conflicting duplicates freeze the account."""
    authorize(conn, writer, now)
    scope = writer.account
    posting = Posting.model_validate(posting)
    prior = existing(conn, scope, posting.event_id)
    if prior:
        if prior != posting:
            advance(conn, writer, now, incident="conflicting_posting")
        return False
    if posting.occurred_ms > now:
        raise Conflict("future_posting")
    inventory = apply(legs(conn, scope, asset=posting.asset, closed=True), posting)
    conn.execute(
        "INSERT INTO pool_postings VALUES(?,?,?,?,?,?)",
        (
            scope,
            posting.event_id,
            posting.occurred_ms,
            now,
            posting.kind,
            encode(posting),
        ),
    )
    for p in posting.parts:
        x = inventory[p.leg]
        conn.execute(
            """INSERT INTO pool_legs VALUES(?,?,?,?,?)
                      ON CONFLICT(account,leg_id) DO UPDATE SET detail=excluded.detail,
                      closed_ms=excluded.closed_ms""",
            (scope, p.leg, posting.asset, encode(x), None if x.units else x.last_ms),
        )
    incident = (
        posting.kind
        if posting.kind in ("suspense", "forced", "adjustment", "residual")
        else None
    )
    if not posting.bounded or not posting.arrived or not posting.stop_ok:
        incident = "execution_telemetry"
    advance(conn, writer, now, incident=incident)
    return True


def rebuild(
    conn: sqlite3.Connection, scope: str, at_ms: int | None = None
) -> dict[str, Leg]:
    """Recompute owned quantities. Use receipt order for late factual corrections."""
    book: dict[str, Leg] = {}
    for row in conn.execute(
        """SELECT payload FROM pool_postings
            WHERE account=? AND (? IS NULL OR occurred_ms<=?) ORDER BY rowid""",
        (scope, at_ms, at_ms),
    ):
        book = apply(book, Posting.model_validate_json(row[0]))
    return book


def inspect(conn: sqlite3.Connection, scope: str, marks: dict[str, Decimal]) -> dict:
    """Independent price P&L identity from signed venue deltas versus virtual legs."""
    with localcontext() as ctx:
        ctx.prec = 96
        book = legs(conn, scope, closed=True)
        complete = book == rebuild(conn, scope)
        venue = gross = total = cash = suspense = ZERO
        for x in book.values():
            if x.units and (x.spec.asset not in marks or marks[x.spec.asset] <= 0):
                raise Conflict("missing_mark")
            px = marks.get(x.spec.asset, ZERO)
            gross += x.marked(px)
            total += x.net(px)
        for row in conn.execute(
            "SELECT payload FROM pool_postings WHERE account=?", (scope,)
        ):
            p = Posting.model_validate_json(row[0])
            change = p.venue_units * (marks.get(p.asset, ZERO) - (p.price or ZERO))
            if p.kind == "suspense":
                complete = False
                suspense += change + p.venue_cash
            else:
                venue += change
                cash += p.venue_cash
        return {
            "gross": gross,
            "net": total,
            "venue": venue,
            "cash": cash,
            "suspense": suspense,
            "matched": complete and venue == gross and gross + cash == total,
            "book": identity(book),
        }


def funding(
    conn: sqlite3.Connection,
    writer: Writer,
    asset: str,
    external_id: str,
    at_ms: int,
    now: int,
    oracle: Decimal,
    rate: Decimal,
    actual: Decimal | None,
) -> bool:
    """Match the actual signed funding posting to settlement inventory, including flat pairs."""
    if not oracle.is_finite() or oracle <= 0 or not rate.is_finite() or at_ms > now:
        raise Conflict("unverified_funding")
    book = rebuild(conn, writer.account, at_ms)
    parts = tuple(
        Part(leg=k, funding=-x.signed * oracle * rate)
        for k, x in sorted(book.items())
        if x.spec.asset == asset and x.units
    )
    if actual is None or not parts or sum((p.funding for p in parts), ZERO) != actual:
        advance(conn, writer, now, incident="funding_unresolved")
        if actual is None:
            return False
        parts = ()
    return post(
        conn,
        writer,
        Posting(
            event_id=identity("funding", external_id),
            parent=external_id,
            occurred_ms=at_ms,
            kind="funding" if parts else "suspense",
            asset=asset,
            parts=parts,
            venue_units=ZERO,
            venue_cash=actual,
        ),
        now,
    )
