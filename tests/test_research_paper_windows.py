"""Large-book settlement and reuse of adjacent windows within an isolated read."""

from datetime import datetime
import sqlite3

import pytest

from forven import db
from forven.research_missions import paper_records, paper_windows, research_pilot as pilot
from tests.mission_helpers import scalar
from tests.mission_paper_helpers import A
from tests.test_research_delegated_paper import (
    _change, _cycle, _row, at, book as book, enabled as enabled, isolated as isolated, profile as profile,
)
from tests.test_research_selection import _populate


def test_settle_at_cohort_limit(book: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    read = paper_records.read_book
    calls = []

    def record(conn: sqlite3.Connection, end: datetime) -> paper_records.Book:
        calls.append(end)
        return read(conn, end)

    _populate(monkeypatch, paper_records.MAX_MEMBERS)
    monkeypatch.setattr(paper_records, "read_book", record)
    _change()
    key = _cycle()
    assert key and _row(key)["state"] == "dispatched"
    assert sorted(calls) == [datetime.fromisoformat(at(day)) for day in (-14, -7, 0)]
    calls.clear()
    book[0] = 8
    assert _cycle() is None
    assert _row(key)["state"] == "completed"
    assert pilot.status()["active_experiments"] == 0
    assert scalar("SELECT COUNT(*) FROM research_grant_usage") == 1
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 1
    assert scalar("""SELECT json_array_length(o.body_json,'$.members')
        FROM research_proposal_outcomes r JOIN research_portfolio_observations o ON o.id=r.observation_id""") == 64
    # The recheck has two adjacent baselines and one forward window. A fresh
    # selection snapshot can independently read that forward window again.
    assert calls.count(datetime.fromisoformat(at(-7))) == 1


def test_raw_book_cache_cannot_hide_a_correction() -> None:
    end = datetime.fromisoformat(at(0))
    with paper_windows.book_cache(), db.get_db() as conn:
        conn.execute("BEGIN")
        first = paper_windows.read_book(conn, end)
        assert first is paper_windows.read_book(conn, end)
        with paper_windows.book_cache():
            assert paper_windows.read_book(conn, end) is not first
        with db.get_db() as other:
            other.execute("BEGIN")
            assert paper_windows.read_book(other, end) is not first
        conn.commit()
        with db.get_db_immediate() as other:
            other.execute("UPDATE trades SET net_pnl_pct=NULL WHERE strategy_id=? AND opened_at<?", (A, at(0)))
        conn.execute("BEGIN")
        updated = paper_windows.read_book(conn, end)
        assert updated.evidence != first.evidence
        conn.execute("DELETE FROM trades WHERE strategy_id=?", (A,))
        assert paper_windows.read_book(conn, end).evidence != updated.evidence
        conn.rollback()
        conn.execute("BEGIN")
        assert paper_windows.read_book(conn, end).evidence == updated.evidence
