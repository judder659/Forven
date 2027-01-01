"""Reuse shared input weeks only inside a bounded, read-only observation snapshot."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import sqlite3
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from forven.research_missions.paper_records import Book

_books: ContextVar[dict[tuple[sqlite3.Connection, int, datetime], Book] | None] = ContextVar(
    "research_paper_books", default=None,
)


@contextmanager
def book_cache() -> Iterator[None]:
    """Each budget owns its own cache, including a nested verification."""
    token = _books.set({})
    try:
        yield
    finally:
        _books.reset(token)


def read_book(conn: sqlite3.Connection, end: datetime) -> Book:
    from forven.research_missions import paper_records

    books = _books.get()
    # A rolled-back local write does not change data_version. Restrict reuse
    # to explicit reads on a connection that has not performed any DML.
    if books is None or not conn.in_transaction or conn.total_changes:
        return paper_records.read_book(conn, end)
    key = (conn, conn.execute("PRAGMA data_version").fetchone()[0], end)
    if key not in books:
        # Adjacent observations share a week. Bound the working set even
        # when a report walks unrelated historic cutoffs.
        if len(books) >= 3:
            books.pop(next(iter(books)))
        books[key] = paper_records.read_book(conn, end)
    return books[key]
