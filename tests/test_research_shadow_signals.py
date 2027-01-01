"""Production shadow paths on disposable profiles, with a virtual UTC clock."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import sqlite3

from fastapi.testclient import TestClient
import pytest

from forven import db, migrations
from forven.research_missions import coordination, events, policy, shadow_clock, shadow_signals
from forven.research_missions.models import MissionError
from tests.mission_helpers import create, scalar
from tests.test_research_coordination import client as client, paper as paper


def at(minutes: int) -> str:
    return (datetime(2026, 12, 27, 23, 57, tzinfo=timezone.utc) + timedelta(minutes=minutes)).isoformat(
        timespec="microseconds")


def sample(code: str = "queue_replay", fingerprint: str = "a") -> dict:
    return {"key": "creation", "version": 1, "code": code, "fingerprint": fingerprint * 64}


def test_upgrade_preserves_original_receipts_claims_and_guards(client: TestClient) -> None:
    # Install the preceding outbox definition, including its narrower source CHECK.
    with db.get_db_immediate() as conn:
        old = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='research_outbox'").fetchone()[0]
        for name in ("research_delivery_receipts", "research_outbox"):
            conn.execute("DROP TABLE " + name)
        conn.execute(old.replace(",'signal'", ""))
        events.install_schema(conn)
        for seq in (1, 2, 3):
            events.enqueue(conn, source="mission", sequence=seq, version=1, source_id="demo",
                           mission_id="demo", created_at=at(0))
        first = events.claim(conn, at(0))
        assert events.deliver(conn, first, at(0), lambda c, r: {"test": "original"})
        second = events.claim(conn, at(0))
        conn.execute("DELETE FROM schema_migrations WHERE name='2026_12_shadow_observations'")
        before = [tuple(r) for r in conn.execute("SELECT * FROM research_outbox ORDER BY id")]
        assert migrations.apply_pending(conn) == ["2026_12_shadow_observations"]
        assert not migrations.apply_pending(conn)
        assert before == [tuple(r) for r in conn.execute("SELECT * FROM research_outbox ORDER BY id")]
        assert conn.execute("SELECT decision_json FROM research_delivery_receipts").fetchone()[0] == '{"test":"original"}'
        assert events.deliver(conn, second, at(0), lambda c, r: {"test": "second"})
        assert not conn.execute("PRAGMA foreign_key_check(research_delivery_receipts)").fetchall()
        assert events.enqueue(conn, source="signal", sequence=1, version=1, source_id="creation",
                              mission_id=None, created_at=at(0))
        for sql in ("DELETE FROM research_outbox", "UPDATE research_outbox SET source='proposal'",
                    "UPDATE research_delivery_receipts SET created_at='yesterday'"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)


def test_matching_rechecks_span_five_minutes_and_survive_restart(client: TestClient) -> None:
    for minute in (0, 0, 1, 4):
        with db.get_db_immediate() as conn:
            shadow_signals.record_pressure(conn, sample(), at(minute))
    assert scalar("SELECT COUNT(*) FROM research_outbox") == 0
    db.init_db()
    for minute in (5, 5, 10):
        with db.get_db_immediate() as conn:
            shadow_signals.record_pressure(conn, sample(), at(minute))
    assert scalar("SELECT COUNT(*) FROM research_outbox") == 1
    with db.get_db_immediate() as conn:
        shadow_signals.record_pressure(conn, None, at(11))
        shadow_signals.record_pressure(conn, None, at(12))
        assert [row[0] for row in conn.execute("SELECT code FROM research_shadow_signals ORDER BY sequence")] == [
            "queue_replay", "queue_idle"]
        assert not conn.execute("SELECT * FROM research_shadow_pressure").fetchall()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM research_shadow_signals")


def test_revision_outage_and_long_gap_reset_persistence(client: TestClient) -> None:
    with db.get_db_immediate() as conn:
        for minute, item in (
            (0, sample()), (5, sample(fingerprint="b")), (10, sample("queue_unavailable")),
            (15, sample()), (30, sample()), (29, sample("queue_busy")), (34, sample()),
        ):
            shadow_signals.record_pressure(conn, item, at(minute))
        assert not conn.execute("SELECT * FROM research_outbox").fetchall()
        shadow_signals.record_pressure(conn, sample(), at(35))
        assert conn.execute("SELECT code FROM research_shadow_signals").fetchone()[0] == "queue_replay"


def test_scheduled_and_manual_checks_coalesce_and_cannot_start_work(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.research_missions import shadow_backlog

    minute = [0]
    monkeypatch.setenv("FORVEN_RESEARCH_SHADOW_CLOCK", "1")
    monkeypatch.setattr(policy, "now", lambda: at(minute[0]))
    monkeypatch.setattr(shadow_backlog, "sample", lambda *args: sample())
    assert shadow_clock.tick() == "checked"
    assert coordination.status()["queue_check"]["state"] == "waiting"
    assert coordination.replay()["delivered"] == 0
    assert shadow_clock.tick() == "waiting"
    minute[0] = 5
    assert shadow_clock.tick() == "checked"
    page = coordination.status()
    assert page["clock"]["last_result"] == "checked" and page["queue_check"]["state"] == "confirmed"
    item, = page["items"]
    assert item["source"] == "signal" and item["event"] == "Creation queue check"
    assert item["decision"]["action"] == "hold"
    assert "two-versus-four" in item["decision"]["reason"]
    assert coordination.replay() == page
    minute[0] = 18
    assert coordination.status()["queue_check"]["state"] == "stale"
    assert coordination.replay()["queue_check"]["state"] == "waiting"
    for table in ("research_missions", "agent_tasks", "research_proposals", "agent_model_calls", "research_reservations"):
        assert scalar("SELECT COUNT(*) FROM " + table) == 0


def test_expired_scheduled_owner_cannot_commit_a_sample(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.research_missions import shadow_backlog

    minute = [0]
    monkeypatch.setattr(policy, "now", lambda: at(minute[0]))
    monkeypatch.setenv("FORVEN_RESEARCH_SHADOW_CLOCK", "1")
    create()

    def expire(*args: object) -> dict:
        minute[0] = 1
        return sample()

    monkeypatch.setattr(shadow_backlog, "sample", expire)
    assert shadow_clock.tick() == "failed"
    assert coordination.status()["queue_check"] is None
    assert scalar("SELECT SUM(attempts) FROM research_outbox") == 0
    with pytest.raises(MissionError):
        coordination.scheduled_replay("obsolete")
    assert coordination.replay()["delivered"] == 1


def test_competing_writer_discards_snapshot_but_does_not_starve_delivery(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.research_missions import shadow_backlog, shadow_readiness

    create()
    monkeypatch.setattr(shadow_backlog, "sample", lambda *args: sample())

    def changed(conn: sqlite3.Connection, now: str, **kwargs: int) -> tuple[list, int]:
        assert not conn.in_transaction
        create()
        return [], 0

    monkeypatch.setattr(shadow_readiness, "sample", changed)
    with pytest.raises(MissionError, match="changed"):
        coordination.replay()
    assert scalar("SELECT COUNT(*) FROM research_shadow_pressure") == 0
    assert coordination.status()["delivered"] == 2


def test_delayed_idle_is_superseded_when_waiting_work_returns(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(policy, "now", lambda: at(7))
    with db.get_db_immediate() as conn:
        for minute, item in ((0, sample()), (5, sample()), (6, None), (7, sample())):
            shadow_signals.record_pressure(conn, item, at(minute))
    coordination._drain(None)
    page = coordination.status()
    assert page["queue_check"]["state"] == "waiting"
    assert len(page["items"]) == 2
    assert all(item["decision"]["action"] == "superseded" for item in page["items"])


def test_three_older_batches_do_not_hide_a_continuously_observed_hold(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.research_missions import shadow_backlog

    monkeypatch.setattr(shadow_backlog, "sample", lambda *args: sample())
    with db.get_db_immediate() as conn:
        shadow_signals.record_pressure(conn, sample(), at(0))
        for seq in range(1, 49):
            events.enqueue(conn, source="mission", sequence=seq, version=1, source_id="prior",
                           mission_id="prior", created_at=at(1))
    for minute in (5, 10, 15, 20, 25):
        monkeypatch.setattr(policy, "now", lambda: at(minute))
        page = coordination.replay()
    item, = [i for i in page["items"] if i["source"] == "signal"]
    assert item["created_at"] == datetime.fromisoformat(at(5)).isoformat()
    assert item["decision"]["reason"] == page["queue_check"]["reason"] == shadow_signals.DECISIONS["queue_replay"][1]
    assert page["delivered"] == 49
