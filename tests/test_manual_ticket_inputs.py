"""Malformed order fields can never submit a trade or clear existing protection."""
from __future__ import annotations

from unittest.mock import Mock

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from forven.api_domains import paper_control as pc
from forven.api_models import PaperAdjustLevelBody, PaperOpenPositionBody, PaperPartialCloseBody
from tests import test_manual_entry_reservation as manual

order = manual.order


@pytest.mark.parametrize("model,field", [
    (PaperOpenPositionBody, "size"), (PaperOpenPositionBody, "risk_pct"), (PaperOpenPositionBody, "leverage"),
    (PaperOpenPositionBody, "stop_loss_price"), (PaperOpenPositionBody, "take_profit_price"),
    (PaperPartialCloseBody, "qty"), (PaperPartialCloseBody, "pct"), (PaperAdjustLevelBody, "price"),
])
@pytest.mark.parametrize("bad", [True, False, float("nan"), float("inf"), -float("inf"), 0])
def test_manual_ticket_models_require_positive_finite_numbers(model: type, field: str, bad: object) -> None:
    fields = {"direction": "long"} if model is PaperOpenPositionBody else {}
    with pytest.raises(ValidationError):
        model(**{**fields, field: bad})
    assert getattr(model(**{**fields, field: 1}), field) == 1


def test_clear_level_requires_an_explicit_null() -> None:
    with pytest.raises(ValidationError):
        PaperAdjustLevelBody()
    assert PaperAdjustLevelBody(price=None).price is None


@pytest.mark.parametrize("price", [True, float("inf"), float("nan"), "", "misspelled"])
def test_malformed_protection_edit_cannot_clear_or_replace_the_existing_stop(
    monkeypatch: pytest.MonkeyPatch, price: object,
) -> None:
    trade = {"id": "T-1", "direction": "long", "execution_type": "live", "signal_data": {
        "exchange_stop_order_id": "STOP", "stop_loss_price": 90,
    }}
    monkeypatch.setattr(pc, "_live_vault_for_trade", lambda _: None)
    monkeypatch.setattr(pc, "_paper_mid", lambda *a: 100)
    monkeypatch.setattr(pc, "_cancel_live_order", Mock(return_value=True))
    monkeypatch.setattr(pc, "_place_live_protective", Mock(return_value="NEW"))
    monkeypatch.setattr(pc, "_update_open_trade_signal_data", Mock())
    monkeypatch.setattr(pc, "_refresh", Mock(return_value={}))
    with pytest.raises(HTTPException, match="positive"):
        pc._adjust_protective("S-1", {}, trade, "stop_loss", price)
    pc._cancel_live_order.assert_not_called()
    pc._place_live_protective.assert_not_called()
    pc._update_open_trade_signal_data.assert_not_called()


@pytest.mark.parametrize("payload", [
    {"direction": "unknown"}, {"size": True}, {"risk_pct": True}, {"leverage": float("nan")},
    {"stop_loss_price": True}, {"take_profit_price": float("inf")}, {"risk_pct": 150},
])
def test_domain_order_rejects_malformed_ticket_before_market_order(order: Mock, payload: dict) -> None:
    with pytest.raises(HTTPException) as error:
        manual._open(**payload)
    assert error.value.status_code == 400
    order.assert_not_called()


@pytest.mark.parametrize("bad", [True, float("inf"), float("nan"), 0, -1])
def test_invalid_close_quantity_cannot_trigger_full_close(bad: object) -> None:
    with pytest.raises(HTTPException):
        pc._resolve_close_qty(bad, None, 0.5)
    with pytest.raises(HTTPException):
        pc._resolve_close_qty(None, bad, 0.5)
    assert pc._resolve_close_qty(None, 100, 0.5) == 0.5
