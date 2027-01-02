"""Durable shadow delivery using only a disposable SQLite database and local decisions."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from threading import Barrier

import pytest

from forven.research_missions import events


def _time(seconds: int) -> str:
    return (datetime(2026, 12, 30, tzinfo=timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="microseconds")


def _open(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@pytest.fixture()
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    with closing(_open(tmp_path / "shadow.sqlite")) as conn:
        events.install_schema(conn)
        conn.execute("CREATE TABLE effects (id INTEGER PRIMARY KEY)")
        yield conn


def _enqueue(conn: sqlite3.Connection, sequence: int = 1, source: str = "mission") -> bool:
    return events.enqueue(
        conn, source=source, sequence=sequence, source_id="ref", version=1, mission_id="m",
        created_at="2026-12-29T20:00:00-04:00",
    )


def _claim(conn: sqlite3.Connection, seconds: int) -> events.Lease | None:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        return events.claim(conn, _time(seconds))


def _decide(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    conn.execute("INSERT INTO effects VALUES(?)", (row["id"],))
    return {"action": "stop", "version": row["version"]}


def test_capture_and_receipt_share_their_respective_transactions(db: sqlite3.Connection) -> None:
    db.execute("BEGIN IMMEDIATE")
    assert _enqueue(db)
    db.rollback()
    assert _claim(db, 0) is None

    with db:
        assert _enqueue(db)
        assert not _enqueue(db)
    assert _claim(db, -1) is None
    original = _claim(db, 0)
    assert original
    db.execute("BEGIN IMMEDIATE")
    assert events.deliver(db, original, _time(1), _decide)
    db.rollback()  # Process died after deciding but before commit.
    assert not db.execute("SELECT * FROM effects").fetchall()
    assert not db.execute("SELECT * FROM research_delivery_receipts").fetchall()

    assert _claim(db, 30) is None
    assert _claim(db, 34) is None
    retry = _claim(db, 35)
    assert retry and retry.token != original.token and retry.outbox_id == original.outbox_id
    with db:
        db.execute("BEGIN IMMEDIATE")
        assert not events.deliver(db, original, _time(36), _decide)
        assert events.deliver(db, retry, _time(36), _decide)
    events.install_schema(db)
    with db:
        db.execute("BEGIN IMMEDIATE")
        assert not _enqueue(db)
        assert not events.deliver(db, retry, _time(37), _decide)
    assert _claim(db, 200) is None
    assert db.execute("SELECT count(*) FROM effects").fetchone()[0] == 1
    receipt, = db.execute("SELECT * FROM research_delivery_receipts")
    assert json.loads(receipt["decision_json"]) == {"action": "stop", "version": 1}
    row, = db.execute("SELECT * FROM research_outbox")
    assert (row["state"], row["attempts"], row["last_error"]) == ("delivered", 2, None)
    for sql in ("DELETE FROM research_delivery_receipts", "UPDATE research_delivery_receipts SET decision_json='{}'"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"), db:
            db.execute(sql)


def test_two_connections_claim_one_delivery(db: sqlite3.Connection, tmp_path: Path) -> None:
    with db:
        assert _enqueue(db)
    start = Barrier(2)

    def compete() -> events.Lease | None:
        with closing(_open(tmp_path / "shadow.sqlite")) as worker:
            start.wait(timeout=5)
            return _claim(worker, 0)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(compete) for _ in range(2)]
        leases = [future.result() for future in futures]
    assert len([lease for lease in leases if lease]) == 1
    assert db.execute("SELECT attempts FROM research_outbox").fetchone()[0] == 1


@pytest.mark.parametrize("cause", ["raised", "invalid", "oversized", "nonfinite"])
def test_failed_attempt_rolls_back_effects_and_exhausts_retries(
    db: sqlite3.Connection, cause: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(events, "monotonic", lambda: 0.)

    def failure(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
        _decide(conn, row)
        if cause == "raised":
            raise ValueError("sensitive detail")
        return {"invalid": {}, "oversized": {"data": "x" * 8192}, "nonfinite": {"value": float("nan")}}[cause]

    with db:
        assert _enqueue(db)
    for seconds in (0, 5, 15):
        lease = _claim(db, seconds)
        assert lease
        with db:
            db.execute("BEGIN IMMEDIATE")
            assert not events.deliver(db, lease, _time(seconds), failure)
            assert not _enqueue(db)
        assert _claim(db, seconds + 4) is None
    assert _claim(db, 900) is None
    row, = db.execute("SELECT * FROM research_outbox")
    assert (row["state"], row["attempts"], row["last_error"]) == ("failed", 3, "decision_failed")
    assert not db.execute("SELECT * FROM effects").fetchall()
    assert not db.execute("SELECT * FROM research_delivery_receipts").fetchall()
    with db:
        assert _enqueue(db, 2)
    assert _claim(db, 901)


def test_expired_lease_burst_never_starves_pending_work(db: sqlite3.Connection) -> None:
    with db:
        for seq in range(1, 26):
            assert _enqueue(db, seq)
        assert _enqueue(db, source="observation")
    for _ in range(25):
        assert _claim(db, 0)
    next_lease = _claim(db, 30)
    assert next_lease
    assert db.execute("SELECT count(*) FROM research_outbox WHERE last_error='lease_expired'").fetchone()[0] < 25
    with db:
        db.execute("BEGIN IMMEDIATE")
        assert events.deliver(db, next_lease, _time(31), _decide)
    assert db.execute("SELECT source FROM research_delivery_receipts").fetchone()[0] == "observation"


def test_three_crashes_enter_failed_queue(db: sqlite3.Connection) -> None:
    with db:
        assert _enqueue(db)
    for seconds in (0, 35, 75):
        assert _claim(db, seconds)
        assert _claim(db, seconds + 30) is None
    assert _claim(db, 10_000) is None
    row, = db.execute("SELECT * FROM research_outbox")
    assert (row["state"], row["attempts"], row["last_error"]) == ("failed", 3, "lease_expired")


def test_expiry_before_or_during_decision_withholds_receipt(db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    with db:
        assert _enqueue(db)
    first = _claim(db, 0)
    assert first
    with db:
        db.execute("BEGIN IMMEDIATE")
        assert not events.deliver(db, first, first.until, lambda *_: pytest.fail("Expired callback"))
    retry = _claim(db, 35)
    assert retry
    with db, monkeypatch.context() as patch:
        db.execute("BEGIN IMMEDIATE")
        times = iter([1., 3.])
        patch.setattr(events, "monotonic", lambda: next(times))
        assert not events.deliver(db, retry, _time(64), _decide)
    assert not db.execute("SELECT * FROM effects").fetchall()
    assert not db.execute("SELECT * FROM research_delivery_receipts").fetchall()
    assert db.execute("SELECT last_error FROM research_outbox").fetchone()[0] == "lease_expired"
    assert _claim(db, 75) is None
    assert _claim(db, 76)
