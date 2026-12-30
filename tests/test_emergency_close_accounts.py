"""Only the originating wallet may settle a trade during an emergency close."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import Mock, call

from eth_account import Account
from hyperliquid.utils.signing import order_request_to_order_wire, order_wires_to_order_action, sign_l1_action
import pytest

from forven import db
from forven.exchange import books, hyperliquid as hl, risk
from forven.exchange.entry_guard import account_tag
from tests.test_engine_audit_phase1 import _patch_hl

VAULT = "0x" + "b2" * 20
MASTER_WALLET = (True, account_tag("master"))
BOOK_WALLET = (True, account_tag(VAULT))


@pytest.fixture(autouse=True)
def _recording_wallet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hl, "_configured_main_wallet", lambda: "master")


def _insert(key: str, book: str | None, *, direction: str = "long", kind: str = "live") -> None:
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO trades(id, strategy, strategy_id, asset, direction, status, execution_type, book,
               size, entry_price, signal_data, opened_at)
               VALUES (?, ?, ?, 'BTC', ?, 'OPEN', ?, ?, 1, 100, '{}', datetime('now'))""",
            (key, key, key, direction, kind, book),
        )


def _state() -> dict[str, tuple]:
    with db.get_db() as conn:
        return {
            row["id"]: (row["status"], row["exit_price"],
                        json.loads(row["signal_data"]).get("pending_close_reconcile", False))
            for row in conn.execute("SELECT * FROM trades")
        }


def _positions(size: float = 1.0) -> dict:
    return {"positions": [{"position": {"coin": "BTC", "szi": str(size)}}]}


def _receipt(price: float, size: float = 1.0) -> dict:
    return {"status": "ok", "exit_price": price, "filled_size": size, "requested_size": size}


