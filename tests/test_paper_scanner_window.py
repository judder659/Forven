"""The scanner window visits large payloads only for eligible strategy dates or unusual timestamps."""

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from forven.research_missions import paper_records as records
from tests.mission_paper_helpers import A, B, seed_book

END = datetime(2026, 11, 1, tzinfo=timezone.utc)
START = END - records.WEEK


def test_covering_index_and_exact_timestamp_fallback(forven_db: Path) -> None:
    with closing(sqlite3.connect(forven_db)) as conn:
        params = records._scanner_bounds(A, START, END)
        query = "SELECT ts,metrics_json " + records._SCANNER_WINDOW + " AND +symbol=?"
        plans = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + query, (*params, "BTC"))]
        assert any("COVERING INDEX" in line and "ts>?" in line and "ts<?" in line for line in plans)
        assert not any(line.startswith("SCAN scanner_signal_results") for line in plans)
        conn.executemany("""
            INSERT INTO scanner_signal_results(strategy_id,ts,symbol,signal_type,block_reason)
            VALUES(?,?,'BTC','evaluate','risk_halt')
        """, [(A, value) for value in (
            "2024-01-01T00:00:00Z", "2027-01-01T00:00:00Z", "2026-10-24T23:00:00-01:00",
            "2026-11-01T00:30:00+01:00", "20261026T010000Z", "2026-W44-1T13:00:00Z", "invalid",
        )] + [(B, "2026-10-26T00:00:00Z")])
        rows = [row[0] for row in conn.execute(query, (*params, "BTC"))]
        assert len(rows) == 5 and "invalid" in rows
        assert records._departed_incident(conn, A, START, END)
        conn.execute("DELETE FROM scanner_signal_results WHERE ts GLOB '????-??-??*'")
        assert records._departed_incident(conn, A, START, END)


def test_compact_dates_preserve_marks_and_malformed_dates_hold(forven_db: Path) -> None:
    with closing(sqlite3.connect(forven_db)) as conn:
        seed_book(conn, END.isoformat())
        before = records.read_book(conn, END).series[A]
        assert before.ready
        conn.execute("UPDATE scanner_signal_results SET ts=replace(ts, '-', '') WHERE strategy_id=?", (A,))
        after = records.read_book(conn, END).series[A]
        assert after.ready and before.ticks == after.ticks and before.returns == after.returns
        conn.execute("""INSERT INTO scanner_signal_results(strategy_id,ts,symbol,signal_type)
            VALUES(?, 'invalid', 'BTC', 'evaluate')""", (A,))
        broken = records.read_book(conn, END).series[A]
        assert not broken.ready and "Scanner timestamp unavailable." in broken.problems
