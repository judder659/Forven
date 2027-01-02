"""Private execution journal and append-only send index. No keys or signed wire payloads."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from forven.exchange.pool_live.authority import Trust
from forven.exchange.pool_live.custody import Head, write
from forven.exchange.pool_live.facts import Expected
from forven.portfolio import schema
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import encode, identity


def install(c: sqlite3.Connection, anchor: sqlite3.Connection, trust: Trust) -> None:
    """First installation only. Never initialize a missing side of an existing pair."""
    if c is anchor or any(
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone()
        for db in (c, anchor)
    ):
        raise Conflict("installation_already_exists")
    head = Head(sequence=0, nonce=0, digest=identity("hl-first-head", trust.key))
    with write(anchor):
        anchor.execute("""CREATE TABLE fence(sequence INTEGER PRIMARY KEY,nonce INTEGER NOT NULL UNIQUE,
           digest TEXT NOT NULL UNIQUE, previous TEXT, action TEXT UNIQUE, generation INTEGER NOT NULL)""")
        anchor.execute("INSERT INTO fence VALUES(0,0,?,NULL,NULL,0)", (head.digest,))
        anchor.execute(
            "CREATE TABLE claims(effect TEXT PRIMARY KEY,sequence INTEGER NOT NULL REFERENCES fence)"
        )
    with write(c):
        schema.install(c)
        c.execute("""CREATE TABLE hl_identity(id INTEGER PRIMARY KEY CHECK(id=1),trust TEXT UNIQUE,
            head TEXT NOT NULL, session TEXT, through_ms INTEGER NOT NULL DEFAULT 0)""")
        c.execute(
            "INSERT INTO hl_identity(id,trust,head) VALUES(1,?,?)",
            (trust.key, encode(head)),
        )
        c.execute("""CREATE TABLE hl_scopes(epoch INTEGER PRIMARY KEY,packet TEXT NOT NULL UNIQUE,
            release TEXT NOT NULL UNIQUE,design TEXT NOT NULL,provision TEXT NOT NULL UNIQUE,
            at_ms INTEGER NOT NULL)""")
        c.execute("""CREATE TABLE hl_attempts(sequence INTEGER PRIMARY KEY,stamp TEXT NOT NULL,
            digest TEXT UNIQUE,nonce INTEGER NOT NULL,expiry INTEGER NOT NULL,kind TEXT NOT NULL,
            ticket TEXT,generation INTEGER NOT NULL,ack TEXT)""")
        c.execute("""CREATE TABLE hl_orders(cloid TEXT PRIMARY KEY,logical TEXT NOT NULL UNIQUE,oid TEXT UNIQUE,
            sequence INTEGER NOT NULL REFERENCES hl_attempts,expected TEXT NOT NULL, terminal_ms INTEGER)""")
        c.execute("""CREATE TABLE hl_facts(id TEXT PRIMARY KEY,kind TEXT NOT NULL,at_ms INTEGER NOT NULL,
            received_ms INTEGER NOT NULL,payload TEXT NOT NULL)""")
        c.execute("""CREATE TABLE hl_decisions(id TEXT PRIMARY KEY,issued_ms INTEGER NOT NULL,
            outcome TEXT NOT NULL,content TEXT NOT NULL)""")
        c.execute("""CREATE TABLE hl_receipts(id TEXT PRIMARY KEY,accepted_ms INTEGER NOT NULL,
            digest TEXT NOT NULL)""")
        c.execute("""CREATE TABLE hl_crossings(
            account TEXT NOT NULL,intent TEXT NOT NULL,at_ms INTEGER NOT NULL,mark TEXT NOT NULL,
            PRIMARY KEY(account,intent,at_ms),
            FOREIGN KEY(account,intent) REFERENCES pool_orders(account,intent))""")
        c.execute("""CREATE TABLE hl_offset_funding(hour_ms INTEGER NOT NULL,asset TEXT NOT NULL,
            proof TEXT,PRIMARY KEY(hour_ms,asset))""")
        c.execute("""CREATE TABLE hl_emergencies(id TEXT PRIMARY KEY,at_ms INTEGER NOT NULL,
            received_ms INTEGER NOT NULL,proof TEXT NOT NULL,result TEXT NOT NULL)""")
        c.execute("""CREATE TABLE hl_audit(id INTEGER PRIMARY KEY,at_ms INTEGER NOT NULL,
            kind TEXT NOT NULL,detail TEXT NOT NULL)""")


def head(anchor: sqlite3.Connection) -> Head:
    row = anchor.execute(
        "SELECT sequence,nonce,digest FROM fence ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    if not row:
        raise Conflict("anchor_missing")
    return Head(sequence=row[0], nonce=row[1], digest=row[2])


def validate(c: sqlite3.Connection, anchor: sqlite3.Connection, trust: Trust) -> Head:
    row = c.execute("SELECT trust,head FROM hl_identity WHERE id=1").fetchone()
    h = head(anchor)
    if (
        not row
        or row[0] != trust.key
        or row[1] != encode(h)
        or anchor.execute("SELECT digest FROM fence WHERE sequence=0").fetchone()
        != (identity("hl-first-head", trust.key),)
    ):
        raise Conflict("restore_divergence")
    if h.sequence:
        attempt = c.execute(
            "SELECT stamp,generation FROM hl_attempts WHERE sequence=?", (h.sequence,)
        ).fetchone()
        owner = c.execute(
            "SELECT generation FROM pool_owners WHERE account=?",
            (trust.target.account.key,),
        ).fetchone()
        if not attempt or attempt[0] != row[1] or not owner or owner[0] < attempt[1]:
            raise Conflict("journal_behind_signer")
    return h


def claim(
    c: sqlite3.Connection,
    anchor: sqlite3.Connection,
    trust: Trust,
    *,
    now: int,
    expires: int,
    digest: str,
    effects: tuple[str, ...],
    generation: int,
    kind: str,
    expected: tuple[Expected, ...],
    ticket: str | None = None,
) -> Head:
    """Commit uncertainty in both stores before signing. A split commit is a recovery hold."""
    if (
        c.in_transaction
        or not effects
        or len(set(effects)) != len(effects)
        or now >= expires
    ):
        raise Conflict("invalid_attempt")
    with write(anchor):
        old = validate(c, anchor, trust)
        if now < old.nonce - 1000:
            raise Conflict("nonce_regression")
        nonce = max(now, old.nonce + 1)
        if nonce >= expires:
            raise Conflict("nonce_expired")
        new = Head(
            sequence=old.sequence + 1,
            nonce=nonce,
            digest=identity(old, digest, effects, generation, nonce, expires),
        )
        try:
            anchor.execute(
                "INSERT INTO fence VALUES(?,?,?,?,?,?)",
                (new.sequence, nonce, new.digest, old.digest, digest, generation),
            )
            anchor.executemany(
                "INSERT INTO claims VALUES(?,?)", ((e, new.sequence) for e in effects)
            )
        except sqlite3.IntegrityError:
            raise Conflict("effect_already_attempted") from None
    with write(c):
        if not c.execute(
            "UPDATE hl_identity SET head=? WHERE id=1 AND head=?",
            (encode(new), encode(old)),
        ).rowcount:
            raise Conflict("anchor_changed")
        c.execute(
            "INSERT INTO hl_attempts VALUES(?,?,?,?,?,?,?,?,NULL)",
            (
                new.sequence,
                encode(new),
                digest,
                nonce,
                expires,
                kind,
                ticket,
                generation,
            ),
        )
        c.executemany(
            "INSERT INTO hl_orders VALUES(?,?,NULL,?,?,NULL)",
            ((v.cloid, v.logical, new.sequence, encode(v)) for v in expected),
        )
    return new


def audit(c: sqlite3.Connection, at: int, kind: str, detail: object) -> None:
    c.execute(
        "INSERT INTO hl_audit(at_ms,kind,detail) VALUES(?,?,?)",
        (at, kind, encode(detail)),
    )


def owned(c: sqlite3.Connection, *, all_orders: bool = False) -> dict[str, Expected]:
    result = {}
    sql = "SELECT cloid,logical,oid,expected FROM hl_orders"
    if not all_orders:
        sql += " WHERE terminal_ms IS NULL"
    for cloid, logical, oid, raw in c.execute(sql):
        expected = Expected.model_validate_json(raw)
        if expected.logical != logical or expected.cloid != cloid:
            raise Conflict("order_identity_corrupt")
        result[cloid] = expected.model_copy(update={"oid": oid})
    return result


def bind(c: sqlite3.Connection, cloid: str, oid: str) -> None:
    if not c.in_transaction:
        raise Conflict("identity_transaction_required")
    try:
        if not c.execute(
            "UPDATE hl_orders SET oid=? WHERE cloid=? AND (oid IS NULL OR oid=?)",
            (oid, cloid, oid),
        ).rowcount:
            raise Conflict("changed_venue_identity")
    except sqlite3.IntegrityError:
        raise Conflict("duplicate_venue_identity") from None


def terminal(c: sqlite3.Connection, cloids: Iterable[str], at: int) -> None:
    if not c.in_transaction:
        raise Conflict("identity_transaction_required")
    for cloid in cloids:
        if not c.execute(
            "UPDATE hl_orders SET terminal_ms=COALESCE(terminal_ms,?) WHERE cloid=? AND oid IS NOT NULL",
            (at, cloid),
        ).rowcount:
            raise Conflict("unknown_terminal_order")


def quarantined(c: sqlite3.Connection) -> bool:
    return bool(
        c.execute(
            "SELECT 1 FROM hl_audit WHERE kind='cash_quarantine' LIMIT 1"
        ).fetchone()
    )
