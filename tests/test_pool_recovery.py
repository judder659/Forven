"""Interrupted migration, archive restore and independent heartbeat/stop outages."""

import asyncio
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from forven import migrations, scheduler
from forven.portfolio import pool_restore as restore
from forven.portfolio import pool_watch as watch
from forven.portfolio.examples import T
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import identity
from forven.portfolio.ownership import authorize
from forven.storage_archive import codec, jobs
from tests.pool_order_fixtures import session
from tests.test_direct_backups import JOB, PHRASE, _no_local
from tests.test_direct_backups import drive as drive
from tests.test_pool_exits import opened


def test_interrupt_then_retry_immutable_migration(forven_db: Path) -> None:
    name = "2026_12_execution_pool_r8"
    with closing(sqlite3.connect(forven_db)) as c:
        # Reconstruct a pre-pool layout with existing evidence and no authority.
        c.execute("CREATE TABLE legacy_paper (id TEXT PRIMARY KEY, result TEXT)")
        c.execute("INSERT INTO legacy_paper VALUES('S1','open')")
        c.execute("DELETE FROM schema_migrations WHERE name=?", (name,))
        for (table,) in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'pool_%'"
        ).fetchall():
            c.execute(f"DROP TABLE {table}")
        c.commit()
        baseline = restore.journal(c)

        def deny(
            action: int,
            table: str | None,
            _other: str | None,
            _db: str | None,
            _trigger: str | None,
        ) -> int:
            return (
                sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_CREATE_TABLE and table == "pool_legs"
                else sqlite3.SQLITE_OK
            )

        c.execute("SAVEPOINT named_migrations")
        c.set_authorizer(deny)
        with pytest.raises(sqlite3.DatabaseError):
            migrations.apply_pending(c)
        c.set_authorizer(None)
        c.execute("ROLLBACK TO named_migrations")
        assert not migrations.is_applied(c, name) and restore.journal(c) == baseline
        assert migrations.apply_pending(c) == [name]
        assert migrations.apply_pending(c) == []
        c.execute("RELEASE named_migrations")
        assert c.execute("SELECT * FROM legacy_paper").fetchall() == [("S1", "open")]
        assert not c.execute("SELECT * FROM pool_owners").fetchone()
        assert not c.execute("PRAGMA foreign_key_check").fetchone()


def test_direct_archive_roundtrip_with_unresolved_order_and_paper_history(
    drive: Path, forven_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scheduler, "_after_backup", jobs.after_backup)
    x = session(path=forven_db)
    x.send(outcomes=("lost",))
    x.c.commit()
    expected = restore.journal(x.c)
    assert asyncio.run(scheduler.run_job(JOB)) == ("ok", None)
    _no_local()
    (archive,) = drive.glob("forven-scheduled-*.fva")
    dest = tmp_path / "offline-restore"
    receipt = codec.restore(archive, dest, PHRASE)
    database = dest / receipt.name
    files = {
        "strategy": identity("frozen-fixture"),
        "settings": identity("offline-fixture"),
    }
    proof = restore.Manifest(
        remote_copy=archive.name,
        database_sha256=receipt.sha256,
        journal=expected,
        profile_files=files,
        required_files=tuple(files),
        recovery_key_id="fake-key",
        source_identity="fixture",
        signing_disabled=True,
        network_disabled=True,
    )
    opts = {"profile_files": files, "key_id": "fake-key", "source": "fixture"}
    report = restore.verify(database, proof, **opts)
    assert (
        report["pending_orders"] == 1
        and report["authority"] == "disabled"
        and not report["activation_allowed"]
    )
    assert restore.verify(database, proof, **opts) == report
    with closing(sqlite3.connect(database.as_uri() + "?immutable=1", uri=True)) as c:
        assert (
            restore.journal(c) == expected
            and c.execute("SELECT COUNT(*) FROM pool_reviews").fetchone()[0] == 1
        )
    for bad in (
        {"database_sha256": "bad"},
        {"journal": "wrong"},
        {"signing_disabled": False},
        {"recovery_key_id": "other"},
    ):
        with pytest.raises(Conflict):
            restore.verify(database, proof.model_copy(update=bad), **opts)
    Path(str(database) + "-wal").touch()
    with pytest.raises(Conflict, match="isolated"):
        restore.verify(database, proof, **opts)


def test_watchdog_out_of_process_without_profile_or_database(tmp_path: Path) -> None:
    path = tmp_path / "absent.db"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "forven.portfolio.pool_watch",
            "--database",
            str(path),
            "--scope",
            "missing",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert (
        result.returncode == 2
        and "database_unavailable" in result.stdout
        and not path.exists()
    )
    x = session(path=path)
    watch.publish(x.c, x.w, watch.Pulse(at_ms=T, as_of_ms=T, prices={}, feed_ok=True))
    x.c.commit()
    assert watch.read(path, x.w.account, T)["status"] == "ok"
    assert "heartbeat_lost" in watch.read(path, x.w.account, T + 60_000)["issues"]
    assert "feed_unavailable" in watch.read(path, x.w.account, T + 1001)["issues"]


@pytest.mark.parametrize("second", ["long", "short"])
def test_stop_gap_or_unwatched_net_zero_suspends_without_reopening(second: str) -> None:
    x = opened(second)
    before = list(x.venue.sent)
    watch.publish(
        x.c,
        x.w,
        watch.Pulse(at_ms=T + 7, as_of_ms=T + 7, prices={"BTC": "94000"}, feed_ok=True),
    )
    issues = watch.latch(x.c, x.w, T + 7)
    assert any(s.startswith("virtual_exit_due") for s in issues)
    assert ("stop_crossed_without_flat:BTC" in issues) == (second == "long")
    assert authorize(x.c, x.w, T + 7)["state"] == "reduce_only"
    assert x.venue.sent == before
    with pytest.raises(Conflict, match="heartbeat_regression"):
        watch.publish(
            x.c, x.w, watch.Pulse(at_ms=T + 7, as_of_ms=T + 7, prices={}, feed_ok=True)
        )
