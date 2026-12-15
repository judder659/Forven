"""A manual live order must be recoverable before any venue submission."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

from fastapi import HTTPException
import pytest

from forven import db, scanner
from forven.api_domains import paper_control as pc
from forven.exchange import hyperliquid as hl, risk
from tests.test_paper_control import STRATEGY_ID, _insert_paper_strategy


@pytest.fixture
def order(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    _insert_paper_strategy()
    monkeypatch.setattr(pc, "_session_is_live", lambda _: True)
    monkeypatch.setattr(pc, "_live_testnet", lambda: True)
    monkeypatch.setattr(pc, "_fresh_manual_mark", lambda *a, **kw: 100.0)
    monkeypatch.setattr(pc, "_refresh", lambda _: {"id": STRATEGY_ID})
    monkeypatch.setattr(risk, "can_open", lambda *a, **kw: (True, 0.01, "ok"))
    monkeypatch.setattr(risk, "is_trading_allowed", lambda: (True, "ok"))
    monkeypatch.setattr("forven.live_netting.active_for", lambda _: False)
    monkeypatch.setattr(hl, "set_leverage", Mock(return_value={"status": "ok"}))
    monkeypatch.setattr("forven.notifications.emit_notification", Mock())
    monkeypatch.setattr(hl, "place_protective_stop", Mock(return_value={"error": "rejected"}))
    submit = Mock(return_value={
        "entry_order_id": "ORDER", "entry_price": 101.0, "filled_size": 0.4, "stop_order_id": "STOP",
    })
    monkeypatch.setattr(hl, "market_order", submit)
    return submit


def _open(**changes: object) -> dict:
    return pc.open_manual_position(STRATEGY_ID, **{
        "direction": "long", "size": 1.0, "stop_loss_price": 95, "idempotency_key": "test-idem", **changes,
    })


def _record() -> tuple[dict, dict, list[dict]]:
    with db.get_db() as conn:
        [row] = conn.execute("SELECT * FROM trades WHERE strategy_id=?", (STRATEGY_ID,)).fetchall()
        slots = conn.execute("SELECT * FROM portfolio_positions WHERE trade_id=?", (row["id"],)).fetchall()
    return dict(row), json.loads(row["signal_data"]), list(map(dict, slots))


def test_intent_and_risk_are_durable_before_submission(order: Mock) -> None:
    def submit(*args: object, **kwargs: object) -> dict:
        row, state, slots = _record()
        assert row["status"] == "OPEN" and row["fill_entry_price"] is None and row["entry_price"] == 100
        assert state["entry_finalization_state"] == "order_pending"
        assert state["manual_open_idempotency_key"] == "test-idem" and state["stop_loss_price"] == 95
        assert slots[0]["risk_pct"] == row["risk_pct"] == pytest.approx(0.01)
        return order.return_value

    order.side_effect = submit
    result = _open()
    assert not result.get("pending_open_reconcile")
    row, state, slots = _record()
    assert state["entry_finalization_state"] == "finalized_direct" and state["entry_exchange_order_id"] == "ORDER"
    assert state["exchange_stop_order_id"] == "STOP"
    assert (row["fill_entry_price"], row["size"], row["signal_entry_price"]) == (101.0, 0.4, 100.0)
    assert slots[0]["entry_price"] == 101.0
    assert row["entry_slippage_bps"] == pytest.approx(100.0)


@pytest.mark.parametrize("failure", ["db", "risk", "halt"])
def test_pre_submission_failure_never_places_an_order(
    order: Mock, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    recovery = Mock()
    monkeypatch.setattr(pc, "_recover_unpersisted_manual_entry", recovery)
    if failure == "db":
        monkeypatch.setattr(pc, "_open_trade_db_safe", Mock(side_effect=HTTPException(502, "database locked")))
    elif failure == "risk":
        monkeypatch.setattr(risk, "register", Mock(side_effect=RuntimeError("database locked")))
    else:
        monkeypatch.setattr(risk, "is_trading_allowed", Mock(side_effect=[(True, "ok"), (False, "Emergency pause")]))
    with pytest.raises(HTTPException):
        _open()
    order.assert_not_called()
    recovery.assert_not_called()
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM trades WHERE status='OPEN'").fetchone()
        assert not conn.execute("SELECT 1 FROM portfolio_positions").fetchone()


@pytest.mark.parametrize("failure", [
    TimeoutError("reply lost"), RuntimeError("margin rejected"), RuntimeError("missing order ID"),
    {"error": "reply unavailable"}, None,
])
def test_transport_uncertainty_cannot_lose_a_live_order_or_retry(
    order: Mock, failure: Exception | dict | None,
) -> None:
    if isinstance(failure, Exception):
        order.side_effect = failure
    else:
        order.return_value = failure
    with pytest.raises(HTTPException, match="reconcil"):
        _open()
    row, state, slots = _record()
    assert state["pending_open_reconcile"] and state["entry_finalization_state"] == "reconcile_required"
    assert row["fill_entry_price"] is None and len(slots) == 1
    with pytest.raises(HTTPException):
        _open()
    order.assert_called_once()


@pytest.mark.parametrize("receipt", [
    {"entry_price": 100.5}, {"filled_size": 0.6}, {"filled_size": True, "entry_price": 100.5},
    {"entry_price": 105, "filled_size": 1.1}, {"fill_price_unknown": True, "entry_price": 103},
    {"entry_price": 101, "filled_size": 1, "response": {"data": {"statuses": [
        {"filled": {"oid": "ORDER", "avgPx": "101"}},
    ]}}},
])
def test_unconfirmed_receipt_does_not_create_a_fill(order: Mock, receipt: dict) -> None:
    order.return_value = {"entry_order_id": "ORDER", **receipt}
    result = _open()
    row, state, slots = _record()
    assert row["fill_entry_price"] is None and row["entry_price"] == 100 and row["size"] == 1
    assert state["pending_open_reconcile"] and state["entry_exchange_order_id"] == "ORDER" and len(slots) == 1
    assert result["pending_open_reconcile"] and "reconcil" in result["warning"]


def test_definitive_rejection_clears_the_unfilled_reservation(order: Mock) -> None:
    order.side_effect = RuntimeError("HyperLiquid refused the order: Insufficient margin")
    with pytest.raises(HTTPException, match="Insufficient margin"):
        _open()
    row, _, slots = _record()
    assert row["status"] == "FAILED" and row["fill_entry_price"] is None and not slots


def test_receipt_persistence_failure_pauses_and_keeps_the_reservation(order: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    pause = Mock()
    monkeypatch.setattr(scanner, "_pause_after_live_fill_persistence_failure", pause)
    monkeypatch.setattr(scanner, "_persist_live_entry_fill", Mock(return_value=False))
    result = _open()
    row, state, slots = _record()
    pause.assert_called_once()
    assert row["status"] == "OPEN" and slots and state["entry_exchange_order_id"] == "ORDER"
    assert state["pending_open_reconcile"] and state["fill_persistence_failed"]
    assert result["pending_open_reconcile"] and "reconcil" in result["warning"]
