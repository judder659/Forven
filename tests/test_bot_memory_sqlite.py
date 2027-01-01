"""Persistence, ownership and recovery without a native embedding runtime."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

import pytest

from forven.bot_factory.memory import BotMemory


@pytest.fixture(autouse=True)
def profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("forven.config.FORVEN_HOME", tmp_path)
    for key in ("FORVEN_DISABLE_CHROMA", "FORVEN_DISABLE_CHROMA_IN_PROCESS"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path


def test_restart_scope_order_and_query_syntax() -> None:
    a, b = "x" * 32 + "a", "x" * 32 + "b"
    BotMemory(a).store("BTC up", {"bot_id": b, "profit": 0.75})
    BotMemory(a).store("ETH down")
    BotMemory(b).store("BTC private")
    assert BotMemory(a).list_recent(1)[0]["text"] == "ETH down"
    results = BotMemory(a).recall('BTC " OR * )')
    assert [m["text"] for m in results] == ["BTC up"]
    assert results[0]["metadata"]["bot_id"] == a
    assert results[0]["metadata"]["profit"] == 0.75
    assert BotMemory(a).recall("BTC", 0) == []
    assert BotMemory(a).recall("  ") == []
    BotMemory(a).delete_collection()
    assert BotMemory(a).recall("BTC") == []
    assert BotMemory(b).recall("BTC")[0]["text"] == "BTC private"


def test_concurrent_first_write() -> None:
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda i: BotMemory("bot").store(f"note {i}"), range(30)))
    assert len(BotMemory("bot").list_recent()) == 30


def legacy(profile: Path) -> Path:
    path = profile / "chroma/bots/chroma.sqlite3"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
        CREATE TABLE collections(id, name);
        CREATE TABLE collection_metadata(collection_id,key,str_value);
        CREATE TABLE segments(id,collection,scope);
        CREATE TABLE embeddings(id,segment_id,embedding_id);
        CREATE TABLE embedding_metadata(id,key,string_value,int_value,float_value,bool_value);
        CREATE TABLE max_seq_id(segment_id,seq_id);
        CREATE TABLE embeddings_queue(topic,seq_id);
        INSERT INTO collections VALUES('cc','bot-A');
        INSERT INTO collection_metadata VALUES('cc','bot_id','A');
        INSERT INTO segments VALUES('seg','cc','METADATA');
        INSERT INTO embeddings VALUES(1,'seg','first'),(2,'seg','second');
        INSERT INTO embedding_metadata VALUES
        (1,'chroma:document','BTC',NULL,NULL,NULL),(1,'bot_id','A',NULL,NULL,NULL),
        (1,'timestamp','2026-01-01',NULL,NULL,NULL),(1,'flag',NULL,NULL,NULL,0),
        (2,'chroma:document','ETH',NULL,NULL,NULL),(2,'bot_id','A',NULL,NULL,NULL),
        (2,'timestamp','2026-01-02',NULL,NULL,NULL);
        INSERT INTO max_seq_id VALUES('seg',2);
        INSERT INTO embeddings_queue VALUES('persistent://default/default/cc',2);
        """)
    return path


def test_migration_idempotent_and_deletion_permanent(profile: Path) -> None:
    path = legacy(profile)
    digest = hashlib.sha256(path.read_bytes()).digest()
    assert BotMemory("B").list_recent() == []
    assert [r["id"] for r in BotMemory("A").list_recent()] == ["second", "first"]
    assert BotMemory("A").recall("btc")[0]["metadata"]["flag"] is False
    BotMemory("A").store("third")
    assert len(BotMemory("A").list_recent()) == 3
    BotMemory("A").delete_collection()
    assert BotMemory("A").list_recent() == []
    assert hashlib.sha256(path.read_bytes()).digest() == digest


