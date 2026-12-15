"""Read a stopped Chroma 1.x SQLite metadata snapshot without importing Chroma."""
from __future__ import annotations

from contextlib import closing
from itertools import groupby
from pathlib import Path
import sqlite3
from typing import Iterator

from forven.util import assert_db_access_allowed


def documents(path: Path, bot_id: str) -> Iterator[tuple[str, str, dict]]:
    """Yield only materialized documents whose collection and full owner agree."""
    assert_db_access_allowed()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        matches = db.execute("""
            SELECT c.id, m.str_value, s.id FROM collections c
            LEFT JOIN collection_metadata m ON c.id=m.collection_id AND m.key='bot_id'
            LEFT JOIN segments s ON c.id=s.collection AND s.scope='METADATA'
            WHERE c.name=?
        """, (f"bot-{bot_id[:32]}",)).fetchall()
        if not matches:
            return
        if len(matches) != 1 or matches[0][1] != bot_id or not matches[0][2]:
            raise ValueError("Ambiguous memory collection")
        collection, _, segment = matches[0]
        pending = db.execute(
            "SELECT max(seq_id) FROM embeddings_queue WHERE topic=?",
            (f"persistent://default/default/{collection}",),
        ).fetchone()[0]
        applied = db.execute("SELECT seq_id FROM max_seq_id WHERE segment_id=?", (segment,)).fetchone()
        if pending is not None:
            seq = applied[0] if applied else 0
            if isinstance(seq, bytes):
                seq = int.from_bytes(seq, "big")
            if not isinstance(seq, int) or seq < pending:
                raise ValueError("Unapplied memory changes")
        rows = db.execute("""
            SELECT e.embedding_id,m.key,m.string_value,m.int_value,m.float_value,m.bool_value
            FROM embeddings e LEFT JOIN embedding_metadata m ON e.id=m.id
            WHERE e.segment_id=? ORDER BY e.id
        """, (segment,))
        for key, group in groupby(rows, lambda row: row[0]):
            meta = {}
            for _, name, string, integer, number, flag in group:
                if not name or name in meta or sum(x is not None for x in (string, integer, number, flag)) != 1:
                    raise ValueError("Unsupported memory metadata")
                meta[name] = bool(flag) if flag is not None else next(
                    x for x in (string, integer, number) if x is not None
                )
            text = meta.pop("chroma:document", None)
            if meta.get("bot_id") != bot_id or not isinstance(text, str) or not meta.get("timestamp"):
                raise ValueError("Incomplete or mixed memory records")
            yield key, text, meta
