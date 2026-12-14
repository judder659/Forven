"""Bot observations in SQLite, with local full-text recall."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import logging
import os
import re
import sqlite3
from typing import Iterator
from uuid import uuid4

from forven.bot_factory.legacy_memory import documents

logger = logging.getLogger(__name__)


def _disabled() -> bool:
    # Preserve existing operator preferences and the Windows runner default.
    return bool(os.getenv("FORVEN_DISABLE_CHROMA_IN_PROCESS") or os.getenv("FORVEN_DISABLE_CHROMA"))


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
        from forven.config import FORVEN_HOME

        FORVEN_HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(FORVEN_HOME / "bot-memory.sqlite3", timeout=3)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS notes(
                id INTEGER PRIMARY KEY, bot TEXT NOT NULL, doc TEXT NOT NULL, stamp TEXT NOT NULL,
                metadata TEXT NOT NULL, UNIQUE(bot,doc))""")
            db.execute("CREATE INDEX IF NOT EXISTS latest ON notes(bot,stamp DESC,id DESC)")
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS contents USING fts5(body)")
            db.execute("CREATE TABLE IF NOT EXISTS imported(bot TEXT PRIMARY KEY)")
            # New notes can be saved even if an old snapshot needs repair.
            # Serialize first import with deletion and recheck after locking.
            if read and not db.execute("SELECT 1 FROM imported WHERE bot=?", (self.bot_id,)).fetchone():
                db.execute("BEGIN IMMEDIATE")
                if db.execute("INSERT OR IGNORE INTO imported VALUES (?)", (self.bot_id,)).rowcount:
                    path = FORVEN_HOME / "chroma" / "bots" / "chroma.sqlite3"
                    try:
                        path.stat()
                    except FileNotFoundError:
                        pass
                    else:
                        for key, text, meta in documents(path, self.bot_id):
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
        terms = list(dict.fromkeys(re.findall(r"[^\W_]+", query[:1024].casefold())))[:32]
        if not terms:
            return []
        # Quote every token, including FTS operators such as OR and NEAR.
        match = " OR ".join(f'"{word}"' for word in terms)
        try:
            with self._open(read=True) as db:
                rows = db.execute("""
                    SELECT body,metadata,rank FROM contents JOIN notes ON notes.id=contents.rowid
                    WHERE contents MATCH ? AND bot=? ORDER BY rank,stamp DESC,id DESC LIMIT ?
                """, (match, self.bot_id, n_results))
                return [{"text": body, "metadata": json.loads(meta), "relevance": -rank}
                        for body, meta, rank in rows]
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            logger.warning("Bot memory recall unavailable (%s)", type(exc).__name__)
            return []

    def list_recent(self, limit: int = 50) -> list[dict]:
        if _disabled() or limit <= 0:
            return []
        try:
            with self._open(read=True) as db:
                rows = db.execute("""
                    SELECT doc,body,metadata FROM notes JOIN contents ON notes.id=contents.rowid
                    WHERE bot=? ORDER BY stamp DESC,id DESC LIMIT ?
                """, (self.bot_id, limit))
                return [{"id": key, "text": body, "metadata": json.loads(meta)} for key, body, meta in rows]
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            raise RuntimeError("Bot memory unavailable. Check storage and the legacy snapshot.") from exc

    def delete_collection(self) -> None:
        with self._open() as db:
            # A deleted bot must never be re-imported from the read-only archive.
            db.execute("INSERT OR IGNORE INTO imported VALUES (?)", (self.bot_id,))
            db.execute("DELETE FROM contents WHERE rowid IN (SELECT id FROM notes WHERE bot=?)", (self.bot_id,))
            db.execute("DELETE FROM notes WHERE bot=?", (self.bot_id,))