def test_mixed_legacy_timestamps_import_without_reordering_or_losing_notes(profile: Path) -> None:
    path = legacy(profile)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE embedding_metadata SET string_value='market signal' WHERE key='chroma:document'")
        db.execute("UPDATE embedding_metadata SET string_value=NULL, int_value=1767484800000 WHERE key='timestamp' AND id=2")
        for index, key, stamp in (
            (3, "seconds", (None, None, 1767398400.25, None)),
            (4, "missing", None),
            (5, "null", (None, None, None, None)),
            (6, "epoch", (None, 0, None, None)),
            (7, "unknown", (None, None, None, 1)),
        ):
            db.execute("INSERT INTO embeddings VALUES(?, 'seg', ?)", (index, key))
            db.execute("INSERT INTO embedding_metadata VALUES(?, 'chroma:document', 'market signal',NULL,NULL,NULL)", (index,))
            db.execute("INSERT INTO embedding_metadata VALUES(?, 'bot_id', 'A',NULL,NULL,NULL)", (index,))
            if stamp is not None:
                db.execute("INSERT INTO embedding_metadata VALUES(?, 'timestamp',?,?,?,?)", (index, *stamp))

    digest = hashlib.sha256(path.read_bytes()).digest()
    memory = BotMemory("A")
    expected = [
        ("second", "2026-01-04T00:00:00+00:00"),
        ("seconds", "2026-01-03T00:00:00.250000+00:00"),
        ("first", "2026-01-01"),
        ("epoch", "1970-01-01T00:00:00+00:00"),
        ("unknown", ""), ("null", ""), ("missing", ""),
    ]
    assert [(row["id"], row["metadata"]["timestamp"]) for row in memory.list_recent()] == expected
    assert [(row["id"], row["metadata"]["timestamp"]) for row in memory.search("market signal")] == expected
    assert [row["metadata"]["timestamp"] for row in memory.recall("market signal", len(expected))] == [
        stamp for _, stamp in expected
    ]
    with closing(sqlite3.connect(profile / "bot-memory.sqlite3")) as db:
        assert db.execute("SELECT doc,stamp FROM notes ORDER BY stamp DESC,id DESC").fetchall() == expected
        assert db.execute("SELECT COUNT(*) FROM imported WHERE bot='A'").fetchone() == (1,)
    assert hashlib.sha256(path.read_bytes()).digest() == digest


def test_already_imported_decimal_dates_read_in_order_without_rewriting_notes(profile: Path) -> None:
    memory = BotMemory("A")
    assert memory.list_recent() == []
    path = profile / "bot-memory.sqlite3"
    original = [
        ("old-iso", "2026-01-01T00:00:00+00:00"),
        ("seconds", "1767398400.25"),
        ("milliseconds", "1767484800000"),
        ("missing", ""),
        ("unknown", "1e99"),
    ]
    with closing(sqlite3.connect(path)) as db, db:
        for key, stamp in original:
            inserted = db.execute("INSERT INTO notes(bot,doc,stamp,metadata) VALUES ('A',?,?,?)",
                                  (key, stamp, json.dumps({"bot_id": "A", "timestamp": stamp})))
            db.execute("INSERT INTO contents(rowid,body) VALUES (?, 'market signal')", (inserted.lastrowid,))
    assert [row["id"] for row in memory.search("market signal", 3)] == ["milliseconds", "seconds", "old-iso"]
    assert [row["id"] for row in memory.list_recent(3)] == ["milliseconds", "seconds", "old-iso"]
    assert [row["metadata"]["timestamp"] for row in memory.recall("market signal")] == [
        "2026-01-04T00:00:00+00:00", "2026-01-03T00:00:00.250000+00:00", "2026-01-01T00:00:00+00:00", "", "",
    ]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT doc,stamp FROM notes ORDER BY id").fetchall() == original
        assert [json.loads(row[0])["timestamp"] for row in db.execute("SELECT metadata FROM notes ORDER BY id")] == [
            stamp for _, stamp in original
        ]


@pytest.mark.parametrize("change", [
    "UPDATE embedding_metadata SET string_value='B' WHERE key='bot_id' AND id=2",
    "UPDATE collection_metadata SET str_value='B'",
    "UPDATE max_seq_id SET seq_id=1",
    "DELETE FROM embedding_metadata WHERE key='chroma:document' AND id=2",
])
def test_unsafe_import_is_atomic_and_retryable(profile: Path, change: str) -> None:
    path = legacy(profile)
    backup = path.read_bytes()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(change)
    with pytest.raises(RuntimeError, match="memory"):
        BotMemory("A").list_recent()
    path.write_bytes(backup)
    assert len(BotMemory("A").list_recent()) == 2


def test_import_failure_keeps_new_observations_and_reports_unavailability(profile: Path) -> None:
    from fastapi import HTTPException
    from forven.routers.bot_factory import get_bot_memory

    path = legacy(profile)
    backup = path.read_bytes()
    path.write_bytes(b"unreadable")
    memory = BotMemory("A")
    memory.store("new note")
    with pytest.raises(HTTPException) as err:
        get_bot_memory("A")
    assert err.value.status_code == 503
    path.write_bytes(backup)
    assert len(memory.list_recent()) == 3
    assert memory.recall("new")[0]["text"] == "new note"
