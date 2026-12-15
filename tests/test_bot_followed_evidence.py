"""A strategy follower and its historical replay must see the same confirmed ledger."""
from __future__ import annotations

import json
from pathlib import Path

from forven import db
from forven.bot_factory.replay_service import _followed_history


def test_followers_exclude_failed_or_unconfirmed_venue_intents_and_other_bots(forven_db: Path) -> None:
    start = "2026-12-01T00:00:00+00:00"
    end = "2026-12-02T00:00:00+00:00"
    default = {
        "execution_type": "live", "source": "scanner", "strategy_id": "S1",
        "entry_price": 100.0, "fill_entry_price": 100.2, "signal_data": None, "status": "OPEN",
        "opened_at": "2026-12-01T01:00:00Z", "closed_at": None, "direction": "long",
    }
    with db.get_db() as conn:
        def add(coin: str, **extra: object) -> None:
            row = {**default, "id": coin, "asset": coin, **extra}
            conn.execute(
                """INSERT INTO trades(id, strategy, strategy_id, asset, direction, entry_price, fill_entry_price,
                                      size, source, status, execution_type, signal_data, opened_at, closed_at)
                   VALUES (:id, 'strategy', :strategy_id, :asset, :direction, :entry_price, :fill_entry_price,
                           1, :source, :status, :execution_type, :signal_data, :opened_at, :closed_at)""", row,
            )

        add("BTC", signal_data=json.dumps({"entry_finalization_state": "finalized_direct"}))
        add("SOL", execution_type="paper_challenger", direction="short")
        add("LTC", execution_type="paper", fill_entry_price=None)
        add("ETH", status="CLOSED", closed_at="2026-12-01 11:00:00")
        add("ATOM", status="CLOSED", opened_at="2026-12-02T01:00:00+03:00", closed_at="2026-12-02T04:00:00+03:00")
        add("XRP", execution_type="simulation")
        add("BNB", status="FAILED")
        add("MKR", status="CLOSED")
        add("ADA", fill_entry_price=None)
        add("FIL", fill_entry_price=float("inf"))
        add("ETC", strategy_id="OTHER")
        add("XLM", source="bot:123")
        add("APT", source="bot")
        add("UNI", direction="unspecified")
        add("OP", signal_data="invalid")
        add("AVAX", signal_data='{"pending_open_reconcile":true}')
        add("DOGE", signal_data='{"entry_finalization_state":"order_pending"}')
        add("ALGO", signal_data='{"fill_persistence_failed":true}')
        add("TRX", signal_data='{"entry_finalization_state":"reconcile_required"}')

    open_rows = db.get_open_followed_trades("S1")
    assert {r["asset"] for r in open_rows} == {"BTC", "SOL", "LTC"}
    assert all(set(r) == {"asset", "direction", "opened_at"} for r in open_rows)
    history = _followed_history("S1", start, end)
    assert {r["asset"] for r in history} == {"BTC", "SOL", "LTC", "ETH", "ATOM"}
    assert all(set(r) == {"asset", "direction", "opened_at", "closed_at"} for r in history)


def test_test_signals_are_visible_in_history_but_never_followed_or_replayed(forven_db: Path) -> None:
    with db.get_db() as conn:
        for i, signal in enumerate(({}, {"forced_test_signal": True}, {"paper_test_simulation": True})):
            conn.execute(
                """INSERT INTO trades(id,strategy,strategy_id,asset,direction,entry_price,fill_entry_price,
                                      size,source,status,execution_type,signal_data,opened_at)
                   VALUES (?, 'S1', 'S1', ?, 'long', 100, 100, 1, 'scanner', 'OPEN',
                           'paper_challenger', ?, '2026-12-01T01:00:00Z')""",
                (f"T{i}", ("BTC", "SOL", "ETH")[i], json.dumps(signal)),
            )
    assert [row["asset"] for row in db.get_open_followed_trades("S1")] == ["BTC"]
    assert [row["asset"] for row in _followed_history("S1", "2026-12-01", "2026-12-02")] == ["BTC"]
    assert {row["asset"] for row in db.get_all_trades()} == {"BTC", "SOL", "ETH"}
