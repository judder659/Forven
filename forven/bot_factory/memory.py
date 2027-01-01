"""Bot observations in SQLite, with local full-text recall."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Iterator
from uuid import uuid4

from forven.bot_factory.legacy_memory import documents, normalize_timestamp

logger = logging.getLogger(__name__)
_APPLICATION_ID = 0x4656424D  # FVBM
_SCHEMA_VERSION = 1
_SCHEMA_LOCK = threading.Lock()


def _disabled() -> bool:
    # Preserve existing operator preferences and the Windows runner default.
    return bool(os.getenv("FORVEN_DISABLE_CHROMA_IN_PROCESS") or os.getenv("FORVEN_DISABLE_CHROMA"))


def _memory_path(*, create_home: bool = True) -> Path:
    from forven import config
    from forven.db import _assert_db_access_allowed

    _assert_db_access_allowed()
    home = Path(config.FORVEN_HOME)
    path = home / "bot-memory.sqlite3"
    resolved = path.resolve()
    for protected in (Path(config.FORVEN_DB), Path(config.FORVEN_LAB_DB), home / "chroma/bots/chroma.sqlite3"):
        if resolved == protected.resolve() or (path.exists() and protected.exists() and path.samefile(protected)):
            raise ValueError("Bot memory must use its own SQLite file.")
    if create_home:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def _schema_version(db: sqlite3.Connection) -> int:
    application, version = db.execute(
        "SELECT application_id, user_version FROM pragma_application_id, pragma_user_version"
    ).fetchone()
    if (application, version) not in ((0, 0), (_APPLICATION_ID, _SCHEMA_VERSION)):
        raise ValueError("Unrecognized or newer bot memory database. Restore a compatible backup.")
    if version == 0:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables and not {"notes", "contents", "imported"}.issubset(tables):
            raise ValueError("Unexpected tables in the bot memory database. Check the file before retrying.")
    return version


def _terms(query: str) -> list[str]:
    # User text is tokenized as words, never interpreted as FTS syntax.
    return list(dict.fromkeys(re.findall(r"[^\W_]+", query[:1024].casefold())))[:32]


def _note_metadata(raw: str) -> dict:
    metadata = json.loads(raw)
    if not isinstance(metadata, dict):
        return {}
    if "timestamp" in metadata:
        metadata["timestamp"] = normalize_timestamp(metadata["timestamp"])
    return metadata


def _stamp_order(db: sqlite3.Connection, bot_id: str) -> str:
    # New imports and regular writes use ISO text, which the existing index sorts.
    # Older imports can contain decimal strings. Correct their order in the read.
    nonstandard = db.execute(
        "SELECT 1 FROM notes WHERE bot=? AND stamp<>'' "
        "AND stamp NOT GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*' LIMIT 1",
        (bot_id,),
    ).fetchone()
    if not nonstandard:
        return "stamp"
    db.create_function("normalized_memory_stamp", 1, normalize_timestamp, deterministic=True)
    return "normalized_memory_stamp(stamp)"


def _prepare_schema(db: sqlite3.Connection) -> None:
    """Adopt the existing unversioned FTS store atomically, without rebuilding notes."""
    db.execute("PRAGMA trusted_schema=OFF")
    with _SCHEMA_LOCK:
        version = _schema_version(db)
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise ValueError("Bot memory cannot enable WAL. Check local storage permissions.")
        if version == _SCHEMA_VERSION:
            return
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS notes(
                id INTEGER PRIMARY KEY, bot TEXT NOT NULL, doc TEXT NOT NULL, stamp TEXT NOT NULL,
                metadata TEXT NOT NULL, UNIQUE(bot,doc))""")
            db.execute("CREATE INDEX IF NOT EXISTS latest ON notes(bot,stamp DESC,id DESC)")
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS contents USING fts5(body)")
            db.execute("CREATE TABLE IF NOT EXISTS imported(bot TEXT PRIMARY KEY)")
            db.execute(f"PRAGMA application_id={_APPLICATION_ID}")
            db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")


