"""A release boundary needs a usable copy of the old schema before any DDL or DML."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from forven import backups, db, migrations


@pytest.fixture(autouse=True)
def isolated_backups(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backups, "FORVEN_HOME", db.FORVEN_HOME)
    monkeypatch.setattr(backups, "FORVEN_DB", db.FORVEN_DB)


def _snapshots() -> list[Path]:
    return list((db.FORVEN_HOME / "backups" / "database").glob("forven-pre-migration-*.db"))


def _version_28() -> None:
    # Both shipped v0.6.0 and v0.7.0 are version 28. v0.6.0 predates the result-type index.
    with db.get_db() as conn:
        conn.execute("DELETE FROM schema_version WHERE version>28")
        conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (28)")
        conn.execute("DELETE FROM schema_migrations WHERE name='legacy_bulk_v29'")
        conn.execute("INSERT OR IGNORE INTO schema_migrations(name) VALUES ('legacy_bulk_v28')")
        conn.execute("DROP INDEX IF EXISTS idx_backtest_results_result_type")
        conn.execute("INSERT INTO kv(key,value) VALUES ('operator_state','42')")


def _retired_tables() -> None:
    # Retired application tables and the external-content index from before 97ac259.
    with db.get_db() as conn:
        conn.executescript("""
            CREATE TABLE memory_annotations (
                source TEXT NOT NULL, source_id TEXT NOT NULL, note TEXT,
                PRIMARY KEY(source,source_id));
            CREATE TABLE memory_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL,
                source_id TEXT NOT NULL, action TEXT NOT NULL, payload_json TEXT);
            CREATE TABLE brain_lessons (
                id INTEGER PRIMARY KEY AUTOINCREMENT, situation_pattern TEXT NOT NULL,
                lesson_text TEXT NOT NULL);
            CREATE VIRTUAL TABLE brain_lessons_fts USING fts5(
                situation_pattern, lesson_text, content='brain_lessons', content_rowid='id');
            CREATE TRIGGER brain_lessons_ai AFTER INSERT ON brain_lessons BEGIN
                INSERT INTO brain_lessons_fts(rowid,situation_pattern,lesson_text)
                VALUES (new.id,new.situation_pattern,new.lesson_text);
            END;
            INSERT INTO brain_lessons(situation_pattern,lesson_text) VALUES ('gap','preserve liquidity');
            INSERT INTO memory_annotations VALUES ('news','event','reviewed by operator');
            INSERT INTO memory_events(source,source_id,action) VALUES ('news','event','review');
        """)


def _unchanged_legacy_data(conn: sqlite3.Connection) -> None:
    assert conn.execute("SELECT note FROM memory_annotations").fetchone()[0] == "reviewed by operator"
    assert conn.execute("SELECT action FROM memory_events").fetchone()[0] == "review"
    rows = conn.execute("SELECT lesson_text FROM brain_lessons_fts WHERE brain_lessons_fts MATCH 'liquidity'")
    assert [row[0] for row in rows] == ["preserve liquidity"]
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def _version(path: Path) -> int:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute("SELECT max(version) FROM schema_version").fetchone()[0]


def test_first_install_and_ordinary_restarts_do_not_copy_empty_or_current_databases(forven_db: Path) -> None:
    db.init_db()
    db.init_db()
    assert not _snapshots()


def test_release_snapshot_precedes_schema_changes_even_without_new_named_migrations(forven_db: Path) -> None:
    _version_28()
    previous = set(_snapshots())
    metadata = "SELECT value, typeof(value) FROM kv WHERE key='operator_state'"
    with db.get_db() as conn:
        assert not migrations.pending_migrations(conn)
        expected = tuple(conn.execute(metadata).fetchone())
    db.init_db()
    [saved] = set(_snapshots()) - previous
    assert _version(saved) == 28
    assert _version(forven_db) == db.SCHEMA_VERSION > 28
    with closing(sqlite3.connect(saved.as_uri() + "?mode=ro", uri=True)) as old:
        assert old.execute(metadata).fetchone() == expected
        assert not old.execute("SELECT 1 FROM sqlite_master WHERE name='idx_backtest_results_result_type'").fetchone()
    with db.get_db() as new:
        assert new.execute("SELECT 1 FROM sqlite_master WHERE name='idx_backtest_results_result_type'").fetchone()
        assert migrations.is_applied(new, "legacy_bulk_v28")
    db.init_db()
    assert set(_snapshots()) == previous | {saved}


def test_populated_retired_tables_and_fts_survive_both_copies(forven_db: Path) -> None:
    _retired_tables()
    with db.get_db() as conn:
        conn.execute("DELETE FROM schema_migrations WHERE name=?", (migrations.MIGRATIONS[-1].name,))
    before = set(_snapshots())
    db.init_db()
    [saved] = set(_snapshots()) - before
    with closing(sqlite3.connect(saved.as_uri() + "?mode=ro", uri=True)) as old:
        _unchanged_legacy_data(old)
        assert not migrations.is_applied(old, migrations.MIGRATIONS[-1].name)
    db.init_db()
    with db.get_db() as new:
        _unchanged_legacy_data(new)
        assert migrations.is_applied(new, migrations.MIGRATIONS[-1].name)


def test_missing_tracking_table_is_not_created_in_the_old_snapshot(forven_db: Path) -> None:
    with db.get_db() as conn:
        conn.execute("DROP TABLE schema_migrations")
    before = set(_snapshots())
    db.init_db()
    [saved] = set(_snapshots()) - before
    with closing(sqlite3.connect(saved.as_uri() + "?mode=ro", uri=True)) as old:
        assert not old.execute("SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone()


def test_future_schema_rejected_without_even_changing_journal_mode(forven_db: Path) -> None:
    with db.get_db() as conn:
        conn.execute("INSERT INTO schema_version(version) VALUES (?)", (db.SCHEMA_VERSION + 1,))
    with closing(sqlite3.connect(forven_db)) as conn:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    before = forven_db.read_bytes()
    with pytest.raises(RuntimeError, match="newer"):
        db.init_db()
    assert forven_db.read_bytes() == before
    assert db._database_identity() not in db._INITIALIZED_DATABASES


@pytest.mark.parametrize("failure", ["insufficient_space", "interrupted"])
def test_unsafe_upgrade_requires_a_snapshot_then_recovers_on_retry(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    _version_28()
    before = set(_snapshots())
    with monkeypatch.context() as broken:
        if failure == "insufficient_space":
            broken.setattr(backups, "_live_db_bytes", lambda: 512 * 1024**2)
            broken.setattr(backups.shutil, "disk_usage", lambda path: SimpleNamespace(free=1))
        else:
            broken.setattr(backups, "backup_db", Mock(side_effect=OSError("media failure")))
        with pytest.raises(RuntimeError, match="backup"):
            db.init_db()
    assert set(_snapshots()) == before
    assert _version(forven_db) == 28
    assert db._database_identity() not in db._INITIALIZED_DATABASES
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='idx_backtest_results_result_type'").fetchone()
    db.ensure_db_initialized()
    assert _version(forven_db) == db.SCHEMA_VERSION
    assert db.kv_get("operator_state") == 42
    assert len(set(_snapshots()) - before) == 1


def test_competing_initializers_capture_one_original_snapshot(forven_db: Path) -> None:
    _version_28()
    previous = set(_snapshots())
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: db.init_db(), range(4)))
    [snapshot] = set(_snapshots()) - previous
    assert _version(snapshot) == 28
    assert _version(forven_db) == db.SCHEMA_VERSION > 28
