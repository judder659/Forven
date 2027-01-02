"""Disposable, profile-local field hints for verified operator history.

A finding can render differently after an upgrade or a review deadline, without
a new version. Never use a posting (including its absence) as evidence. Search
only a currently permitted row and always check today's text literally.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
import sqlite3

from forven.work_budget import check_work_budget


# One document per allowed field. No prose, positions, snippets or other
# profile information in the index. Tokens are still private profile data.
_SCHEMA = (
    "CREATE VIRTUAL TABLE research_finding_fts USING "
    "fts5(terms, content='', detail=none, tokenize='trigram case_sensitive 1')"
)
_STRIDE = 256
_MAX_SEQUENCE = (2**63 - 1) // _STRIDE


def _fields(item: dict) -> tuple[str, ...]:
    return (
        item["claim"], item["control"], item["scope"], item["summary"], item["subject"], item["source"],
        item["conclusion"].replace("_", " "), *item["limitations"], *item["holds"],
    )


def contains(item: dict, phrase: str) -> bool:
    """Reference check for a casefolded literal, within one field only."""
    return any(phrase in field.casefold() for field in _fields(item))


def install_schema(conn: sqlite3.Connection) -> bool:
    """An older SQLite build without trigrams can still use structured search."""
    in_transaction = conn.in_transaction
    try:
        existing = conn.execute("SELECT sql FROM sqlite_schema WHERE name='research_finding_fts'").fetchone()
        if existing is not None:
            # Do not write a summary into a lookalike ordinary table.
            return existing[0] == _SCHEMA
        conn.execute(_SCHEMA)
    except sqlite3.DatabaseError:
        if in_transaction and not conn.in_transaction:
            # A storage failure can abort the entire import. Never report a
            # successful save after losing the outer transaction.
            raise
        return False
    return True


def _write(conn: sqlite3.Connection, rows: Iterable[tuple[int, dict]], *, reset: bool) -> bool:
    if not install_schema(conn):
        return False
    # A failed rebuild must not commit an empty or partial index. Do not
    # commit or undo any part of the enclosing evidence transaction.
    conn.execute("SAVEPOINT finding_terms")
    try:
        if reset:
            conn.execute("INSERT INTO research_finding_fts(research_finding_fts) VALUES('delete-all')")
        for sequence, item in rows:
            check_work_budget()
            if not 1 <= sequence <= _MAX_SEQUENCE:
                raise sqlite3.DataError("Finding sequence does not fit an index document ID")
            conn.executemany(
                "INSERT INTO research_finding_fts(rowid,terms) VALUES(?,?)",
                ((sequence * _STRIDE + n, field.casefold()) for n, field in enumerate(_fields(item)[:_STRIDE])),
            )
    except BaseException as exc:
        if not conn.in_transaction:
            raise
        conn.execute("ROLLBACK TO finding_terms")
        conn.execute("RELEASE finding_terms")
        if isinstance(exc, sqlite3.DatabaseError):
            return False
        raise
    conn.execute("RELEASE finding_terms")
    return True


def add(conn: sqlite3.Connection, sequence: int, item: dict) -> bool:
    """Index a newly inserted, verified version inside its import transaction."""
    return _write(conn, [(sequence, item)], reset=False)


def rebuild(conn: sqlite3.Connection, rows: Iterable[tuple[int, dict]]) -> bool:
    """Replace all postings from freshly authorized, current projections."""
    return _write(conn, rows, reset=True)


def _expression(phrase: str) -> str:
    # detail=none matches single trigrams. A bounded sample of necessary
    # trigrams avoids building a long expression for a pasted sentence.
    last = len(phrase) - 3
    offsets = sorted({0, last // 2, last})
    return " AND ".join('"' + phrase[i : i + 3].replace('"', '""') + '"' for i in offsets)


def matches(conn: sqlite3.Connection, phrase: str) -> Callable[[sqlite3.Row, dict], bool]:
    """Return a read-only literal matcher to call *after* source verification."""
    expression = _expression(phrase) if len(phrase) >= 3 and "\x00" not in phrase else None

    def match(row: sqlite3.Row, item: dict) -> bool:
        nonlocal expression
        sequence = row["sequence"]
        if expression is None or not 1 <= sequence <= _MAX_SEQUENCE:
            return contains(item, phrase)
        base = sequence * _STRIDE
        try:
            hits = {
                result[0] - base for result in conn.execute(
                    """SELECT rowid FROM research_finding_fts
                       WHERE research_finding_fts MATCH ? AND rowid BETWEEN ? AND ?""",
                    (expression, base, base + _STRIDE - 1),
                )
            }
        except (sqlite3.DatabaseError, UnicodeError):
            expression = None
            return contains(item, phrase)
        fields = _fields(item)
        if any(phrase in fields[i].casefold() for i in hits if i < len(fields)):
            return True
        # Missing, stale or reordered fields can still contain the phrase.
        return any(phrase in field.casefold() for i, field in enumerate(fields) if i not in hits)

    return match
