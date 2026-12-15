"""Bounded ledger reads still preserve complete ordering, filtering and accounting."""
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import sqlite3

import pytest

from forven import db, scanner, trade_accounting


def _history() -> None:
    with db.get_db() as conn:
        conn.executemany(
            """INSERT INTO trades (id, strategy, strategy_id, asset, direction, entry_price, size, leverage,
                                   pnl_usd, status, execution_type, opened_at, created_at, signal_data)
               VALUES (?, ?, ?, ?, ?, 100, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (f"T{i:03}", f"S{i:03}", f"S{i:03}", "BTC" if i % 2 else "ETH",
                 "long" if i % 2 else "short", i % 3 + 1, i % 2 + 1, None if i % 5 == 0 else i % 3 - 1,
                 ("FAILED", "OPEN", "CLOSED", "CLOSED")[i % 4],
                 ("live", "paper", "paper_challenger")[i % 3],
                 None if i % 7 == 0 else f"2025-01-{i % 23 + 1:02}T00:00:00Z",
                 f"2025-01-{i % 21 + 1:02}T00:00:00Z", '{"metadata":"' + "x" * 1024 + '"}')
                for i in range(96)
            ],
        )


def test_ledger_reads_only_price_filtered_closed_rows_once(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _history()
    calls: Counter[str] = Counter()

    def price_once(tid: str, value: float | None) -> float | None:
        calls[tid] += 1
        return value

    get_db = db.get_db

    @contextmanager
    def traced() -> Iterator[sqlite3.Connection]:
        with get_db() as conn:
            conn.create_function("price_once", 2, price_once)
            yield conn

    monkeypatch.setattr(db, "get_db", traced)
    monkeypatch.setattr(trade_accounting, "net_pnl_sql", lambda: "price_once(id, pnl_usd)")
    stats = db.get_trades_stats(asset="ETH")
    with get_db() as conn:
        rows = conn.execute("SELECT id, pnl_usd FROM trades WHERE status='CLOSED' AND asset='ETH'").fetchall()
    assert calls == Counter(row["id"] for row in rows)
    assert stats["closed_count"] == len(rows)
    assert stats["net_pnl"] == sum(row["pnl_usd"] or 0 for row in rows)
    assert stats["total"] == 48


def test_recent_and_deep_pages_seek_in_time_order_without_sorting_the_ledger(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _history()
    traced_sql: list[str] = []
    get_db = db.get_db

    @contextmanager
    def traced() -> Iterator[sqlite3.Connection]:
        with get_db() as conn:
            conn.set_trace_callback(traced_sql.append)
            yield conn

    monkeypatch.setattr(db, "get_db", traced)
    monkeypatch.setattr(scanner, "get_db", traced)
    recent = db.get_recent_trades(20)
    page = db.get_all_trades(limit=8, offset=75)
    assert [t["id"] for t in scanner._get_open_trades("S001")] == ["T001"]
    statements = [sql for sql in traced_sql if "FROM trades" in sql]
    assert len(statements) == 3
    with get_db() as conn:
        assert [t["id"] for t in recent] == [row[0] for row in conn.execute(
            "SELECT id FROM trades NOT INDEXED ORDER BY opened_at DESC, rowid ASC LIMIT 20"
        )]
        assert [t["id"] for t in page] == [row[0] for row in conn.execute(
            "SELECT id FROM trades NOT INDEXED ORDER BY COALESCE(opened_at,created_at) DESC, id DESC LIMIT 8 OFFSET 75"
        )]
        plans = [
            " ".join(row["detail"] for row in conn.execute("EXPLAIN QUERY PLAN " + sql))
            for sql in statements
        ]
    for plan in plans[:2]:
        assert "USE TEMP B-TREE" not in plan and "INDEX" in plan
    assert "idx_trades_unique_open" in plans[2]


def test_all_ledger_sorts_and_filtered_page_boundaries_return_the_same_complete_rows(forven_db: Path) -> None:
    _history()
    with db.get_db() as conn:
        for key, expression in db._TRADE_SORT_COLUMNS.items():
            for order in ("ASC", "DESC"):
                expected = conn.execute(
                    f"SELECT {db._ALL_TRADE_COLUMNS} FROM trades NOT INDEXED "
                    "WHERE execution_type IN ('paper','paper_challenger') AND asset='BTC' "
                    f"ORDER BY {expression} {order}, id DESC LIMIT 9 OFFSET 12",
                ).fetchall()
                actual = db.get_all_trades(sort=key, sort_dir=order, execution_type="paper", asset="BTC",
                                           offset=12, limit=9)
                assert actual == [dict(row) for row in expected], (key, order)


@pytest.mark.parametrize("search", [None, "T0"])
def test_ledger_page_and_total_observe_one_committed_snapshot(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, search: str | None,
) -> None:
    from forven.api_domains import trading

    _history()
    get_db = db.get_db
    readers = []

    @contextmanager
    def insert_after_read() -> Iterator[sqlite3.Connection]:
        with get_db() as conn:
            readers.append(conn)
            yield conn
        if len(readers) == 1:
            with get_db() as writer:
                writer.execute("UPDATE trades SET asset='ETH' WHERE asset='BTC'")

    monkeypatch.setattr(db, "get_db", insert_after_read)
    page = trading.read_all_trades(limit=100, asset="BTC", search=search)
    assert len(page["trades"]) == page["total"] == 48
    assert len(readers) == 1
    assert trading.read_all_trades(limit=100, asset="BTC", search=search)["total"] == 0


@pytest.mark.parametrize("offset", [0, 3, 100])
def test_searched_page_reports_exact_total_even_past_the_end(forven_db: Path, offset: int) -> None:
    from forven.api_domains import trading

    _history()
    for key in db._TRADE_SORT_COLUMNS:
        for direction in ("asc", "desc"):
            query = {"limit": 4, "offset": offset, "execution_type": "paper", "search": "T01", "sort": key,
                     "sort_dir": direction}
            page = trading.read_all_trades(**query)
            assert page["total"] == 7
            assert page["trades"] == db.get_all_trades(**query)


def test_substring_search_evaluates_each_row_only_once_for_page_and_count(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.api_domains import trading

    _history()
    calls: Counter[str] = Counter()
    get_db = db.get_db
    filters = db._build_trade_filters

    def remember(tid: str) -> bool:
        calls[tid] += 1
        return True

    @contextmanager
    def traced() -> Iterator[sqlite3.Connection]:
        with get_db() as conn:
            conn.create_function("remember", 1, remember)
            yield conn

    def counted(**kwargs: str | None) -> tuple[str, list]:
        where, params = filters(**kwargs)
        return where + " AND remember(id)", params

    monkeypatch.setattr(db, "get_db", traced)
    monkeypatch.setattr(db, "_build_trade_filters", counted)
    page = trading.read_all_trades(search="T0", limit=5)
    assert len(page["trades"]) == 5 and page["total"] == 96
    assert len(calls) == 96 and max(calls.values()) == 1


def test_open_strategy_reads_keep_duplicate_holdings_visible_before_index_recovery(forven_db: Path) -> None:
    _history()
    with db.get_db() as conn:
        conn.execute("DROP INDEX idx_trades_unique_open")
        for execution_id, strategy_id in (("E0199", "S001"), ("E0200", ""), ("E0201", None)):
            conn.execute(
                """INSERT INTO trades(id, strategy, strategy_id, asset, direction, size, entry_price,
                                      status, execution_type) VALUES (?, 'S001', ?, 'BTC', 'long', 1, 100,
                                                                      'OPEN', 'live')""",
                (execution_id, strategy_id),
            )
        conn.execute("UPDATE trades SET strategy='S001' WHERE id='T005'")
    assert [row["id"] for row in scanner._get_open_trades("S001")] == ["T001", "E0199", "E0200", "E0201"]
