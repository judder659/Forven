"""Read a stopped Chroma 1.x SQLite metadata snapshot without importing Chroma."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path
import re
import sqlite3
from typing import Iterator

from forven.util import assert_db_access_allowed

_EPOCH_TEXT = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_MILLISECONDS_THRESHOLD = 100_000_000_000


def normalize_timestamp(value: object) -> str:
    """Keep ISO stamps and render legacy Unix seconds or milliseconds in UTC."""
    if isinstance(value, str):
        if not value:
            return ""
        try:
            datetime.fromisoformat(value)
        except ValueError:
            value = value.strip()
            if not _EPOCH_TEXT.fullmatch(value):
                return ""
        else:
            return value
    elif isinstance(value, bool) or not isinstance(value, (int, float)):
        return ""

    try:
        epoch = float(value)
        # Millisecond timestamps for modern observations have at least 12 digits.
        if abs(epoch) >= _MILLISECONDS_THRESHOLD:
            epoch /= 1000
        return datetime.fromtimestamp(epoch, timezone.utc).isoformat()
    except (OSError, OverflowError, ValueError):
        return ""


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
                if not name or name in meta:
                    raise ValueError("Unsupported memory metadata")
                populated = sum(x is not None for x in (string, integer, number, flag))
                if name == "timestamp" and populated == 0:
                    meta[name] = None
                    continue
                if populated != 1:
                    raise ValueError("Unsupported memory metadata")
                meta[name] = bool(flag) if flag is not None else next(
                    x for x in (string, integer, number) if x is not None
                )
            text = meta.pop("chroma:document", None)
            if meta.get("bot_id") != bot_id or not isinstance(text, str):
                raise ValueError("Incomplete or mixed memory records")
            meta["timestamp"] = normalize_timestamp(meta.get("timestamp"))
            yield key, text, meta
