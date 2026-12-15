"""A stale selection cannot re-home a strategy after the submitter lost ownership."""

import sqlite3

import pytest

from forven import db
from tests.test_gauntlet_queue_integrity import _strategy


@pytest.mark.parametrize("edited", [False, True])
def test_assignment_checks_authority_after_scoring_under_writer_lock(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, edited: bool,
) -> None:
    sid = _strategy()
    called = []

    def select(strategy_id: str) -> tuple[str, str, float, dict]:
        assert strategy_id == sid
        if edited:
            with db.get_db() as conn:
                conn.execute("UPDATE strategies SET timeframe='1d' WHERE id=?", (sid,))
        return "ETH/USDT", "4h", 10.0, {}

    def still_current(conn: sqlite3.Connection) -> bool:
        called.append(conn.in_transaction)
        return conn.execute("SELECT timeframe FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "1h"

    monkeypatch.setattr(db, "resolve_best_symbol_timeframe", select)
    assigned = db.auto_assign_best_symbol(sid, guard=still_current)
    assert called == [True]
    assert assigned == (None if edited else "ETH/USDT")
    with db.get_db() as conn:
        actual = conn.execute("SELECT timeframe FROM strategies WHERE id=?", (sid,)).fetchone()[0]
    assert actual == ("1d" if edited else "4h")
