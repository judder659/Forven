"""Independent, one-shot watch for the offline pool. Query-only process, no credentials."""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from pydantic import StrictBool

from forven.portfolio import pool_protection as guard
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Frozen, Key, Millis, Positive, encode
from forven.portfolio.ownership import Writer, advance, authorize
from forven.portfolio.pool_ledger import legs, signed


class Pulse(Frozen):
    at_ms: Millis
    as_of_ms: Millis
    prices: dict[Key, Positive]
    feed_ok: StrictBool


def publish(conn: sqlite3.Connection, w: Writer, update: Pulse) -> None:
    """The scheduler, not the watchdog, writes the heartbeat."""
    owner = authorize(conn, w, update.at_ms)
    if update.as_of_ms > update.at_ms:
        raise Conflict("future_mark")
    if not conn.execute(
        """INSERT INTO pool_heartbeat VALUES(?,?,?,?,?,?,?) ON CONFLICT(account)
        DO UPDATE SET epoch=excluded.epoch,at_ms=excluded.at_ms,generation=excluded.generation,
        feed_ok=excluded.feed_ok,as_of_ms=excluded.as_of_ms,prices=excluded.prices
        WHERE excluded.at_ms>pool_heartbeat.at_ms AND excluded.as_of_ms>=pool_heartbeat.as_of_ms""",
        (
            w.account,
            w.epoch,
            update.at_ms,
            owner["generation"],
            int(update.feed_ok),
            update.as_of_ms,
            encode(update.prices),
        ),
    ).rowcount:
        raise Conflict("heartbeat_regression")


def inspect(
    conn: sqlite3.Connection,
    account: str,
    now: int,
    *,
    silence_ms: int = 60_000,
    freshness_ms: int = 1000,
) -> dict:
    owner = conn.execute(
        "SELECT epoch,state,incident,last_ms FROM pool_owners WHERE account=?",
        (account,),
    ).fetchone()
    if not owner:
        raise Conflict("owner_missing")
    row = conn.execute(
        """SELECT at_ms,feed_ok,as_of_ms,prices FROM pool_heartbeat WHERE account=? AND epoch=?""",
        (account, owner[0]),
    ).fetchone()
    fresh = bool(
        row and row[1] and 0 <= now - row[2] <= freshness_ms and row[2] <= row[0]
    )
    problems = list(
        guard.alarms(
            conn,
            account,
            now,
            heartbeat=row[0] if row else None,
            feed_current=fresh,
            timeout=min(silence_ms, 60_000),
        )
    )
    if owner[2]:
        problems.append("incident:" + owner[2])
    if now < owner[3]:
        problems.append("clock_regression")
    book = legs(conn, account)
    prices = {k: Decimal(v) for k, v in json.loads(row[3]).items()} if fresh else {}
    for asset in sorted({x.spec.asset for x in book.values()}):
        p = guard.current(conn, account, asset)
        if asset not in prices or not prices[asset].is_finite() or prices[asset] <= 0:
            problems.append("mark_unknown:" + asset)
            continue
        if not guard.verified(conn, account, asset):
            if not p or p.incident or p.deadline is None or p.deadline <= now:
                problems.append("coverage_unverified:" + asset)
        if p and p.stop and (prices[asset] - p.stop.trigger) * signed(book, asset) <= 0:
            problems.append("stop_crossed_without_flat:" + asset)
    # A net-zero wallet can still have multiple due exits.
    if fresh and all(
        x.spec.asset in prices
        and prices[x.spec.asset].is_finite()
        and prices[x.spec.asset] > 0
        for x in book.values()
    ):
        problems.extend(
            "virtual_exit_due:" + k for k in guard.virtual_triggers(book, prices)
        )
    for asset, state in conn.execute(
        """SELECT asset,state FROM pool_orders WHERE account=?
        AND terminal_ms IS NULL AND (state='unknown' OR (state='sending' AND sent_ms<=?))""",
        (account, now - 10_000),
    ):
        problems.append("unresolved_" + state + ":" + asset)
    for asset, reason in conn.execute(
        "SELECT DISTINCT asset,reason FROM pool_exits JOIN pool_legs USING(account,leg_id) WHERE account=? AND reason!='closing'",
        (account,),
    ):
        problems.append("exit_held:" + asset + ":" + reason)
    for asset, effect in conn.execute(
        """SELECT asset,effect FROM pool_effects WHERE account=?
             AND settled_ms IS NULL AND started_ms<=?""",
        (account, now - 10_000),
    ):
        problems.append("maintenance_unknown:" + asset + ":" + effect)
    return {
        "version": 1,
        "as_of_ms": now,
        "posture": owner[1],
        "heartbeat_ms": row[0] if row else None,
        "issues": list(dict.fromkeys(problems)),
        "open_legs": len(book),
        "activation_allowed": False,
        "status": "alert" if problems else "ok",
    }


def latch(conn: sqlite3.Connection, w: Writer, now: int) -> tuple[str, ...]:
    """Writer-side response when the watcher has flagged a problem."""
    owner = authorize(conn, w, now)
    issues = inspect(conn, w.account, now)["issues"]
    if issues and not owner["incident"]:
        advance(conn, w, now, incident=issues[0])
    return tuple(issues)


def read(path: Path, scope: str, now: int) -> dict:
    try:
        with closing(
            sqlite3.connect(
                path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25
            )
        ) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            return inspect(conn, scope, now)
    except (OSError, ValueError, sqlite3.Error, ArithmeticError, TypeError):
        return {
            "version": 1,
            "as_of_ms": now,
            "issues": ["database_unavailable"],
            "status": "alert",
            "activation_allowed": False,
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--scope", required=True)
    args = parser.parse_args()
    result = read(args.database, args.scope, time.time_ns() // 1_000_000)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
