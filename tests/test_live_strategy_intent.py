"""Uncertain strategy orders keep their slots until exchange reconciliation."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from forven import db, scanner
from forven.exchange import books, hyperliquid as hl, risk
from forven.strategies.paper_reconcile import ReconcileAction
from tests.test_engine_audit_phase1 import _patch_hl
from tests.test_sizing_handoff import _live_capture


@pytest.fixture()
def venue(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    direct = scanner._execute_direct
    _live_capture(monkeypatch, equity=1000)
    monkeypatch.setattr(scanner, "_execute_direct", direct)
    monkeypatch.setattr(scanner, "register", risk.register)
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: True)
    monkeypatch.setattr(scanner, "_resolve_trade_vault_address", lambda *a, **k: None)
    monkeypatch.setattr(scanner, "log_activity", Mock())
    monkeypatch.setattr("forven.live_netting.active_for", lambda _: False)
    monkeypatch.setattr(risk, "is_trading_allowed", lambda: (True, "ok"))
    monkeypatch.setattr(hl, "set_leverage", Mock(return_value={"status": "ok"}))
    monkeypatch.setattr("forven.notifications.emit_notification", Mock())
    monkeypatch.setattr("forven.brain.handoff_execution_failure_to_developer", Mock())
    exchange = Mock()
    _patch_hl(monkeypatch, hl, exchange)
    # Stub network delivery only. The real adapter classifies the response
    # and the scanner writes the resulting fill state to SQLite.
    monkeypatch.setattr(hl, "_submit", lambda _name, _breaker, fn, *a, **kw: fn(*a, **kw))
    exchange.bulk_orders.return_value = {"status": "ok", "response": {"data": {"statuses": [
        {"filled": {"avgPx": "101.0", "totalSz": "0.4", "oid": 42}}, {"resting": {"oid": 43}},
    ]}}}
    return exchange


def _open() -> str:
    action = ReconcileAction("open", "long", "t", position={
        "entry_price": 100.0, "size_fraction": 0.1, "stop_price": 95.0,
    })
    return scanner._kernel_open_live_trade("SIZE", {"asset": "BTC"}, action, sizing_equity=1000, leverage=1)


def _record() -> tuple[dict, dict, int]:
    with db.get_db() as conn:
        [row] = conn.execute("SELECT * FROM trades WHERE strategy_id='SIZE'").fetchall()
        count = conn.execute("SELECT COUNT(*) FROM portfolio_positions WHERE trade_id=?", (row["id"],)).fetchone()[0]
    return dict(row), json.loads(row["signal_data"]), count


def test_registration_failure_never_reaches_the_venue(venue: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scanner, "register", Mock(side_effect=RuntimeError("busy")))
    message = _open()
    venue.bulk_orders.assert_not_called()
    row, _, slots = _record()
    assert row["status"] == "FAILED" and slots == 0 and "risk" in message.lower()


def test_unavailable_routing_must_not_fall_back_to_the_master_wallet(
    venue: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(books, "books_enabled", Mock(side_effect=OSError))
    message = _open()
    venue.bulk_orders.assert_not_called()
    assert "BLOCKED" in message and "routing" in message.lower()


def test_margin_refusal_from_real_adapter_is_definitive(venue: Mock) -> None:
    venue.bulk_orders.return_value = {"status": "ok", "response": {"data": {"statuses": [
        {"error": "Insufficient margin to place order. asset=0"},
    ]}}}
    message = _open()
    venue.bulk_orders.assert_called_once()
    row, _, slots = _record()
    assert row["status"] == "FAILED" and slots == 0 and row["fill_entry_price"] is None
    assert "FAILED" in message and "HyperLiquid refused the order: Insufficient margin" in message


@pytest.mark.parametrize("outcome", [
    "timeout", "unknown", "ambiguous_rejection", "missing_id", "unknown_price", "missing_qty",
    "mid_only", "native_missing_qty", "oversized", "boolean", "empty",
])
def test_unconfirmed_entries_cannot_be_announced_as_filled_or_retried(
    venue: Mock, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    if outcome == "timeout":
        venue.bulk_orders.side_effect = TimeoutError("HyperLiquid refused the order: or disconnected")
    elif outcome == "ambiguous_rejection":
        venue.bulk_orders.side_effect = RuntimeError("margin rejected")
    elif outcome == "unknown":
        venue.bulk_orders.side_effect = RuntimeError("unexpected response after submission")
    elif outcome == "missing_id":
        venue.bulk_orders.return_value = {"status": "ok", "response": {"data": {"statuses": [{}]}}}
    elif outcome in ("native_missing_qty", "oversized", "boolean"):
        fill = venue.bulk_orders.return_value["response"]["data"]["statuses"][0]["filled"]
        if outcome == "native_missing_qty":
            del fill["totalSz"]
        elif outcome == "oversized":
            fill["totalSz"] = "1.01"
        else:
            fill["avgPx"] = True
    elif outcome == "empty":
        monkeypatch.setattr(hl, "market_order", Mock(return_value=None))
    elif outcome == "unknown_price":
        venue.bulk_orders.return_value = {"status": "ok", "response": {"data": {"statuses": [
            {"resting": {"oid": 42}}, {"resting": {"oid": 43}},
        ]}}}
    else:
        receipt = {"entry_price": 101} if outcome == "missing_qty" else {"mid": 101, "filled_size": 1}
        monkeypatch.setattr(hl, "market_order", Mock(return_value=receipt))

    message = _open()
    row, state, slots = _record()
    assert row["status"] == "OPEN" and row["fill_entry_price"] is None and slots == 1
    assert state["entry_finalization_state"] == "reconcile_required" and state["pending_open_reconcile"]
    assert "pending" in message.lower() and "reconcil" in message.lower()
    assert not _open()  # the OPEN row prevents a duplicate on the next scan
    if outcome in ("mid_only", "missing_qty", "empty"):
        hl.market_order.assert_called_once()
    else:
        venue.bulk_orders.assert_called_once()


def test_live_kernel_reports_only_the_confirmed_partial_size(venue: Mock) -> None:
    message = _open()
    row, state, slots = _record()
    assert state["entry_finalization_state"] == "finalized_direct" and not state.get("pending_open_reconcile")
    assert (row["fill_entry_price"], row["size"], slots) == (101.0, 0.4, 1)
    assert "x0.4" in message


@pytest.mark.parametrize("outcome", ["timeout", "rejected", "register_failed", "partial"])
def test_legacy_scanner_confirms_the_same_live_receipt(
    venue: Mock, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    monkeypatch.setattr(scanner, "_paper_test_mode_enabled", lambda: False)
    monkeypatch.setattr(scanner, "_paper_stage_local_execution_only_enabled", lambda: False)
    monkeypatch.setattr(scanner, "can_open", lambda **kwargs: (True, 0.01, "ok"))
    monkeypatch.setattr(scanner, "calculate_position_size", lambda **kwargs: (1, {"method": "fixed"}))
    monkeypatch.setattr(scanner, "_remember_entry_signal", Mock())
    venue.bulk_orders.return_value["response"]["data"]["statuses"].append({"resting": {"oid": 44}})
    if outcome == "timeout":
        venue.bulk_orders.side_effect = TimeoutError("reply lost")
    elif outcome == "rejected":
        venue.bulk_orders.return_value = {"status": "ok", "response": {"data": {"statuses": [
            {"error": "Insufficient margin to place order. asset=0"},
        ]}}}
    elif outcome == "register_failed":
        monkeypatch.setattr(scanner, "register", Mock(side_effect=RuntimeError("busy")))
    diagnostics: dict = {}
    actions = scanner.manage_positions(
        "SIZE",
        {"asset": "BTC", "stage": "live_graduated", "params": {
            "risk_pct": 0.01, "leverage": 1.0, "stop_loss_pct": 2.0, "take_profit_pct": 4.0,
        }},
        {"price": 100, "entry_signal": True, "exit_signal": False},
        account_equity=1000.0, diagnostics=diagnostics,
    )
    row, state, slots = _record()
    assert row["execution_type"] == "live"
    assert venue.bulk_orders.call_count == int(outcome != "register_failed")
    decision = diagnostics["SIZE"]["execution_decision"]
    if outcome == "partial":
        assert row["fill_entry_price"] == 101 and row["size"] == 0.4 and slots == 1
        assert decision == "opened" and "$101" in actions[0]
    elif outcome == "timeout":
        assert state["pending_open_reconcile"] and row["status"] == "OPEN" and slots == 1
        assert decision == "pending_open_reconcile"
    else:
        assert not state.get("pending_open_reconcile") and row["status"] == "FAILED" and slots == 0
        assert decision == "blocked"


@pytest.mark.parametrize(("field", "value"), [
    ("size", float("nan")), ("size", True), ("price", float("inf")), ("price", 0.0),
    ("leverage", float("nan")), ("leverage", True), ("stop_loss", float("nan")),
    ("stop_loss", -1), ("direction", "neutral"), ("take_profit", float("inf")),
])
def test_preflight_rejects_invalid_numeric_inputs_before_contacting_the_venue(
    venue: Mock, field: str, value: object,
) -> None:
    order = {
        "action": "open", "trade_id": "T-invalid", "strat_id": "SIZE", "asset": "BTC",
        "direction": "long", "price": 100, "size": 1, "leverage": 1, "stop_loss": 95,
    }
    with pytest.raises(scanner.LiveOpenRefused, match=field):
        scanner._execute_direct(**{**order, field: value})
    hl.set_leverage.assert_not_called()
    venue.bulk_orders.assert_not_called()
