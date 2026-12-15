"""Execution IDs are durable links, even when old orders have closed out of order."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from forven import db
from forven.api_domains import trading


def _seed(rows: list[tuple[str, str]], reservation: int) -> None:
    with db.get_db() as conn:
        conn.executemany("""
            INSERT INTO trades(id,strategy,strategy_id,asset,direction,status,execution_type,opened_at,signal_data)
            VALUES (?,'S00001','S00001',?,'long',?,'live',?,?)
            """, [(key, f"COIN{i}", state, f"2026-01-{i+1:02d}",
                   json.dumps({"recovered_from_trade_id": "E0095"}) if key == "E0096" else "{}")
                  for i, (key, state) in enumerate(rows)])
        conn.execute("UPDATE container_counters SET next_val=? WHERE prefix='E'", (reservation,))


@pytest.mark.parametrize(("history", "reservation", "next_key"), [
    ([], 1, "E0001"),
    ([("E0095", "CLOSED"), ("E0096", "OPEN")], 108, "E0108"),
    ([("E0028", "OPEN"), ("E0020", "CLOSED"), ("E0103", "FAILED")], 1, "E0104"),
    ([("E10001", "CLOSED"), ("E0015", "OPEN"), ("E0028", "FAILED")], 1, "E10002"),
    ([("E7", "CLOSED"), ("leg-104", "CLOSED"), ("venue:bx:81", "OPEN")], 1, "E0008"),
    ([("E95551-copy", "OPEN"), ("E03.8", "CLOSED"), ("Ebad", "OPEN"),
      ("E100000000000000000000000", "OPEN"), ("E0000", "CLOSED")], 3, "E0003"),
    ([("replay/5:child", "CLOSED"), ("bot-1281", "CLOSED")], 302, "E0302"),
])
def test_restarts_preserve_execution_keys_and_never_rewind_reservations(
    forven_db: Path, history: list[tuple[str, str]], reservation: int, next_key: str,
) -> None:
    _seed(history, reservation)
    db.init_db()
    db.init_db()
    expected = {key: state for key, state in history}
    for rows in (db.get_recent_trades(), db.get_all_trades(), trading.read_all_trades()["trades"]):
        assert {row["id"]: row["status"] for row in rows} == expected
    assert {row["id"] for row in db.get_open_trades()} == {key for key, state in history if state == "OPEN"}
    with db.get_db_immediate() as conn:
        assert db.next_container_id(conn, "E") == next_key


def test_restart_snapshot_and_rollback_preserve_existing_links(
    forven_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed([("E0095", "CLOSED"), ("E0096", "OPEN")], 108)
    with db.get_db() as conn:
        conn.execute("""INSERT INTO trade_slippage_audit(
            trade_id,strategy,asset,direction,leg,signal_price,fill_price,slippage_bps,abs_slippage_bps,analyzed_at)
            VALUES ('E0095','S00001','COIN0','long','entry',100,101,100,100,'2026-01-01')""")
    old = db.backup_db(tmp_path / "prior.db")
    db.init_db()
    with pytest.raises(RuntimeError, match="abort"):
        with db.get_db_immediate() as conn:
            assert db.next_container_id(conn, "E") == "E0108"
            raise RuntimeError("abort")
    with db.get_db_immediate() as conn:
        assert db.next_container_id(conn, "E") == "E0108"
    new = db.backup_db(tmp_path / "candidate.db")
    for path, next_key in ((old, "E0108"), (new, "E0109")):
        monkeypatch.setattr(db, "FORVEN_DB", path)
        db.init_db()
        [opened] = db.get_open_trades()
        previous = json.loads(opened["signal_data"])["recovered_from_trade_id"]
        assert previous == "E0095"
        assert [row["id"] for row in db.get_all_trades(search=previous)] == [previous]
        with db.get_db_immediate() as conn:
            assert conn.execute("SELECT trade_id FROM trade_slippage_audit").fetchone()[0] == previous
            assert not conn.execute("PRAGMA foreign_key_check").fetchall()
            assert db.next_container_id(conn, "E") == next_key
