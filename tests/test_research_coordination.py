"""Phase 4 shadow rehearsal through the existing command, ledger and HTTP paths."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
import sqlite3
from threading import Event

from fastapi.testclient import TestClient
import pytest

from forven import db, migrations
from forven.research_missions import coordination, events, policy, queries, repository, shadow_decisions, worker
from forven.research_missions.models import MissionError
from tests.mission_helpers import create, scalar, start
from tests.test_research_mission_api import client as client

ROOT = "/api/research/coordination"
REPLAY = ROOT + "/replay"
FLAG = "FORVEN_RESEARCH_PHASE4_SHADOW"


@pytest.fixture(autouse=True)
def paper(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("FORVEN_RESEARCH_PHASE2", "FORVEN_RESEARCH_PHASE3", "FORVEN_API_CONTROL_PLANE_ONLY",
                "FORVEN_RESEARCH_PORTFOLIO", "FORVEN_RESEARCH_PROPOSALS", FLAG):
        monkeypatch.setenv(key, "1")
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
    monkeypatch.setattr("socket.socket.connect", lambda *args: pytest.fail("Unexpected network access"))


def _snapshot() -> dict:
    """All other profile tables, including private records and execution ledgers."""
    with db.get_db() as conn:
        return {
            name: [tuple(row) for row in conn.execute(f'SELECT * FROM "{name}"')]
            for name, in conn.execute("""SELECT name FROM sqlite_master WHERE type='table'
                AND name NOT LIKE 'sqlite_%' AND name NOT IN
                ('research_outbox','research_shadow_cursors','research_delivery_receipts')""")
        }


def test_shadow_requires_operator_and_no_caller_control(client: TestClient) -> None:
    assert queries.capability()["coordination_shadow"]
    create()
    for url in (ROOT, REPLAY):
        request = client.get if url == ROOT else client.post
        assert request(url + "?force=true").status_code == 422
    assert client.post(REPLAY, json={"mode": "autonomous"}).status_code == 422
    client.headers.pop("x-operator-key")
    assert client.get(ROOT).status_code == client.post(REPLAY).status_code == 401
    assert scalar("SELECT SUM(attempts) FROM research_outbox") == 0


def test_default_off_and_switch_rollback(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as off:
        off.delenv(FLAG)
        create()
        assert "coordination_shadow" not in queries.capability()
        assert scalar("SELECT COUNT(*) FROM research_outbox") == 0
    create()
    for setting, value in ((FLAG, "0"), ("FORVEN_API_CONTROL_PLANE_ONLY", "0"), ("FORVEN_RESEARCH_PHASE2", "0"),
                           ("FORVEN_RESEARCH_PROPOSALS", "0"), ("FORVEN_RESEARCH_PORTFOLIO", "0"),
                           ("FORVEN_RESEARCH_PHASE3", "0"), ("FORVEN_RESEARCH_MISSIONS", "0"),
                           ("FORVEN_ALLOW_MAINNET", "1"), ("FORVEN_ALLOW_PROPR_LIVE", "1")):
        with monkeypatch.context() as off:
            off.setenv(setting, value)
            assert client.post(REPLAY).status_code == client.get(ROOT).status_code == 503
    assert scalar("SELECT COUNT(*) FROM research_outbox") == 1
    assert scalar("SELECT SUM(attempts) FROM research_outbox") == 0
    status = client.get(ROOT)
    assert status.headers["cache-control"] == "no-store, private"
    assert status.json()["has_more"] and status.json()["pending"] == 1
    assert client.post(REPLAY).json()["delivered"] == 2


def test_worker_completion_replay_and_restart_have_one_stop_and_no_other_writes(client: TestClient) -> None:
    mission = start(objective="Do not copy this private objective")
    assert worker.process_one()
    assert queries.detail(mission["id"])["state"] == "completed"
    db.init_db()
    before = _snapshot()
    queued = client.get(ROOT).json()
    assert queued["pending"] == scalar("SELECT COUNT(*) FROM research_events")
    assert queued["delivered"] == 0 and not queued["has_more"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: coordination.replay(), range(2)))
    page = client.post(REPLAY)
    assert page.headers["cache-control"] == "no-store, private"
    assert mission["objective"] not in page.text
    result = page.json()
    assert result["pending"] == result["leased"] == result["failed"] == 0
    assert result["delivered"] == queued["pending"]
    stopped, = [item for item in result["items"] if item["decision"]["action"] == "stop"]
    assert stopped["event"] == "Comparison complete"
    assert stopped["mission_id"] == mission["id"]
    record = stopped["decision"]
    assert record["evidence_count"] == 4
    assert record["spent_microusd"] == record["reserved_microusd"] == record["unresolved_count"] == 0
    assert client.post(REPLAY).json() == client.get(ROOT).json() == result
    assert _snapshot() == before


def test_transient_writer_after_claim_does_not_strand_or_repeat_delivery(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    create()
    claimed, writer_ready = Event(), Event()

    @contextmanager
    def contend_after_claim(*, timeout_seconds: float) -> Iterator[sqlite3.Connection]:
        if scalar("SELECT state FROM research_outbox") == "leased":
            claimed.set()
            assert writer_ready.wait(3)
        with db.get_db_immediate(timeout_seconds=timeout_seconds) as conn:
            yield conn

    monkeypatch.setattr(coordination, "get_db_immediate", contend_after_claim)
    with ThreadPoolExecutor(max_workers=1) as pool:
        replay = pool.submit(coordination.replay)
        try:
            assert claimed.wait(3)
            with db.get_db_immediate() as writer:
                assert writer.execute("SELECT attempts FROM research_outbox").fetchone()[0] == 1
                writer_ready.set()
                # Hold a real SQLite writer past the old half-second wait.
                with pytest.raises(TimeoutError):
                    replay.result(timeout=0.7)
        finally:
            writer_ready.set()
        page = replay.result(timeout=4)
    assert page["delivered"] == 1 and page["leased"] == page["pending"] == 0
    assert coordination.replay() == page
    assert scalar("SELECT attempts FROM research_outbox") == 1
    assert scalar("SELECT COUNT(*) FROM research_delivery_receipts") == 1


def test_writer_outlasting_replay_budget_still_reports_busy_without_claiming(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    create()
    with monkeypatch.context() as brief, db.get_db_immediate(), pytest.raises(MissionError, match="Profile busy") as busy:
        brief.setattr(coordination, "_DRAIN_SECONDS", 0.15)
        coordination.replay()
    assert busy.value.status == 423
    assert scalar("SELECT attempts FROM research_outbox") == 0
    assert scalar("SELECT COUNT(*) FROM research_delivery_receipts") == 0
    assert coordination.replay()["delivered"] == 1


def test_producer_rollback_loses_neither_half(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("Interrupted")

    monkeypatch.setattr(events, "enqueue", fail)
    with pytest.raises(RuntimeError, match="Interrupted"):
        create()
    for table in ("research_events", "research_outbox", "research_missions", "research_commands"):
        assert scalar(f"SELECT COUNT(*) FROM {table}") == 0


def test_upgrade_and_bounded_backfill_preserve_history(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as off:
        off.delenv(FLAG)
        mission = create()
        with db.get_db_immediate() as conn:
            for _ in range(coordination.BATCH):
                repository.event(conn, mission["id"], "claimed", policy.now())
            for table in ("research_delivery_receipts", "research_outbox", "research_shadow_cursors"):
                conn.execute(f"DROP TABLE {table}")
            conn.execute("DELETE FROM schema_migrations WHERE name='2026_12_research_shadow'")
            assert migrations.apply_pending(conn) == ["2026_12_research_shadow"]
            assert not migrations.apply_pending(conn)
    assert coordination.status()["has_more"]
    first = coordination.replay()
    assert first["has_more"] and first["delivered"] == coordination.BATCH
    latest = coordination.replay()
    assert not latest["has_more"] and latest["delivered"] == coordination.BATCH + 1
    assert scalar("SELECT COUNT(*) FROM research_events") == latest["delivered"]


def test_withdrawal_during_delivery_rolls_back_before_acknowledgment(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    create()
    decide = shadow_decisions.decide

    def withdraw(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
        monkeypatch.setenv(FLAG, "0")
        return decide(conn, row)

    monkeypatch.setattr(shadow_decisions, "decide", withdraw)
    with pytest.raises(MissionError, match="opt-in"):
        coordination.replay()
    assert scalar("SELECT COUNT(*) FROM research_delivery_receipts") == 0
    assert scalar("SELECT state FROM research_outbox") == "leased"


def test_retry_of_older_event_stays_visible(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    mission = create()
    with db.get_db_immediate() as conn:
        for _ in range(coordination.BATCH):
            repository.event(conn, mission["id"], "claimed", policy.now())
    decide = shadow_decisions.decide
    with monkeypatch.context() as first:
        def interrupt(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
            if row["id"] == 1:
                raise RuntimeError("Private details")
            return decide(conn, row)

        first.setattr(shadow_decisions, "decide", interrupt)
        coordination.replay()
        page = coordination.replay()
        assert page["pending"] == 1 and "Private details" not in str(page)
    later = (datetime.fromisoformat(policy.now()) + timedelta(minutes=1)).isoformat()
    monkeypatch.setattr(policy, "now", lambda: later)
    page = coordination.replay()
    assert page["delivered"] == coordination.BATCH + 1
    assert page["items"][0]["id"] == 1 and page["items"][0]["attempts"] == 2


def test_damaged_legacy_event_cannot_block_other_decisions(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as off:
        off.delenv(FLAG)
        mission = create()
        with db.get_db_immediate() as conn:
            repository.event(conn, mission["id"], "claimed", "PRIVATE malformed date")
    create()
    page = client.post(REPLAY)
    assert "PRIVATE" not in page.text
    assert page.json()["failed"] == 1 and page.json()["delivered"] == 2
    assert page.json()["items"][0]["created_at"] is None
    assert page.json() == coordination.replay()


def test_delivery_cannot_change_its_source_or_disappear_after_cursor_advances(client: TestClient) -> None:
    create()
    for sql in ("UPDATE research_outbox SET sequence=999", "DELETE FROM research_outbox"):
        with pytest.raises(sqlite3.IntegrityError), db.get_db_immediate() as conn:
            conn.execute(sql)
    assert coordination.replay()["delivered"] == 1


def test_incomplete_restored_receipts_do_not_look_successful(client: TestClient) -> None:
    create()
    assert coordination.replay()["delivered"] == 1
    with db.get_db_immediate() as conn:
        # Simulate a damaged restore in this disposable database.
        conn.execute("DROP TRIGGER research_delivery_receipts_deny_DELETE")
        conn.execute("DELETE FROM research_delivery_receipts")
    assert client.get(ROOT).status_code == 503
    assert client.post(REPLAY).status_code == 503
    assert scalar("SELECT attempts FROM research_outbox") == 1