class BotMemory:
    def __init__(self, bot_id: str) -> None:
        self.bot_id = bot_id

    def _insert(self, db: sqlite3.Connection, key: str, text: str, meta: dict) -> None:
        cursor = db.execute(
            "INSERT INTO notes(bot,doc,stamp,metadata) VALUES (?,?,?,?)",
            (self.bot_id, key, meta["timestamp"], json.dumps(meta, allow_nan=False)),
        )
        db.execute("INSERT INTO contents(rowid,body) VALUES (?,?)", (cursor.lastrowid, text))

    @contextmanager
    def _open(self, *, read: bool = False) -> Iterator[sqlite3.Connection]:
        path = _memory_path()
        with closing(sqlite3.connect(path, timeout=3)) as db, db:
            _prepare_schema(db)
            # New notes can be saved even if an old snapshot needs repair.
            # Serialize first import with deletion and recheck after locking.
            if read and not db.execute("SELECT 1 FROM imported WHERE bot=?", (self.bot_id,)).fetchone():
                db.execute("BEGIN IMMEDIATE")
                if db.execute("INSERT OR IGNORE INTO imported VALUES (?)", (self.bot_id,)).rowcount:
                    legacy = path.parent / "chroma" / "bots" / "chroma.sqlite3"
                    try:
                        legacy.stat()
                    except FileNotFoundError:
                        pass
                    else:
                        for key, text, meta in documents(legacy, self.bot_id):
                            self._insert(db, key, text, meta)
            yield db

    def store(self, text: str, metadata: dict | None = None) -> None:
        if _disabled():
            return
        try:
            meta = {**(metadata or {}), "bot_id": self.bot_id, "timestamp": datetime.now(timezone.utc).isoformat()}
            with self._open() as db:
                self._insert(db, str(uuid4()), text, meta)
        except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
            # An optional observation must never interrupt position management.
            logger.warning("Bot memory write failed (%s)", type(exc).__name__)

    def recall(self, query: str, n_results: int = 5) -> list[dict]:
        if _disabled() or n_results <= 0:
            return []
        terms = _terms(query)
        if not terms:
            return []
        # Quote every token, including FTS operators such as OR and NEAR.
        match = " OR ".join(f'"{word}"' for word in terms)
        try:
            with self._open(read=True) as db:
                order = _stamp_order(db, self.bot_id)
                rows = db.execute(f"""
                    SELECT body,metadata,rank FROM contents JOIN notes ON notes.id=contents.rowid
                    WHERE contents MATCH ? AND bot=? ORDER BY rank,{order} DESC,id DESC LIMIT ?
                """, (match, self.bot_id, n_results))
                return [{"text": body, "metadata": _note_metadata(meta), "relevance": -rank}
                        for body, meta, rank in rows]
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            logger.warning("Bot memory recall unavailable (%s)", type(exc).__name__)
            return []

    def search(self, query: str, limit: int = 50) -> list[dict]:
        """Find all requested words in this bot's index. Never create or migrate it."""
        terms = _terms(query)
        if _disabled() or not terms or limit <= 0:
            return []
        match = " AND ".join(f'"{word}"' for word in terms)
        try:
            path = _memory_path(create_home=False)
            if not path.exists():
                return []
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                _schema_version(db)
                order = _stamp_order(db, self.bot_id)
                rows = db.execute(f"""
                    SELECT doc,body,metadata FROM contents JOIN notes ON notes.id=contents.rowid
                    WHERE contents MATCH ? AND bot=? ORDER BY rank,{order} DESC,id DESC LIMIT ?
                """, (match, self.bot_id, min(limit, 100)))
                return [{"id": key, "text": body, "metadata": _note_metadata(meta)} for key, body, meta in rows]
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            raise RuntimeError("Bot memory search unavailable. Check the local index.") from exc

    def list_recent(self, limit: int = 50) -> list[dict]:
        if _disabled() or limit <= 0:
            return []
        try:
            with self._open(read=True) as db:
                order = _stamp_order(db, self.bot_id)
                rows = db.execute(f"""
                    SELECT doc,body,metadata FROM notes JOIN contents ON notes.id=contents.rowid
                    WHERE bot=? ORDER BY {order} DESC,id DESC LIMIT ?
                """, (self.bot_id, limit))
                return [{"id": key, "text": body, "metadata": _note_metadata(meta)} for key, body, meta in rows]
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            raise RuntimeError("Bot memory unavailable. Check storage and the legacy snapshot.") from exc

    def delete_collection(self) -> None:
        with self.deleting_collection():
            pass

    @contextmanager
    def deleting_collection(self) -> Iterator[None]:
        """Keep notes and full-text rows recoverable until the bot delete succeeds."""
        with self._open() as db:
            # A deleted bot must never be re-imported from the read-only archive.
            db.execute("INSERT OR IGNORE INTO imported VALUES (?)", (self.bot_id,))
            db.execute("DELETE FROM contents WHERE rowid IN (SELECT id FROM notes WHERE bot=?)", (self.bot_id,))
            db.execute("DELETE FROM notes WHERE bot=?", (self.bot_id,))
            yield
