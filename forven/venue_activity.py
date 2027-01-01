"""Check wallet routing and outstanding venue exposure before changing accounts."""

import sqlite3


def parse_testnet_choice(value: object) -> bool | None:
    """An unrecognized wallet network is not an explicit Mainnet selection."""
    raw = str(value).strip().lower()
    if raw in {"1", "true", "yes", "on", "y"}:
        return True
    if raw in {"0", "false", "no", "off", "n"}:
        return False
    return None


def has_unsettled_exchange_activity(conn: sqlite3.Connection, *, books_only: bool = False) -> bool:
    """An entry or reservation can post after the venue last reported a flat account."""
    return conn.execute(
        """SELECT 1 FROM (
               SELECT execution_type, book FROM trades
                WHERE status IN ('OPEN', 'PENDING', 'PENDING_OPEN', 'OPENING', 'SUBMITTED', 'CLOSING')
               UNION ALL
               SELECT execution_type, book FROM portfolio_positions
           )
           WHERE LOWER(TRIM(COALESCE(execution_type, ''))) NOT IN ('paper', 'paper_challenger', 'replay')
             AND (? = 0 OR LOWER(TRIM(COALESCE(book, ''))) NOT IN ('', 'main'))
           LIMIT 1""",
        (int(books_only),),
    ).fetchone() is not None
