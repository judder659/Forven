"""A queued intent must never become a second live entry on retry or after a crash."""
from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from forven import db, scanner
from forven.api_domains import trading
from forven.exchange import risk
from tests import test_live_strategy_intent as live

venue = live.venue
_record = live._record


@pytest.fixture
def intent(venue: Mock, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setattr(scanner, "is_trading_allowed", lambda: (True, "ok"))
    monkeypatch.setattr(scanner, "can_open", risk.can_open)
    monkeypatch.setattr(scanner, "_get_account_equity", lambda: 1000.0)
    monkeypatch.setattr(scanner, "calculate_position_size", lambda **kwargs: (1.0, {"method": "fixed"}))
    trade_id = scanner._open_trade_db("SIZE", "BTC", "long", 100.0, 1.0, 0.01, 1, {}, execution_type="live")
    risk.register(trade_id, "BTC", "long", "SIZE", 0.01, 100, execution_type="live")
    return {
        "action": "open", "strategy_id": "SIZE", "asset": "BTC", "size": 1, "side": "buy",
        "price": 100, "stop_loss": 95, "trade_id": trade_id,
    }


@pytest.mark.parametrize("signal", [
    {"entry_finalization_state": "order_pending"},
    {"entry_finalization_state": "reconcile_required"},
    {"fill_persistence_failed": True},
])
def test_crash_before_pending_flag_cannot_retire_a_reserved_entry(intent: dict, signal: dict) -> None:
    with db.get_db() as conn:
        conn.execute(
            "UPDATE trades SET opened_at = '2020-01-01', signal_data = ? WHERE id = ?",
            (json.dumps(signal), intent["trade_id"]),
        )
    rows = trading.read_open_trades(verify_exchange=False, stale_grace_seconds=0)
    row, _, slots = _record()
    assert row["status"] == "OPEN" and slots == 1 and [r["id"] for r in rows] == [row["id"]]
    assert trading._resolve_open_trade_exchange_verification_mode(None, [row], {})


@pytest.mark.parametrize("change", [
    {"strategy_id": "WRONG"}, {"asset": "ETH"}, {"side": "sell"}, {"side": "unexpected"},
    {"price": float("nan")}, {"price": True}, {"size": False}, {"size": True},
    {"size": float("nan")}, {"stop_loss": True}, {"leverage": float("inf")},
])
def test_invalid_intent_cannot_claim_or_release_an_existing_reservation(
    intent: dict, venue: Mock, change: dict,
) -> None:
    with pytest.raises(ValueError):
        scanner.execute_trade_intent({**intent, **change})
    venue.bulk_orders.assert_not_called()
    row, state, slots = _record()
    assert row["status"] == "OPEN" and slots == 1 and not state.get("entry_finalization_state")


@pytest.mark.parametrize("prior", ["pending", "closed", "filled", "moved", "unregistered", "paper", "owner"])
def test_only_an_unclaimed_matching_live_trade_can_be_submitted(intent: dict, venue: Mock, prior: str) -> None:
    statements = {
        "pending": """UPDATE trades SET signal_data='{"entry_finalization_state": "order_pending"}'""",
        "closed": "UPDATE trades SET status='CLOSED'",
        "filled": "UPDATE trades SET fill_entry_price=100",
        "moved": "UPDATE trades SET size=0.5",
        "unregistered": "DELETE FROM portfolio_positions",
        "paper": "UPDATE trades SET execution_type='paper'",
        "owner": "UPDATE portfolio_positions SET direction='short'",
    }
    with db.get_db() as conn:
        conn.execute(statements[prior])
    before = _record()
    with pytest.raises(ValueError):
        scanner.execute_trade_intent(intent)
    venue.bulk_orders.assert_not_called()
    assert _record() == before


def test_timeout_leaves_a_retry_blocked_and_risk_reserved(intent: dict, venue: Mock) -> None:
    venue.bulk_orders.side_effect = TimeoutError("acknowledgement lost")
    result = scanner.execute_trade_intent(intent)
    assert result["ok"] is False and result["pending_open_reconcile"] and "reconcil" in str(result["error"])
    with pytest.raises(ValueError, match="pending|submitted"):
        scanner.execute_trade_intent(intent)
    venue.bulk_orders.assert_called_once()
    row, state, slots = _record()
    assert row["status"] == "OPEN" and slots == 1 and state["pending_open_reconcile"]


def test_reentrant_delivery_cannot_submit_twice(intent: dict, venue: Mock) -> None:
    def submit(*args: object, **kwargs: object) -> dict:
        venue.bulk_orders.side_effect = None
        with pytest.raises(ValueError, match="pending|submitted"):
            scanner.execute_trade_intent(intent)
        return venue.bulk_orders.return_value

    venue.bulk_orders.side_effect = submit
    result = scanner.execute_trade_intent(intent)
    assert result["ok"] and result["price"] == 101 and result["size"] == 0.4
    venue.bulk_orders.assert_called_once()
    row, state, slots = _record()
    assert row["fill_entry_price"] == 101 and row["size"] == 0.4 and slots == 1
    assert state["entry_finalization_state"] == "finalized_direct"
