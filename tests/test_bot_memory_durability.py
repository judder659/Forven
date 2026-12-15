"""Bot notes never share a main database, leak to workers or half-migrate."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from forven import config
from forven.bot_factory.legacy_memory import documents
from forven.bot_factory.memory import BotMemory


@pytest.fixture()
def memory_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "notes home"
    home.mkdir()
    monkeypatch.setattr(config, "FORVEN_HOME", home)
    monkeypatch.setattr(config, "FORVEN_DB", home / "forven.db")
    monkeypatch.setattr(config, "FORVEN_LAB_DB", home / "forven_lab.db")
    for key in ("FORVEN_DISABLE_CHROMA", "FORVEN_DISABLE_CHROMA_IN_PROCESS"):
        monkeypatch.delenv(key, raising=False)
    return home / "bot-memory.sqlite3"


def test_strategy_worker_cannot_create_read_delete_or_import_bot_notes(
    memory_file: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory = BotMemory("owner")
    monkeypatch.setenv("FORVEN_IN_STRATEGY_WORKER", "1")
    for operation in (
        lambda: memory.store("unauthorized"), memory.list_recent,
        lambda: memory.recall("BTC"), memory.delete_collection,
        lambda: list(documents(memory_file, "owner")),
    ):
        with pytest.raises(RuntimeError, match="sandbox"):
            operation()
        assert not memory_file.exists()


@pytest.mark.parametrize("target", ["FORVEN_DB", "FORVEN_LAB_DB"])
def test_hardlinks_to_trading_and_lab_never_receive_memory_schema(memory_file: Path, target: str) -> None:
    protected = getattr(config, target)
    with closing(sqlite3.connect(protected)) as db:
        db.execute("CREATE TABLE operator_data (n)")
    memory_file.hardlink_to(protected)
    before = protected.read_bytes()
    with pytest.raises(RuntimeError, match="memory"):
        BotMemory("owner").list_recent()
    assert protected.read_bytes() == before


def test_unknown_or_newer_store_is_never_claimed(memory_file: Path) -> None:
    with closing(sqlite3.connect(memory_file)) as db:
        db.execute("CREATE TABLE elsewhere(n)")
        db.execute("PRAGMA user_version=725")
    before = memory_file.read_bytes()
    with pytest.raises(RuntimeError, match="memory"):
        BotMemory("owner").list_recent()
    assert memory_file.read_bytes() == before


def test_previous_unversioned_memory_survives_upgrade_and_readers_do_not_block_writers(memory_file: Path) -> None:
    with closing(sqlite3.connect(memory_file)) as db, db:
        db.execute("""CREATE TABLE notes (
            id INTEGER PRIMARY KEY, bot TEXT NOT NULL, doc TEXT NOT NULL, stamp TEXT NOT NULL,
            metadata TEXT NOT NULL, UNIQUE(bot,doc))""")
        db.execute("CREATE VIRTUAL TABLE contents USING fts5(body)")
        db.execute("CREATE TABLE imported(bot TEXT PRIMARY KEY)")
        db.execute("""INSERT INTO notes VALUES (51, 'A', 'old', '2026-01-01', '{"bot_id":"A"}')""")
        db.execute("INSERT INTO contents(rowid,body) VALUES (51,'BTC note')")
        db.execute("INSERT INTO imported VALUES ('A')")
    assert BotMemory("A").recall("BTC")[0]["text"] == "BTC note"
    with closing(sqlite3.connect(memory_file)) as reader:
        assert reader.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert reader.execute("PRAGMA user_version").fetchone()[0] == 1
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 1
        BotMemory("A").store("ETH note")
        assert reader.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 1
        reader.rollback()
        assert reader.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 2
        assert reader.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
    assert [row["text"] for row in BotMemory("A").list_recent()] == ["ETH note", "BTC note"]
    assert BotMemory("B").recall("BTC") == []
