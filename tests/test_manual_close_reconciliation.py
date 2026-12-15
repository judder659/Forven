"""Only a verified full close can authorize the second leg of a reversal."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

from fastapi import HTTPException
import pytest

from forven import db
from forven.api_domains import paper, paper_control as pc
from forven.exchange import hyperliquid as hl, risk
from tests.test_live_session_real_balance import _insert_strategy, _set_real_account
from tests.test_paper_control import STRATEGY_ID, _get_trade, _insert_live_trade


@pytest.fixture
def close(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    _set_real_account(1000.0, source="exchange", last_prices={"BTC": 105.0})
    _insert_strategy(STRATEGY_ID, stage="live_graduated")
    # The manual control fixture models a position opened 30 minutes ago.
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET created_at=datetime('now','-1 day') WHERE id=?", (STRATEGY_ID,))
    _insert_live_trade("ORIGINAL")
    risk.register("ORIGINAL", "BTC", "long", STRATEGY_ID, 0.01, 100, execution_type="live")
    monkeypatch.setattr(pc, "_live_testnet", lambda: True)
    monkeypatch.setattr(pc, "_fresh_manual_mark", lambda *a, **kw: 105.0)
    monkeypatch.setattr(pc, "_profile_levels_for_trade", lambda *a: {"stop_loss": 107, "take_profit": 100})
    monkeypatch.setattr(pc, "_live_open", Mock(return_value=None))
    monkeypatch.setattr(pc, "_live_vault_for_trade", lambda _: None)
    monkeypatch.setattr(pc.books_mod, "resolve_open_book", lambda side: (None, None))
    monkeypatch.setattr(risk, "can_open", lambda *a, **kw: (True, 0.01, "ok"))
    monkeypatch.setattr("forven.live_netting.active_for", lambda _: False)
    submit = Mock(return_value={"exit_price": 105.0, "filled_size": 1.0, "order_id": "CLOSE"})
    monkeypatch.setattr(hl, "close_position", submit)
    return submit


def _slots() -> int:
    with db.get_db() as conn:
        return conn.execute("SELECT COUNT(*) FROM portfolio_positions WHERE trade_id='ORIGINAL'").fetchone()[0]


@pytest.mark.parametrize("result", [
    {"close_price": 105, "mid": 105, "filled_size": 1},
    {"exit_price": 105, "filled_size": 0}, {"exit_price": 105, "filled_size": 2},
    {"exit_price": 105}, {"exit_price": 105, "filled_size": 0.4}, {}, None,
])
def test_reversal_stops_after_an_unconfirmed_or_partial_close(close: Mock, result: dict | None) -> None:
    close.return_value = result
    before = paper.get_paper_session(STRATEGY_ID)["position"]["position_review"]
    response = pc.flip_position(STRATEGY_ID)
    pc._live_open.assert_not_called()
    close.assert_called_once()
    row = _get_trade("ORIGINAL")
    assert row and row["status"] == "OPEN" and _slots() == 1
    assert json.loads(row["signal_data"])["pending_close_reconcile"]
    for snapshot in (response, paper.get_paper_session(STRATEGY_ID)):
        assert snapshot["pending_close_reconcile"] and "reconcil" in snapshot["warning"]
        assert snapshot["position"]["pending_close_reconcile"]
        assert snapshot["position"]["position_review"] != before
    with pytest.raises(HTTPException, match="reconcil"):
        pc.flip_position(STRATEGY_ID)
    close.assert_called_once()
    pc._live_open.assert_not_called()


@pytest.mark.parametrize("action", ["flip", "reduce", "close"])
def test_ambiguous_close_transport_preserves_the_position_and_reconciliation(close: Mock, action: str) -> None:
    close.side_effect = TimeoutError("untrusted transport details")
    with pytest.raises(HTTPException, match="reconcil") as error:
        if action == "flip":
            pc.flip_position(STRATEGY_ID)
        elif action == "reduce":
            pc.partial_close_paper_position(STRATEGY_ID, pct=25)
        else:
            pc.close_paper_position(STRATEGY_ID)
    assert "untrusted" not in str(error.value.detail)
    pc._live_open.assert_not_called()
    row = _get_trade("ORIGINAL")
    assert row and row["status"] == "OPEN" and row["size"] == 1 and _slots() == 1
    assert json.loads(row["signal_data"])["pending_close_reconcile"]
    assert paper.get_paper_session(STRATEGY_ID)["pending_close_reconcile"]


def test_partial_execution_of_a_full_close_preserves_realized_pnl(close: Mock) -> None:
    close.return_value = {"exit_price": 105, "filled_size": 0.4, "order_id": "CLOSE"}
    response = pc.close_paper_position(STRATEGY_ID)
    assert response["pending_close_reconcile"] and _slots() == 1
    with db.get_db() as conn:
        [child] = conn.execute("SELECT * FROM trades WHERE status='CLOSED'").fetchall()
    assert child["size"] == pytest.approx(0.4) and child["pnl_usd"] == pytest.approx(2.0)
    assert child["fill_exit_price"] == 105 and child["fill_entry_price"] == 100
    assert json.loads(child["signal_data"])["partial_of"] == "ORIGINAL"
    parent = _get_trade("ORIGINAL")
    assert parent and parent["size"] == pytest.approx(0.6)
    assert json.loads(parent["signal_data"])["partial_closes"][0]["child_id"] == child["id"]


def test_proven_full_close_can_still_reverse(close: Mock) -> None:
    pc.flip_position(STRATEGY_ID)
    close.assert_called_once()
    pc._live_open.assert_called_once()
    assert _get_trade("ORIGINAL")["status"] == "CLOSED" and _slots() == 0


def test_pending_entry_prevents_flip_but_never_blocks_a_protective_close(close: Mock) -> None:
    with db.get_db() as conn:
        conn.execute("""UPDATE trades SET signal_data='{"pending_open_reconcile":true}' WHERE id='ORIGINAL'""")
    with pytest.raises(HTTPException, match="reconcil"):
        pc.flip_position(STRATEGY_ID)
    close.assert_not_called()
    pc._live_open.assert_not_called()
    pc.close_paper_position(STRATEGY_ID)
    close.assert_called_once()
    assert _get_trade("ORIGINAL")["status"] == "CLOSED"


@pytest.mark.parametrize("action", ["close", "reduce"])
def test_pending_exit_cannot_be_submitted_twice(close: Mock, action: str) -> None:
    close.return_value = {"order_id": "UNKNOWN", "mid": 105}
    snapshot = pc.close_paper_position(STRATEGY_ID)
    assert snapshot["pending_close_reconcile"]
    with pytest.raises(HTTPException, match="reconcil") as err:
        if action == "close":
            pc.close_paper_position(STRATEGY_ID)
        else:
            pc.partial_close_paper_position(STRATEGY_ID, pct=50)
    assert err.value.status_code == 409
    close.assert_called_once()
    assert _slots() == 1
    assert _get_trade("ORIGINAL")["status"] == "OPEN"


@pytest.mark.parametrize("filled", [0.15, 0.5])
def test_partial_close_tells_the_desk_how_much_actually_filled(close: Mock, filled: float) -> None:
    close.return_value = {"exit_price": 105, "filled_size": filled, "order_id": "REDUCE"}
    reply = pc.partial_close_paper_position(STRATEGY_ID, pct=50)
    assert reply["closed_size"] == filled
    assert reply["requested_close_size"] == 0.5
    assert reply["position"]["size"] == pytest.approx(1.0 - filled)
    if filled < 0.5:
        assert "0.15" in reply["warning"] and "0.5" in reply["warning"]
    else:
        assert not reply.get("warning")
    close.assert_called_once()
