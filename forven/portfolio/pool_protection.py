"""Protection is a durable obligation, independently verified for each net change."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Literal

from pydantic import StrictBool

from forven.portfolio.pool_path import would_cross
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
from forven.portfolio.ownership import Writer, advance, authorize, transaction
from forven.portfolio.pool_ledger import Leg, LegSpec, legs, signed
from forven.portfolio.pool_models import Limits, Route
from forven.portfolio.pool_risk import emergency_price


class Stop(Frozen):
    account: Key
    asset: Key
    order_id: Key
    units: Positive
    trigger: Positive
    side: Literal["buy", "sell"]
    reduce_only: StrictBool
    source: Literal["mark", "last", "oracle"]
    resting: StrictBool
    market: StrictBool


class Readback(Frozen):
    account: Key
    asset: Key
    net: Number
    observed_ms: Millis
    complete: StrictBool
    independent: StrictBool
    stops: tuple[Stop, ...]
    virtual_legs: tuple[Key, ...]
    mark: Positive
    replacement: Literal["initial", "atomic", "overlap", "unchanged", "flat"]
    overlap_proven: StrictBool = False


class Coverage(Frozen):
    account: Key
    asset: Key
    book: Key
    deadline: Millis | None
    confirmed_ms: Millis | None
    stop: Stop | None
    retire: tuple[Key, ...] = ()
    incident: Key | None = None


def expected(
    book: dict[str, Leg], asset: str, limits: Limits, route: Route, gap: Decimal
) -> Decimal | None:
    net = signed(book, asset)
    if not net:
        return None
    side = 1 if net > 0 else -1
    prices = [
        x.spec.stop
        for x in book.values()
        if x.units and x.spec.asset == asset and x.spec.sign == side
    ]
    if not prices or not route.protection_verified or route.asset != asset:
        raise Conflict("stop_route_unknown")
    return emergency_price(
        (min if side > 0 else max)(prices), side, limits, route, gap
    )[0]


def identity_of(book: dict[str, Leg]) -> str:
    # An attribution-only fee event cannot cancel otherwise valid coverage.
    return identity(
        tuple((k, x.spec, x.units) for k, x in sorted(book.items()) if x.units)
    )


def due(
    conn: sqlite3.Connection, scope: str, asset: str, at: int, *, timeout: int = 10_000
) -> int:
    """A second fill, cancellation or restart can only shorten an outstanding deadline."""
    transaction(conn)
    if not 0 < timeout <= 10_000 or at < 0:
        raise Conflict("invalid_protection_clock")
    deadline = at + timeout
    event(
        conn,
        scope,
        identity("coverage_due", asset, at, timeout),
        "coverage_due",
        asset,
        at,
        at,
        {"deadline": deadline},
    )
    conn.execute(
        """INSERT INTO pool_protection(account,asset,due_ms) VALUES(?,?,?)
           ON CONFLICT(account,asset) DO UPDATE SET due_ms=MIN(COALESCE(due_ms,excluded.due_ms),excluded.due_ms)""",
        (scope, asset, deadline),
    )
    return conn.execute(
        "SELECT due_ms FROM pool_protection WHERE account=? AND asset=?", (scope, asset)
    ).fetchone()[0]


def current(conn: sqlite3.Connection, scope: str, asset: str) -> Coverage | None:
    row = conn.execute(
        "SELECT receipt,due_ms FROM pool_protection WHERE account=? AND asset=?",
        (scope, asset),
    ).fetchone()
    if not row:
        return None
    if row[0]:
        return Coverage.model_validate_json(row[0]).model_copy(
            update={"deadline": row[1]}
        )
    return Coverage(
        account=scope,
        asset=asset,
        book="unknown",
        deadline=row[1],
        confirmed_ms=None,
        stop=None,
    )


def verified(
    conn: sqlite3.Connection, scope: str, asset: str, *, now: int | None = None
) -> bool:
    book = legs(conn, scope, asset=asset)
    c = current(conn, scope, asset)
    if not c:
        return not book
    return bool(
        c.deadline is None
        and c.confirmed_ms is not None
        and not c.incident
        and not c.retire
        and (now is None or 0 <= now - c.confirmed_ms <= 1000)
        and c.book == identity_of(book)
        and bool(c.stop) == bool(signed(book, asset))
    )


def triggered(spec: LegSpec, mark: Decimal) -> bool:
    if not mark or mark <= 0:
        raise Conflict("mark_missing")
    return would_cross(spec.sign, spec.stop, spec.target, mark)


def virtual_triggers(
    inventory: dict[str, Leg], prices: dict[str, Decimal]
) -> tuple[str, ...]:
    hit = []
    for key, leg in sorted(inventory.items()):
        mark = prices.get(leg.spec.asset)
        if not mark or mark <= 0:
            raise Conflict("mark_missing")
        if triggered(leg.spec, mark):
            hit.append(key)
    return tuple(hit)


def _choose(
    proof: Readback,
    book: dict[str, Leg],
    old: Coverage | None,
    trigger: Decimal | None,
    size: Decimal,
) -> tuple[Stop | None, tuple[str, ...]]:
    if set(proof.virtual_legs) != set(book) or len(proof.virtual_legs) != len(book):
        raise Conflict("unwatched_legs")
    if not size:
        if proof.stops or proof.replacement != "flat":
            raise Conflict("flat_stop_unresolved")
        return None, ()
    expected_side = "sell" if size > 0 else "buy"
    matched = [
        s
        for s in proof.stops
        if s.asset == proof.asset
        and s.account == proof.account
        and s.units == abs(size)
        and s.trigger == trigger
        and s.side == expected_side
        and s.reduce_only
        and s.source == "mark"
        and s.resting
        and s.market
    ]
    if not matched or trigger is None or (proof.mark - trigger) * size <= 0:
        raise Conflict("stop_mismatch")
    prior = old.stop if old else None
    if len(proof.stops) == 1:
        if prior and prior != matched[0] and proof.replacement != "atomic":
            raise Conflict("unsupported_stop_replacement")
        if proof.replacement == "flat":
            raise Conflict("invalid_stop_transition")
        return matched[0], ()
    if (
        not prior
        or len(proof.stops) != 2
        or proof.replacement != "overlap"
        or not proof.overlap_proven
        or prior not in proof.stops
        or prior.side != expected_side
    ):
        raise Conflict("unsupported_stop_overlap")
    replacement = next((s for s in matched if s.order_id != prior.order_id), None)
    if not replacement:
        raise Conflict("replacement_missing")
    return replacement, (prior.order_id,)


def verify(
    conn: sqlite3.Connection,
    writer: Writer,
    proof: Readback,
    now: int,
    limits: Limits,
    route: Route,
    gap: Decimal,
    *,
    max_age: int = 1000,
) -> Coverage:
    """Only a complete read after the last changed quantity can clear the clock."""
    authorize(conn, writer, now)
    scope, asset = writer.account, proof.asset
    old = current(conn, scope, asset)
    book = legs(conn, scope, asset=asset)
    net = signed(book, asset)
    deadline = old.deadline if old else None
    try:
        if (
            not proof.independent
            or not proof.complete
            or proof.account != scope
            or proof.net != net
            or route.asset != asset
            or not 0 <= now - proof.observed_ms <= max_age
            or old
            and old.confirmed_ms
            and proof.observed_ms < old.confirmed_ms
        ):
            raise Conflict("unverified_protection")
        last = conn.execute(
            "SELECT MAX(occurred_ms) FROM pool_postings WHERE account=? AND "
            "json_extract(payload,'$.asset')=?",
            (scope, asset),
        ).fetchone()[0]
        if last is not None and last > proof.observed_ms:
            raise Conflict("protection_predates_fill")
        changed = conn.execute(
            """SELECT MAX(occurred_ms) FROM portfolio_events
                WHERE scope=? AND subject=? AND kind='coverage_due'""",
            (scope, asset),
        ).fetchone()[0]
        if changed is not None and changed > proof.observed_ms:
            raise Conflict("protection_predates_change")
        triggered = set(virtual_triggers(book, {asset: proof.mark}))
        if triggered:
            # Only the independent service may attest physical protection while
            # a virtual exit is triggered. Every affected leg must already be
            # durably queued in full. This can never clear the entry veto.
            queued = {
                k
                for k, units, when in conn.execute(
                    "SELECT leg_id,units,due_ms FROM pool_exits WHERE account=?",
                    (scope,),
                )
                if k in book and Decimal(units) == book[k].units and when <= now
            }
            if not writer.venue or not triggered <= queued:
                raise Conflict("virtual_exit_due")
        trigger = expected(book, asset, limits, route, gap)
        stop, retire = _choose(proof, book, old, trigger, net)
    except (Conflict, ValueError, ArithmeticError) as exc:
        problem = str(exc) if isinstance(exc, Conflict) else "invalid_stop_grid"
        deadline = due(conn, scope, asset, now)
        advance(conn, writer, now, incident=problem)
        return Coverage(
            account=scope,
            asset=asset,
            book=identity_of(book),
            deadline=deadline,
            confirmed_ms=None,
            stop=old.stop if old else None,
            incident=problem,
        )
    issue = "protection_late" if deadline is not None and now > deadline else None
    # While the send outcome is unknown, a snapshot cannot prove terminal inventory.
    unknown = conn.execute(
        """SELECT 1 FROM pool_orders WHERE account=? AND asset=? AND terminal_ms IS NULL
                            AND state IN ('unknown','sending','cancel_requested')""",
        (scope, asset),
    ).fetchone()
    if unknown or retire:
        deadline = due(conn, scope, asset, now)
    else:
        deadline = None
    coverage = Coverage(
        account=scope,
        asset=asset,
        book=identity_of(book),
        deadline=deadline,
        confirmed_ms=proof.observed_ms,
        stop=stop,
        retire=retire,
        incident=issue,
    )
    if not event(
        conn,
        scope,
        identity("coverage", proof, coverage.book),
        "coverage",
        asset,
        proof.observed_ms,
        now,
        {"readback": proof, "book": coverage.book, "late": bool(issue)},
    ):
        if old:
            return old
        raise Conflict("coverage_replay")
    if not book and deadline is None:
        conn.execute(
            "DELETE FROM pool_protection WHERE account=? AND asset=?", (scope, asset)
        )
    else:
        conn.execute(
            """INSERT INTO pool_protection VALUES(?,?,?,?,?)
            ON CONFLICT(account,asset) DO UPDATE SET due_ms=excluded.due_ms,verified_ms=excluded.verified_ms,
            receipt=excluded.receipt""",
            (scope, asset, deadline, proof.observed_ms, encode(coverage)),
        )
    advance(conn, writer, now, incident=issue)
    return coverage


def alarms(
    conn: sqlite3.Connection,
    account: str,
    now: int,
    *,
    heartbeat: int | None,
    feed_current: bool,
    db_current: bool = True,
    timeout: int = 60_000,
) -> tuple[str, ...]:
    """Read-only watchdog. Safe to run in a separate process with no trading capability."""
    issues = []
    if not db_current:
        issues.append("database_unavailable")
    if not feed_current:
        issues.append("feed_unavailable")
    if heartbeat is None or not 0 <= now - heartbeat < min(timeout, 60_000):
        issues.append("heartbeat_lost")
    try:
        rows = conn.execute(
            "SELECT asset FROM pool_protection WHERE account=? AND due_ms<=? ORDER BY asset",
            (account, now),
        ).fetchall()
        issues.extend("unprotected:" + row[0] for row in rows)
        for item in legs(conn, account).values():
            if not current(conn, account, item.spec.asset):
                issues.append("coverage_missing:" + item.spec.asset)
    except (sqlite3.Error, ValueError):
        issues.append("database_unavailable")
    return tuple(dict.fromkeys(issues))
