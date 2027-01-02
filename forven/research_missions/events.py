"""Shadow delivery for persisted research events, with no dispatch authority.

Each source sequence identifies a single immutable event in its own table.
The consumer produces only a local decision receipt. No follow-up events,
provider calls or external effects are allowed from the decision callback.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from time import monotonic
from typing import Any
from uuid import uuid4

from forven.research_missions.journal import encode, get


CONSUMER = "shadow"
LEASE_SECONDS = 30
MAX_ATTEMPTS = 3
_RECOVERY_BATCH = 16


@dataclass(frozen=True)
class Lease:
    outbox_id: int
    token: str
    until: str


def install_schema(conn: sqlite3.Connection) -> None:
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS research_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            consumer TEXT NOT NULL, source TEXT NOT NULL CHECK(source IN ('mission','observation','proposal','signal')),
            sequence INTEGER NOT NULL CHECK(sequence>0), source_id TEXT NOT NULL,
            version INTEGER CHECK(version>0), mission_id TEXT, created_at TEXT,
            depth INTEGER NOT NULL DEFAULT 0 CHECK(depth=0),
            state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','leased','failed','delivered')),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts BETWEEN 0 AND {MAX_ATTEMPTS}),
            due_at TEXT, lease_token TEXT, lease_until TEXT,
            last_error TEXT CHECK(last_error IN ('lease_expired','decision_failed','invalid_header')),
            CHECK((state='failed' AND last_error IS 'invalid_header') OR
                  (version IS NOT NULL AND created_at IS NOT NULL AND due_at IS NOT NULL)),
            CHECK((state='leased')=(lease_token IS NOT NULL)),
            CHECK((state='leased')=(lease_until IS NOT NULL)),
            UNIQUE(consumer,source,sequence)
        )
    """)
    # The progress cursor may advance past an event once its identity is
    # durable. A retry can only update delivery metadata for that same event.
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS research_outbox_keep_source
        BEFORE UPDATE OF id,consumer,source,sequence,source_id,mission_id,version,created_at,depth ON research_outbox
        BEGIN SELECT RAISE(ABORT,'Research event identity is immutable'); END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS research_outbox_keep_event BEFORE DELETE ON research_outbox
        BEGIN SELECT RAISE(ABORT,'Research deliveries must retain their source'); END
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_research_due ON research_outbox(consumer,state,due_at,id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_research_expiry ON research_outbox(consumer,state,lease_until,id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_research_source ON research_outbox(source,source_id,version)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_delivery_receipts (
            delivery_id INTEGER PRIMARY KEY, outbox_id INTEGER NOT NULL UNIQUE REFERENCES research_outbox(id),
            consumer TEXT NOT NULL, source TEXT NOT NULL, sequence INTEGER NOT NULL,
            decision_json TEXT NOT NULL CHECK(length(decision_json)<=8192),
            created_at TEXT NOT NULL, UNIQUE(consumer,source,sequence)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_shadow_delivered ON research_delivery_receipts(consumer,delivery_id)")
    for op in ("UPDATE", "DELETE"):
        conn.execute(f"""
            CREATE TRIGGER IF NOT EXISTS research_delivery_receipts_deny_{op}
            BEFORE {op} ON research_delivery_receipts
            BEGIN SELECT RAISE(ABORT,'Research decisions are append-only'); END
        """)


def upgrade_sources(conn: sqlite3.Connection) -> None:
    """Widen the original CHECK atomically, preserving event IDs, leases and receipt order."""
    sql, = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='research_outbox'").fetchone()
    if "'signal'" in sql:
        return
    # The child references the original parent until both copies are complete.
    # Never disable foreign keys or release the migration's outer transaction.
    conn.execute("ALTER TABLE research_delivery_receipts RENAME TO shadow_prior_receipts")
    conn.execute("ALTER TABLE research_outbox RENAME TO shadow_prior_outbox")
    install_schema(conn)
    for table, old in (("research_outbox", "shadow_prior_outbox"),
                       ("research_delivery_receipts", "shadow_prior_receipts")):
        columns = ",".join(r[1] for r in conn.execute(f"PRAGMA table_info({table})"))
        conn.execute(f"INSERT INTO {table} ({columns}) SELECT {columns} FROM {old}")
    conn.execute("DROP TABLE shadow_prior_receipts")
    conn.execute("DROP TABLE shadow_prior_outbox")
    # The original index and trigger names belonged to the old tables until DROP.
    install_schema(conn)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_research_outbox_page ON research_outbox(consumer,state,id)")


def _utc(timestamp: str) -> datetime:
    dt = datetime.fromisoformat(timestamp)
    if dt.tzinfo is None:
        raise ValueError("Research delivery requires a timestamp with an offset.")
    return dt.astimezone(timezone.utc)


def _stamp(instant: datetime) -> str:
    return instant.isoformat(timespec="microseconds")


def enqueue(
    conn: sqlite3.Connection, *, source: str, sequence: int, source_id: str, version: int,
    mission_id: str | None, created_at: str,
) -> bool:
    """Capture causation in the producer transaction. Replays never reset delivery state."""
    try:
        due = _stamp(_utc(created_at))
        if type(version) is not int or not 0 < version < 2**53:
            raise ValueError("Invalid version")
    except (TypeError, ValueError, OverflowError):
        # Isolate a damaged legacy header without assigning it an invented
        # time or revision. Do not let it stall unrelated delivery or billing.
        return conn.execute("""
            INSERT INTO research_outbox(consumer,source,sequence,source_id,mission_id,state,last_error)
            VALUES(?,?,?,?,?,'failed','invalid_header') ON CONFLICT(consumer,source,sequence) DO NOTHING
        """, (CONSUMER, source, sequence, source_id, mission_id)).rowcount == 1
    return conn.execute("""
        INSERT INTO research_outbox(consumer,source,sequence,source_id,version,mission_id,created_at,due_at)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(consumer,source,sequence) DO NOTHING
    """, (CONSUMER, source, sequence, source_id, version, mission_id, created_at, due)).rowcount == 1


# Only persisted headers are copied. Source text, evidence and provider payloads
# never enter the queue. The same projection serves new inserts and recovery.
HEADERS = {
    "mission": """SELECT sequence,mission_id AS source_id,version,mission_id,created_at FROM research_events""",
    "observation": """SELECT sequence,id AS source_id,1 AS version,NULL AS mission_id,created_at
                      FROM research_portfolio_observations""",
    "proposal": """SELECT sequence,id AS source_id,version,mission_id,created_at FROM research_proposals""",
}


def cursor(conn: sqlite3.Connection, source: str) -> int:
    row = conn.execute("SELECT sequence FROM research_shadow_cursors WHERE source=?", (source,)).fetchone()
    return row[0] if row else 0


def advance(conn: sqlite3.Connection, source: str, sequence: int) -> None:
    conn.execute("""INSERT INTO research_shadow_cursors(source,sequence) VALUES(?,?)
                    ON CONFLICT(source) DO UPDATE SET sequence=excluded.sequence""", (source, sequence))


def capture(conn: sqlite3.Connection, source: str, sequence: int) -> None:
    """Called by opted-in producers in the transaction that appended the record."""
    row = conn.execute(HEADERS[source] + " WHERE sequence=?", (sequence,)).fetchone()
    enqueue(conn, source=source, **dict(row))
    # A newer insert cannot skip records written before opt-in or by an older producer.
    if sequence == cursor(conn, source) + 1:
        advance(conn, source, sequence)


def record(
    conn: sqlite3.Connection, mission_id: str, action: str, timestamp: str, *,
    shadow_enabled: Callable[[], bool], actor: str = "worker", command_id: str | None = None, prior: str | None = None,
    reason: str | None = None, payload: dict[str, Any] | None = None,
) -> None:
    mission = get(conn, mission_id)
    if prior is None and action != "create":
        prior = mission["state"]
    inserted = conn.execute(
        """INSERT INTO research_events(mission_id,actor,action,command_id,version,from_state,to_state,
                reason,payload_json,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (mission_id, actor, action, command_id, mission["version"], prior, mission["state"],
         reason, json.dumps(payload or {}, ensure_ascii=False, allow_nan=False, sort_keys=True), timestamp),
    )
    if inserted.rowcount and shadow_enabled():
        capture(conn, "mission", inserted.lastrowid)


def _defer(conn: sqlite3.Connection, row: sqlite3.Row, now: datetime, error: str) -> None:
    exhausted = row["attempts"] >= MAX_ATTEMPTS
    due = now if exhausted else now + timedelta(seconds=5 * 2 ** (row["attempts"] - 1))
    conn.execute("""
        UPDATE research_outbox SET state=?,due_at=?,last_error=?,lease_token=NULL,lease_until=NULL
        WHERE id=? AND state='leased' AND lease_token=?
    """, ("failed" if exhausted else "pending", _stamp(due), error, row["id"], row["lease_token"]))


def claim(conn: sqlite3.Connection, now: str) -> Lease | None:
    """Run inside a short immediate transaction. Commit the claim before deciding."""
    if not conn.in_transaction:
        raise RuntimeError("Research delivery requires a transaction.")
    instant = _utc(now)
    stamp = _stamp(instant)
    # Charge a crash to its original attempt and bound restart traffic.
    expired = conn.execute("""
        SELECT id,lease_token,attempts FROM research_outbox
        WHERE consumer=? AND state='leased' AND lease_until<=?
        ORDER BY lease_until,id LIMIT ?
    """, (CONSUMER, stamp, _RECOVERY_BATCH)).fetchall()
    for row in expired:
        _defer(conn, row, instant, "lease_expired")

    pending = conn.execute("""
        SELECT id FROM research_outbox WHERE consumer=? AND state='pending' AND due_at<=?
            AND attempts<? ORDER BY due_at,id LIMIT 1
    """, (CONSUMER, stamp, MAX_ATTEMPTS)).fetchone()
    if not pending:
        return None
    lease = Lease(pending[0], uuid4().hex, _stamp(instant + timedelta(seconds=LEASE_SECONDS)))
    claimed = conn.execute("""
        UPDATE research_outbox SET state='leased',attempts=attempts+1,lease_token=?,lease_until=?
        WHERE id=? AND state='pending'
    """, (lease.token, lease.until, lease.outbox_id)).rowcount
    return lease if claimed else None


def deliver(
    conn: sqlite3.Connection, lease: Lease, now: str, decide: Callable[[sqlite3.Connection, sqlite3.Row], dict],
) -> bool:
    """Commit one decision with its acknowledgment in the caller's immediate transaction."""
    if not conn.in_transaction:
        raise RuntimeError("Research delivery requires a transaction.")
    started = monotonic()
    instant = _utc(now)
    row = conn.execute("""
        SELECT * FROM research_outbox WHERE id=? AND consumer=? AND state='leased'
            AND lease_token=? AND lease_until=?
    """, (lease.outbox_id, CONSUMER, lease.token, lease.until)).fetchone()
    if not row:
        return False
    until = _utc(lease.until)
    if instant >= until:
        _defer(conn, row, instant, "lease_expired")
        return False

    conn.execute("SAVEPOINT research_delivery")
    finished = None
    try:
        decision = decide(conn, row)
        if not isinstance(decision, dict) or not decision:
            raise ValueError("Expected a structured shadow decision.")
        conn.execute("""
            INSERT INTO research_delivery_receipts(outbox_id,consumer,source,sequence,decision_json,created_at)
            VALUES(?,?,?,?,?,?)
        """, (row["id"], CONSUMER, row["source"], row["sequence"], encode(decision), _stamp(instant)))
        accepted = conn.execute("""
            UPDATE research_outbox SET state='delivered',lease_token=NULL,lease_until=NULL,last_error=NULL
            WHERE id=? AND state='leased' AND lease_token=?
        """, (lease.outbox_id, lease.token)).rowcount
        finished = instant + timedelta(seconds=monotonic() - started)
        if not accepted or finished >= until:
            raise TimeoutError
    except Exception:
        # Never retain the failing callback's writes, exception text or a
        # partial receipt. An interrupted outer transaction recovers by lease.
        conn.execute("ROLLBACK TO research_delivery")
        finished = finished or instant + timedelta(seconds=monotonic() - started)
        _defer(conn, row, finished, "lease_expired" if finished >= until else "decision_failed")
        return False
    finally:
        conn.execute("RELEASE research_delivery")
    return True