@pytest.fixture
def two_wallets(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    db.kv_set("forven:settings", {"hyperliquid_named_wallets": {"alpha": VAULT}})
    assert books.active_book_addresses() == [("main", None), ("alpha", VAULT)]
    _insert("master", None)
    _insert("bot", "alpha")
    _insert("paper", None, kind="paper")
    monkeypatch.setattr(hl, "get_positions", lambda **kwargs: _positions())
    monkeypatch.setattr(risk.time, "sleep", lambda *_: None)
    monkeypatch.setattr(risk, "_live_netting_on", lambda: False)
    release = Mock()
    monkeypatch.setattr(risk, "release", release)
    return release


def test_failure_in_one_wallet_cannot_be_settled_by_another(
    two_wallets: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    submit = Mock(side_effect=[_receipt(101), *[{"error": "rejected", "ioc_rejected": True}] * 3])
    monkeypatch.setattr(hl, "close_position", submit)
    results = risk.close_all_positions()
    assert submit.call_args_list == [
        call("BTC", 1.0, "sell", expected_wallet=MASTER_WALLET, slippage_bps=300.0),
        *[call("BTC", 1.0, "sell", expected_wallet=BOOK_WALLET, slippage_bps=tier, vault_address=VAULT) for tier in (300, 600, 1000)],
    ]
    assert _state() == {
        "master": ("CLOSED", 101.0, False), "bot": ("OPEN", None, True), "paper": ("OPEN", None, False),
    }
    two_wallets.assert_called_once_with("master")
    assert results[0]["strategy_ids"] == ["master"]
    assert results[1]["strategy_ids"] == ["bot"]
    assert results[1]["pending_trade_ids"] == ["bot"]


@pytest.mark.parametrize("fault", [TimeoutError("secret"), None, {}, {"positions": None}, {"positions": [None]}])
def test_unreadable_account_is_reported_and_keeps_its_exposure(
    two_wallets: Mock, monkeypatch: pytest.MonkeyPatch, fault: Any,
) -> None:
    monkeypatch.setattr(hl, "get_positions", Mock(side_effect=[_positions(), fault]))
    submit = Mock(return_value=_receipt(103))
    monkeypatch.setattr(hl, "close_position", submit)
    results = risk.close_all_positions()
    assert _state()["bot"] == ("OPEN", None, False)
    assert _state()["master"] == ("CLOSED", 103, False)
    two_wallets.assert_called_once_with("master")
    submit.assert_called_once_with("BTC", 1.0, "sell", expected_wallet=MASTER_WALLET, slippage_bps=300.0)
    assert len([row for row in results if row.get("error") and row.get("close_pending")]) == 1
    assert "secret" not in str(results)


def test_failed_position_read_must_not_interrupt_remaining_wallets(
    two_wallets: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hl, "get_positions", Mock(side_effect=[{"positions": [{"position": {"szi": "bad"}}]}, _positions()]))
    submit = Mock(return_value=_receipt(110))
    monkeypatch.setattr(hl, "close_position", submit)
    results = risk.close_all_positions()
    submit.assert_called_once_with("BTC", 1.0, "sell", expected_wallet=BOOK_WALLET, slippage_bps=300.0, vault_address=VAULT)
    assert any(row.get("close_pending") for row in results)
    assert _state()["master"] == ("OPEN", None, False)
    assert _state()["bot"] == ("CLOSED", 110, False)


def test_close_cannot_capture_a_newer_trade_or_an_unmapped_book(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert("original", "main")
    _insert("unknown", "oldwallet")
    monkeypatch.setattr(hl, "get_positions", lambda **_: _positions())
    monkeypatch.setattr(risk, "_live_netting_on", lambda: False)

    def settle(*args: Any, **kwargs: Any) -> dict:
        _insert("later", "main")
        return _receipt(110)

    monkeypatch.setattr(hl, "close_position", settle)
    risk.close_all_positions()
    assert _state() == {
        "original": ("CLOSED", 110, False), "later": ("OPEN", None, False), "unknown": ("OPEN", None, False),
    }


def test_partial_fill_prices_are_weighted_for_the_correct_book(
    two_wallets: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hl, "get_positions", Mock(side_effect=[_positions(), {"positions": []}]))
    submit = Mock(side_effect=[_receipt(110, 0.25), _receipt(100, 0.75)])
    monkeypatch.setattr(hl, "close_position", submit)
    risk.close_all_positions()
    assert submit.call_args_list == [
        call("BTC", 1.0, "sell", expected_wallet=MASTER_WALLET, slippage_bps=300.0),
        call("BTC", 0.75, "sell", expected_wallet=MASTER_WALLET, slippage_bps=600.0),
    ]
    assert _state()["master"] == ("CLOSED", 102.5, False)
    assert _state()["bot"] == ("OPEN", None, False)


@pytest.mark.parametrize("snapshot_size", [0.4, -1])
def test_unmatched_exposure_stays_for_reconciliation(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, snapshot_size: float,
) -> None:
    _insert("different", "main")
    monkeypatch.setattr(hl, "get_positions", lambda **_: _positions(snapshot_size))
    submit = Mock(return_value=_receipt(104, abs(snapshot_size)))
    monkeypatch.setattr(hl, "close_position", submit)
    monkeypatch.setattr(risk, "_live_netting_on", lambda: False)
    results = risk.close_all_positions()
    submit.assert_called_once_with(
        "BTC", abs(snapshot_size), "buy" if snapshot_size < 0 else "sell", expected_wallet=MASTER_WALLET, slippage_bps=300.0,
    )
    assert _state()["different"] == ("OPEN", None, True)
    assert results[0]["close_pending"] and results[0]["error"]


def test_flat_read_is_not_a_basis_to_close_unmatched_netting_rows(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import live_netting

    _insert("nonzero", "main")
    monkeypatch.setattr(live_netting, "enabled", lambda: True)
    monkeypatch.setattr(live_netting, "exchange_positions", lambda: {})
    monkeypatch.setattr(live_netting, "refresh_disaster_stop", lambda *_: None)
    assert live_netting.close_offset_rows_after_flatten({"BTC": 103}) == []
    assert _state()["nonzero"] == ("OPEN", None, False)


def test_malformed_price_is_not_booked_even_when_the_quantity_filled(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert("bad", "main")
    monkeypatch.setattr(hl, "get_positions", lambda **_: _positions())
    submit = Mock(return_value={"filled_size": 1, "exit_price": True, "mid": 100})
    monkeypatch.setattr(hl, "close_position", submit)
    monkeypatch.setattr(risk, "_live_netting_on", lambda: False)
    results = risk.close_all_positions()
    submit.assert_called_once()
    assert _state()["bad"] == ("OPEN", None, True)
    assert results[0]["close_pending"] and results[0]["error"]


def test_ledger_failure_does_not_disarm_the_emergency_exit(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(risk, "get_db", Mock(side_effect=sqlite3.OperationalError("unreadable")))
    monkeypatch.setattr(risk, "_live_netting_on", lambda: False)
    monkeypatch.setattr(hl, "get_positions", lambda **_: _positions())
    submit = Mock(return_value=_receipt(100))
    monkeypatch.setattr(hl, "close_position", submit)
    results = risk.close_all_positions()
    submit.assert_called_once_with("BTC", 1.0, "sell", expected_wallet=MASTER_WALLET, slippage_bps=300.0)
    assert any(row.get("error") and row.get("close_pending") for row in results)


def test_failed_pending_marker_cannot_interrupt_remaining_exits(
    two_wallets: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def marker(trade_id: str, **kwargs: Any) -> dict:
        if trade_id == "master":
            raise sqlite3.OperationalError("locked")
        return {"updated": True}

    monkeypatch.setattr(risk, "mark_trade_pending_close_reconcile", marker)
    submit = Mock(side_effect=[*[{"error": "rejected", "ioc_rejected": True}] * 3, _receipt(100)])
    monkeypatch.setattr(hl, "close_position", submit)
    results = risk.close_all_positions()
    assert submit.call_count == 4
    assert submit.call_args == call("BTC", 1.0, "sell", expected_wallet=BOOK_WALLET, slippage_bps=300.0, vault_address=VAULT)
    assert _state()["bot"] == ("CLOSED", 100.0, False)
    assert _state()["master"][0] == "OPEN"
    assert any(row.get("error") and row.get("close_pending") for row in results)


def test_direction_books_preserve_exact_venue_orders_and_sdk_signatures(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The unchanged exchange connector builds both the control and the emergency
    # orders. Compare the signed actions offline at the same nonce and vault.
    db.kv_set("forven:settings", {"live_books_enabled": True, "hyperliquid_short_book_address": VAULT})
    _insert("bull", "long")
    _insert("bear", "short", direction="short")
    wallet = Account.create()
    exchange = Mock()
    _patch_hl(monkeypatch, hl, exchange)
    monkeypatch.setattr(risk, "_live_netting_on", lambda: False)
    monkeypatch.setattr(hl, "get_positions", lambda **kwargs: _positions(-1 if kwargs.get("account_address") else 1))
    # The SDK resolves each signed sub-account order to its vault, not the
    # master wallet. Return that same identity to the receipt verifier.
    monkeypatch.setattr(hl, "_configured_main_wallet", lambda: wallet.address)
    route = Mock(side_effect=lambda testnet, vault_address=None: (exchange, object(), vault_address or wallet.address))
    monkeypatch.setattr(hl, "_exchange_for_trading", route)

    def filled(coin: str, buy: bool, size: float, *args: Any, **kwargs: Any) -> dict:
        return {"status": "ok", "response": {"data": {"statuses": [
            {"filled": {"oid": 1, "totalSz": str(size), "avgPx": "101" if buy else "99"}},
        ]}}}

    exchange.order.side_effect = filled

    def evidence() -> list[tuple]:
        assert route.call_args_list == [call(True, vault_address=None), call(True, vault_address=VAULT)]
        assert exchange.order.call_args_list == [
            call("BTC", False, 1.0, 97.0, {"limit": {"tif": "Ioc"}}, reduce_only=True),
            call("BTC", True, 1.0, 103.0, {"limit": {"tif": "Ioc"}}, reduce_only=True),
        ]
        snapshots = []
        for order, vault in zip(exchange.order.call_args_list, [None, VAULT], strict=True):
            coin, buy, size, price, kind = order.args
            wire = order_request_to_order_wire({
                "coin": coin, "is_buy": buy, "sz": size, "limit_px": price, "order_type": kind,
                "reduce_only": order.kwargs["reduce_only"],
            }, 0)
            action = order_wires_to_order_action([wire])
            snapshots.append((action, sign_l1_action(wallet, action, vault, 1700000000000, None, False)))
        route.reset_mock()
        exchange.order.reset_mock()
        return snapshots

    hl.close_position("BTC", 1.0, "sell", testnet=True, slippage_bps=300)
    hl.close_position("BTC", 1.0, "buy", testnet=True, vault_address=VAULT, slippage_bps=300)
    expected = evidence()
    results = risk.close_all_positions()
    assert evidence() == expected
    assert _state() == {"bull": ("CLOSED", 99, False), "bear": ("CLOSED", 101, False)}
    assert [row["strategy_ids"] for row in results] == [["bull"], ["bear"]]
