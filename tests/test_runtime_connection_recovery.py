"""SQLite connection and restore safety for both application databases."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

from forven import config, db, lab_db


@pytest.mark.parametrize("factory", ["get_db", "get_db_best_effort", "get_db_immediate"])
def test_replacing_the_database_at_the_same_path_reenables_wal(forven_db: Path, factory: str) -> None:
    restored = forven_db.with_name("restored.db")
    with closing(sqlite3.connect(restored)) as conn:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        conn.execute("CREATE TABLE restored (id INTEGER PRIMARY KEY)")
    restored.replace(forven_db)
    with getattr(db, factory)() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM restored").fetchone()[0] == 0


@pytest.mark.parametrize("factory", ["get_db", "get_db_best_effort", "get_db_immediate"])
def test_main_database_releases_connections_when_setup_or_lock_fails(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, factory: str
) -> None:
    fail_at = "BEGIN IMMEDIATE" if factory == "get_db_immediate" else "PRAGMA foreign_keys=ON"

    class FailedConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters: tuple = ()) -> sqlite3.Cursor:
            if sql == fail_at:
                raise sqlite3.OperationalError("forced setup failure")
            return super().execute(sql, parameters)

    handle = sqlite3.connect(forven_db, factory=FailedConnection)
    monkeypatch.setattr(db, "_connect_db", lambda *args, **kwargs: handle)
    with pytest.raises(sqlite3.OperationalError, match="forced setup failure"), getattr(db, factory)():
        pytest.fail("broken setup must never yield a connection")
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        handle.execute("SELECT 1")


def test_lab_guard_failure_releases_the_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[sqlite3.Connection] = []

    def refuse(conn: sqlite3.Connection) -> None:
        opened.append(conn)
        raise RuntimeError("wrong database")

    monkeypatch.setattr(lab_db, "assert_lab_write_connection", refuse)
    with pytest.raises(RuntimeError, match="wrong database"), lab_db.get_lab_db():
        pytest.fail("a rejected connection cannot be used")
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("SELECT 1")


def test_lab_connections_respect_the_strategy_worker_jail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_IN_STRATEGY_WORKER", "1")
    with pytest.raises(RuntimeError, match="strategy sandbox"), lab_db.get_lab_db():
        pytest.fail("worker reached the lab database")
    assert not config.FORVEN_LAB_DB.exists()


def test_lab_readers_never_need_the_writer_lock_after_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    lab_db.set_lab_meta("last", 5)
    real_get_lab_db = lab_db.get_lab_db

    @contextmanager
    def short_wait() -> Iterator[sqlite3.Connection]:
        with real_get_lab_db() as conn:
            conn.execute("PRAGMA busy_timeout=10")
            yield conn

    monkeypatch.setattr(lab_db, "get_lab_db", short_wait)
    with real_get_lab_db() as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE lab_meta SET value='6' WHERE key='last'")
        assert lab_db.get_lab_meta("last") == 5
        assert lab_db.list_lab_jobs() == []
    assert lab_db.get_lab_meta("last") == 6


def test_lab_first_read_initializes_once_and_replacement_initializes_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    migrate = Mock(wraps=lab_db._apply_lab_migrations)
    monkeypatch.setattr(lab_db, "_apply_lab_migrations", migrate)
    with ThreadPoolExecutor(max_workers=4) as pool:
        versions = list(pool.map(lambda _: lab_db.get_lab_meta("schema_version"), range(8)))
    assert versions == [lab_db.LAB_SCHEMA_VERSION] * 8
    assert migrate.call_count == 1
    restored = tmp_path / "restored.db"
    with closing(sqlite3.connect(restored)) as conn:
        conn.execute("CREATE TABLE owner_data (id INTEGER PRIMARY KEY)")
    restored.replace(config.FORVEN_LAB_DB)
    assert lab_db.get_lab_meta("schema_version") == lab_db.LAB_SCHEMA_VERSION
    assert migrate.call_count == 2
    with lab_db.get_lab_db() as conn:
        conn.execute("INSERT INTO owner_data VALUES(1)")
    lab_db.init_lab_db()
    assert migrate.call_count == 3


def test_lab_migration_failure_never_marks_the_file_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    lab_db.init_lab_db()
    with monkeypatch.context() as broken:
        broken.setattr(lab_db, "_apply_lab_migrations", Mock(side_effect=RuntimeError("migration failure")))
        with pytest.raises(RuntimeError, match="migration failure"):
            lab_db.init_lab_db()
    migrate = Mock(wraps=lab_db._apply_lab_migrations)
    monkeypatch.setattr(lab_db, "_apply_lab_migrations", migrate)
    assert lab_db.get_lab_meta("schema_version") == lab_db.LAB_SCHEMA_VERSION
    assert migrate.call_count == 1


def test_lab_setup_refuses_a_configuration_pointing_at_the_trading_database(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "FORVEN_LAB_DB", forven_db)
    with pytest.raises(RuntimeError, match="Lab write guard"):
        lab_db.init_lab_db()
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='lab_meta'").fetchone()


def test_lab_guard_blocks_hard_link_to_the_trading_database(forven_db: Path) -> None:
    config.FORVEN_LAB_DB.hardlink_to(forven_db)
    with pytest.raises(RuntimeError, match="Lab write guard"):
        lab_db.init_lab_db()
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='lab_meta'").fetchone()


def test_lab_index_failure_rolls_back_migrations_and_preserves_owner_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with lab_db.get_lab_db() as conn:
        conn.execute("CREATE TABLE lab_job_queue(id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO lab_job_queue(id) VALUES('owner-job')")
    with monkeypatch.context() as broken:
        broken.setattr(lab_db, "LAB_INDEXES_SQL", "CREATE INDEX bad ON missing(id);")
        with pytest.raises(sqlite3.OperationalError, match="missing"):
            lab_db.init_lab_db()
    with lab_db.get_lab_db() as conn:
        assert [row[1] for row in conn.execute("PRAGMA table_info(lab_job_queue)")] == ["id"]
        assert conn.execute("SELECT id FROM lab_job_queue").fetchone()[0] == "owner-job"
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='lab_meta'").fetchone()


def test_lab_does_not_downgrade_newer_schema_metadata() -> None:
    with lab_db.get_lab_db() as conn:
        conn.execute("CREATE TABLE lab_meta(key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
        conn.execute("INSERT INTO lab_meta VALUES('schema_version', '999', 'owner-time')")
    with pytest.raises(RuntimeError, match="newer"):
        lab_db.init_lab_db()
    with lab_db.get_lab_db() as conn:
        assert tuple(conn.execute("SELECT * FROM lab_meta").fetchone()) == (
            "schema_version", "999", "owner-time"
        )
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='lab_job_queue'").fetchone()


def test_wal_recovers_after_in_place_restore(forven_db: Path) -> None:
    with closing(sqlite3.connect(forven_db)) as restore:
        assert restore.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    with db.get_db() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_immediate_transactions_commit_and_rollback(forven_db: Path) -> None:
    with db.get_db_immediate() as writer:
        assert writer.in_transaction
        writer.execute("CREATE TABLE recovery (id INTEGER PRIMARY KEY)")
        writer.execute("INSERT INTO recovery VALUES(1)")
    with pytest.raises(ValueError, match="transaction failure"), db.get_db_immediate() as writer:
        writer.execute("INSERT INTO recovery VALUES(2)")
        raise ValueError("transaction failure")
    with db.get_db() as reader:
        assert [row[0] for row in reader.execute("SELECT id FROM recovery")] == [1]


def test_lab_guard_never_creates_a_missing_trading_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "FORVEN_LAB_DB", config.FORVEN_DB)
    assert not config.FORVEN_DB.exists()
    with pytest.raises(RuntimeError, match="Lab write guard"):
        lab_db.init_lab_db()
    assert not config.FORVEN_DB.exists()
