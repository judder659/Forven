"""Reloading the desk cannot turn an outstanding reservation into a confirmed position."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from forven.api_domains import paper
from forven.db import get_db
from tests.test_live_session_real_balance import _insert_open_live_trade, _insert_strategy, _set_real_account


def _session() -> dict:
    return paper.get_paper_session("compat:strategy:pending-entry")


@pytest.mark.parametrize("signal", [
    {"entry_finalization_state": "order_pending"},
    {"entry_finalization_state": "reconcile_required", "pending_open_reconcile": True},
    {"pending_open_reconcile": True},
    {"fill_persistence_failed": True},
])
def test_reserved_entry_stays_visible_but_cannot_earn_profit_until_confirmed(
    forven_db: Path, signal: dict,
) -> None:
    _set_real_account(
        1500, source="exchange", last_prices={"BTC": 110}, exchange_positions={
            "BTC:long": {"entry_price": 100, "unrealized_pnl": 42, "size": 2, "direction": "long"},
        },
    )
    _insert_strategy("pending-entry", stage="live_graduated")
    _insert_open_live_trade("pending-entry")
    with get_db() as conn:
        conn.execute(
            "UPDATE trades SET fill_entry_price=NULL, signal_data=? WHERE strategy_id='pending-entry'",
            (json.dumps(signal),),
        )
    session = _session()
    assert session["pending_open_reconcile"] and "reconcil" in session["warning"]
    position = session["position"]
    assert position["pending_open_reconcile"] and position["entry_fill_unconfirmed"]
    assert position["warning"] == session["warning"]
    assert position["size"] == 2 and position["unrealized_pnl"] is None and position["unrealized_pnl_pct"] is None
    assert session["net_position"] is None and session["total_pnl"] == 0

    with get_db() as conn:
        conn.execute(
            """UPDATE trades SET fill_entry_price=100,
               signal_data='{"entry_finalization_state":"finalized_reconciled"}'
               WHERE strategy_id='pending-entry'""",
        )
    confirmed = _session()
    assert not confirmed.get("pending_open_reconcile") and not confirmed.get("warning")
    assert confirmed["position"]["unrealized_pnl"] == 42
    assert confirmed["net_position"] is not None


def test_unarmed_stop_warns_without_hiding_a_confirmed_position(forven_db: Path) -> None:
    _set_real_account(1500, source="exchange", last_prices={"BTC": 110})
    _insert_strategy("pending-entry", stage="live_graduated")
    _insert_open_live_trade("pending-entry")
    with get_db() as conn:
        conn.execute(
            """UPDATE trades SET signal_data='{"protective_stop_unarmed":true,"pending_open_reconcile":true}'
               WHERE strategy_id='pending-entry'""",
        )
    session = _session()
    assert session["pending_open_reconcile"] and "stop" in session["warning"].lower()
    assert not session["position"]["entry_fill_unconfirmed"]
    assert session["net_position"] and session["position"]["unrealized_pnl"] == 20
