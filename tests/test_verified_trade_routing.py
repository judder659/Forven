"""Account-scoped exchange verification and operator force-close regression tests."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call
from urllib.parse import quote

from fastapi.testclient import TestClient
import pytest

from forven import db
from forven.api_domains import trading
from forven.exchange import hyperliquid as hl, risk
from forven.exchange.entry_guard import account_tag
from tests.test_paper_control import _get_trade, _insert_live_trade

VAULT = "0x" + "b2" * 20
OTHER = "0x" + "a1" * 20
REASON = SimpleNamespace(reason="Close reviewed position")


def _positions(asset: str = "BTC", size: str = "1") -> dict:
    return {"positions": [{"position": {"coin": asset, "szi": size, "entryPx": "100"}}]}


@pytest.fixture
def source(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    db.kv_set("forven:settings", {"hyperliquid_named_wallets": {"alpha": VAULT}})
    monkeypatch.setattr(trading, "_resolve_exchange_testnet", lambda: True)
    monkeypatch.setattr(trading, "_live_netting_active", lambda: False)
    monkeypatch.setattr("forven.live_netting.active_for", lambda _: False)
    monkeypatch.setattr("forven.live_netting.close_position", Mock(side_effect=AssertionError("unexpected netting")))
    positions = Mock(return_value=_positions())
    monkeypatch.setattr(hl, "get_positions", positions)
    monkeypatch.setattr(hl, "close_position", Mock(return_value={"exit_price": 105, "filled_size": 1.0}))
    monkeypatch.setattr(hl, "cancel_order", Mock(return_value={"ok": True}))
    monkeypatch.setattr(hl, "get_open_orders", Mock(return_value=[
        {"coin": "BTC", "oid": 101, "reduceOnly": True},
        {"coin": "BTC", "oid": 102, "reduceOnly": True},
        {"coin": "BTC", "oid": 103, "reduceOnly": True},
        {"coin": "BTC", "oid": 104, "reduceOnly": False},
        {"coin": "ETH", "oid": 105, "reduceOnly": True},
    ]))
    return positions


def _tracked(book: str | None = "alpha") -> None:
    _insert_live_trade("ROUTED", book=book)
    risk.register("ROUTED", "BTC", "long", "S99001", 0.01, 100, execution_type="live", book=book)
    with db.get_db() as conn:
        conn.execute(
            "UPDATE trades SET signal_data = ? WHERE id='ROUTED'",
            (json.dumps({"exchange_stop_order_id": "101", "exchange_take_profit_order_id": 102}),),
        )


@pytest.mark.parametrize("failure", [
    TimeoutError("book unavailable"), None, {"error": "offline"}, {"positions": None},
    {"positions": []}, {"positions": [], "degraded": True}, _positions("BTC", "nan"),
    {"positions": [{"position": {"coin": "BTC"}}]},
])
def test_incomplete_book_snapshot_cannot_ghost_close_or_cancel_protection(source: Mock, failure: object) -> None:
    _tracked()

    def snapshot(
        *, testnet: bool, account_address: str | None = None, expected_wallet: tuple[bool, str] | None = None,
    ) -> object:
        assert testnet
        if account_address is None:
            return _positions("ETH")
        assert account_address == VAULT
        assert expected_wallet == (True, account_tag(VAULT))
        if isinstance(failure, Exception):
            raise failure
        return failure

    source.side_effect = snapshot
    rows = trading.read_open_trades(verify_exchange=True, stale_grace_seconds=0)
    assert _get_trade("ROUTED")["status"] == "OPEN"
    assert any(row["id"] == "ROUTED" and row.get("book") == "alpha" for row in rows)
    with db.get_db() as conn:
        assert conn.execute("SELECT 1 FROM portfolio_positions WHERE trade_id='ROUTED'").fetchone()
    hl.cancel_order.assert_not_called()
    assert all(request.kwargs["testnet"] for request in source.call_args_list)


def test_verification_never_falls_back_to_the_other_network(source: Mock) -> None:
    _tracked()
    source.side_effect = lambda **kw: {"positions": []} if kw["testnet"] else _positions()
    rows = trading.read_open_trades(verify_exchange=True, stale_grace_seconds=0)
    assert [row["id"] for row in rows] == ["ROUTED"]
    assert source.call_count == 2 and all(request.kwargs["testnet"] for request in source.call_args_list)
    hl.cancel_order.assert_not_called()


def test_verified_absence_retires_only_the_recorded_stop_and_target_in_this_book(source: Mock) -> None:
    _tracked()
    source.side_effect = lambda **kw: _positions("ETH") if kw.get("account_address") else _positions()
    rows = trading.read_open_trades(verify_exchange=True, stale_grace_seconds=0)
    assert _get_trade("ROUTED")["status"] == "CLOSED"
    assert any(row["id"] == "hl:testnet:BTC:long" for row in rows)
    assert hl.cancel_order.call_args_list == [
        call("BTC", oid, testnet=True, vault_address=VAULT, expected_wallet=(True, account_tag(VAULT)))
        for oid in (101, 102)
    ]


def test_stored_force_close_is_routed_to_its_book_not_the_netted_master(
    source: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _tracked()
    monkeypatch.setattr("forven.live_netting.active_for", lambda account: account is None)
    result = trading.force_close_trade("ROUTED", REASON)
    assert result["ok"] and _get_trade("ROUTED")["status"] == "CLOSED"
    hl.close_position.assert_called_once_with(
        "BTC", 1.0, "sell", testnet=True, vault_address=VAULT, close_lot=("ROUTED", 1.0),
    )


def test_removed_book_never_routes_to_master(source: Mock) -> None:
    _tracked()
    db.kv_set("forven:settings", {})
    result = trading.force_close_trade("ROUTED", REASON)
    assert not result["ok"] and _get_trade("ROUTED")["status"] == "OPEN"
    hl.close_position.assert_not_called()
    hl.cancel_order.assert_not_called()


def test_exchange_only_ids_round_trip_through_compat_http_without_exposing_addresses(source: Mock) -> None:
    from forven.api import app

    client = TestClient(app, raise_server_exceptions=False)
    try:
        response = client.get("/api/forven/trades/open?verify_exchange=true")
        assert response.status_code == 200 and VAULT not in response.text
        rows = response.json()
        assert len(rows) == 2
        assert {row["book"] for row in rows} == {"main", "alpha"}
        [routed] = [row for row in rows if row["book"] == "alpha"]
        assert routed["id"].startswith("hl:testnet:BTC:long:alpha:")
        url = "/api/forven/trades/" + quote(routed["id"], safe="") + "/force-close"
        closed = client.post(url, json={"reason": REASON.reason})
        assert closed.status_code == 200 and closed.json()["trade_id"] == routed["id"]
    finally:
        client.close()
    hl.close_position.assert_called_once_with(
        "BTC", 1.0, "sell", testnet=True, vault_address=VAULT,
        expected_wallet=(True, account_tag(VAULT)), repair_check=ANY,
    )
    assert hl.cancel_order.call_count == 3
    assert all(request.kwargs["vault_address"] == VAULT for request in hl.cancel_order.call_args_list)


def test_replaced_wallet_invalidates_the_old_exchange_only_id(source: Mock) -> None:
    rows = trading.read_open_trades(verify_exchange=True)
    [routed] = [row for row in rows if row.get("book") == "alpha"]
    db.kv_set("forven:settings", {"hyperliquid_named_wallets": {"alpha": OTHER}})
    result = trading.force_close_trade(routed["id"], REASON)
    assert not result["ok"]
    hl.close_position.assert_not_called()
    hl.cancel_order.assert_not_called()


@pytest.mark.parametrize("invalid", ["hl:mainnet:BTC:long", "hl:testnet:BTC:wrong", "hl:testnet:BTC:long:alpha:wrong"])
def test_invalid_or_cross_network_target_is_rejected_before_read_or_close(source: Mock, invalid: str) -> None:
    result = trading.force_close_trade(invalid, REASON)
    assert not result["ok"]
    source.assert_not_called()
    hl.close_position.assert_not_called()
    hl.cancel_order.assert_not_called()


def test_missing_close_acknowledgement_never_throws_or_cancels_protection(source: Mock) -> None:
    _tracked()
    hl.close_position.return_value = None
    result = trading.force_close_trade("ROUTED", REASON)
    assert result["pending_close_reconcile"]
    assert _get_trade("ROUTED")["status"] == "OPEN"
    hl.cancel_order.assert_not_called()


def test_account_change_during_snapshot_prevents_stale_cleanup(source: Mock) -> None:
    _tracked()

    def snapshot(**kwargs: object) -> dict:
        if kwargs["account_address"] == VAULT:
            db.kv_set("forven:settings", {"hyperliquid_named_wallets": {"alpha": OTHER}})
        return _positions("ETH")

    source.side_effect = snapshot
    rows = trading.read_open_trades(verify_exchange=True, stale_grace_seconds=0)
    assert [row["id"] for row in rows] == ["ROUTED"]
    assert _get_trade("ROUTED")["status"] == "OPEN"
    hl.cancel_order.assert_not_called()


def test_direction_book_uses_its_own_protection_and_size(source: Mock) -> None:
    db.kv_set("forven:settings", {"live_books_enabled": True, "hyperliquid_short_book_address": VAULT})
    source.side_effect = lambda **kw: _positions(size="-2") if kw["account_address"] == VAULT else _positions()
    hl.close_position.return_value = {"exit_price": 95.0, "filled_size": 2}
    rows = trading.read_open_trades(verify_exchange=True)
    [short] = [row for row in rows if row.get("book") == "short"]
    result = trading.force_close_trade(short["id"], REASON)
    assert result["ok"]
    hl.close_position.assert_called_once_with(
        "BTC", 2.0, "buy", testnet=True, vault_address=VAULT,
        expected_wallet=(True, account_tag(VAULT)), repair_check=ANY,
    )
    assert all(request.kwargs["vault_address"] == VAULT for request in hl.cancel_order.call_args_list)


def test_trade_claimed_locally_since_listing_cannot_be_closed_via_its_old_exchange_id(source: Mock) -> None:
    rows = trading.read_open_trades(verify_exchange=True)
    [routed] = [row for row in rows if row.get("book") == "alpha"]
    _tracked()
    result = trading.force_close_trade(routed["id"], REASON)
    assert not result["ok"] and "local trade" in str(result["error"])
    hl.close_position.assert_not_called()


def test_malformed_protective_order_collection_is_not_split_into_unrelated_ids(source: Mock) -> None:
    _tracked()
    with db.get_db() as conn:
        conn.execute("""UPDATE trades SET signal_data='{"recovery_open_order_ids":"123"}'""")
    hl.get_open_orders.return_value = [
        {"coin": "BTC", "oid": oid, "reduceOnly": True} for oid in (1, 2, 3)
    ]
    source.return_value = _positions("ETH")
    trading.read_open_trades(verify_exchange=True, stale_grace_seconds=0)
    assert _get_trade("ROUTED")["status"] == "CLOSED"
    hl.cancel_order.assert_not_called()


def test_nonfinite_optional_metrics_do_not_break_the_live_desk_response(source: Mock) -> None:
    from forven.api import app

    source.return_value = {"positions": [{"position": {
        "coin": "BTC", "szi": "1", "entryPx": "100", "positionValue": "Infinity",
        "returnOnEquity": "NaN", "unrealizedPnl": "NaN", "leverage": {"value": "NaN"},
    }}]}
    client = TestClient(app, raise_server_exceptions=False)
    try:
        response = client.get("/api/forven/trades/open?verify_exchange=true")
    finally:
        client.close()
    assert response.status_code == 200
    assert len(response.json()) == 2
    for row in response.json():
        assert row["pnl_usd"] is None and row["pnl_pct"] is None
        assert row["signal_data"]["mark_price"] is None


@pytest.mark.parametrize("book", ["main", "alpha"])
def test_selected_master_change_invalidates_every_exchange_only_control(
    source: Mock, monkeypatch: pytest.MonkeyPatch, book: str,
) -> None:
    monkeypatch.setattr(hl, "_configured_main_wallet", lambda: OTHER)
    rows = trading.read_open_trades(verify_exchange=True)
    [position] = [row for row in rows if row.get("book") == book]
    assert position["id"].startswith(f"hl:testnet:BTC:long:{book}:")
    assert OTHER not in str(rows) and VAULT not in str(rows)
    source.reset_mock()
    monkeypatch.setattr(hl, "_configured_main_wallet", lambda: "0x" + "33" * 20)
    result = trading.force_close_trade(position["id"], REASON)
    assert not result["ok"] and "refresh" in str(result["error"]).lower()
    source.assert_not_called()
    hl.close_position.assert_not_called()
    hl.cancel_order.assert_not_called()


def test_unscoped_exchange_id_is_refused_when_a_real_account_becomes_known(
    source: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hl, "_configured_main_wallet", lambda: OTHER)
    result = trading.force_close_trade("hl:testnet:BTC:long", REASON)
    assert not result["ok"]
    source.assert_not_called()
    hl.close_position.assert_not_called()


def test_live_account_change_during_close_cannot_cancel_new_wallet_protection(
    source: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hl, "_configured_main_wallet", lambda: OTHER)
    rows = trading.read_open_trades(verify_exchange=True)
    [position] = [row for row in rows if row.get("book") == "main"]

    def settle(*args: object, **kwargs: object) -> dict:
        monkeypatch.setattr(hl, "_configured_main_wallet", lambda: "0x" + "33" * 20)
        return {"exit_price": 105, "filled_size": 1}

    hl.close_position.side_effect = settle
    result = trading.force_close_trade(position["id"], REASON)
    assert result["ok"] and "wallet" in str(result["cancel_error"]).lower()
    hl.close_position.assert_called_once()
    hl.get_open_orders.assert_not_called()
    hl.cancel_order.assert_not_called()


def test_scoped_master_id_round_trips_on_the_selected_account(
    source: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hl, "_configured_main_wallet", lambda: OTHER)
    [master] = [row for row in trading.read_open_trades(verify_exchange=True) if row.get("book") == "main"]
    source.reset_mock()
    result = trading.force_close_trade(master["id"], REASON)
    assert result["ok"] and result["trade_id"] == master["id"]
    assert not result["cancel_error"]
    identity = (True, account_tag(OTHER))
    source.assert_called_once_with(testnet=True, account_address=None, expected_wallet=identity)
    hl.close_position.assert_called_once_with(
        "BTC", 1.0, "sell", testnet=True, expected_wallet=identity, repair_check=ANY,
    )
    check = hl.close_position.call_args.kwargs["repair_check"]
    check(OTHER, True)
    _tracked(None)
    with pytest.raises(ValueError, match="ownership changed"):
        check(OTHER, True)


def test_incomplete_master_scope_is_never_treated_as_an_unconfigured_account(
    source: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hl, "_configured_main_wallet", lambda: OTHER)
    monkeypatch.setattr(trading, "current_account_scope", lambda: None)
    assert trading.read_open_trades(verify_exchange=True) == []
    assert not trading.force_close_trade("hl:testnet:BTC:long", REASON)["ok"]
    source.assert_not_called()
    hl.close_position.assert_not_called()


@pytest.mark.parametrize("marker", [
    {"entry_finalization_state": "order_pending"},
    {"entry_finalization_state": "reconcile_required"},
    {"fill_persistence_failed": True},
    {"pending_open_reconcile": True},
])
def test_verified_read_does_not_close_a_pending_entry_on_an_unrelated_fill(
    source: Mock, marker: dict,
) -> None:
    _tracked()
    with db.get_db() as conn:
        conn.execute(
            "UPDATE trades SET fill_entry_price=NULL, signal_data=? WHERE id='ROUTED'",
            (json.dumps({**marker, "exchange_stop_order_id": 101}),),
        )
    source.return_value = _positions("ETH")
    rows = trading.read_open_trades(verify_exchange=True, stale_grace_seconds=0)
    assert any(row["id"] == "ROUTED" for row in rows)
    assert _get_trade("ROUTED")["status"] == "OPEN"
    with db.get_db() as conn:
        assert conn.execute("SELECT 1 FROM portfolio_positions WHERE trade_id='ROUTED'").fetchone()
    hl.cancel_order.assert_not_called()


@pytest.mark.parametrize("timing", ["during_venue_read", "before_writer_lock", "late_unfilled"])
def test_a_fill_or_position_change_cannot_be_closed_from_an_earlier_snapshot(
    source: Mock, monkeypatch: pytest.MonkeyPatch, timing: str,
) -> None:
    _tracked()
    if timing == "late_unfilled":
        with db.get_db() as conn:
            conn.execute("UPDATE trades SET fill_entry_price=NULL, signal_data='{}' WHERE id='ROUTED'")

    def amending_fill() -> None:
        with db.get_db() as conn:
            conn.execute("UPDATE trades SET size=2, fill_entry_price=102 WHERE id='ROUTED'")

    source.return_value = _positions("ETH")
    if timing == "during_venue_read":
        def updated_snapshot(**kwargs: object) -> dict:
            amending_fill()
            return _positions("ETH")

        source.side_effect = updated_snapshot
    else:
        close = trading.close_trade_record

        def after_fill(trade_id: str, **kwargs: object) -> dict | None:
            amending_fill()
            return close(trade_id, **kwargs)

        monkeypatch.setattr(trading, "close_trade_record", after_fill)
    rows = trading.read_open_trades(verify_exchange=timing != "late_unfilled", stale_grace_seconds=0)
    [row] = [row for row in rows if row["id"] == "ROUTED"]
    assert row["status"] == "OPEN" and row["size"] == 2 and row["fill_entry_price"] == 102
    with db.get_db() as conn:
        assert conn.execute("SELECT 1 FROM portfolio_positions WHERE trade_id='ROUTED'").fetchone()
    hl.cancel_order.assert_not_called()


@pytest.mark.parametrize("change", ["master", "new_local_trade"])
def test_protection_fetched_during_an_account_or_position_change_is_retained(
    source: Mock, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    monkeypatch.setattr(hl, "_configured_main_wallet", lambda: OTHER)
    [master] = [row for row in trading.read_open_trades(verify_exchange=True) if row.get("book") == "main"]

    def change_while_listing(**kwargs: object) -> list[dict]:
        if change == "master":
            monkeypatch.setattr(hl, "_configured_main_wallet", lambda: "0x" + "33" * 20)
        else:
            _tracked(book=None)
        return [{"coin": "BTC", "oid": 101, "reduceOnly": True}]

    hl.get_open_orders.side_effect = change_while_listing
    result = trading.force_close_trade(master["id"], REASON)
    assert result["ok"] and result["cancel_error"]
    assert result["cancelled_reduce_only_orders"] == 0
    hl.cancel_order.assert_not_called()


def test_unconfirmed_cancellations_are_not_reported_as_completed(source: Mock) -> None:
    [master] = [row for row in trading.read_open_trades(verify_exchange=True) if row.get("book") == "main"]
    hl.cancel_order.side_effect = [{"error": "missing"}, {"status": "ok"}, None]
    result = trading.force_close_trade(master["id"], REASON)
    assert result["ok"] and result["cancel_error"]
    assert result["cancelled_reduce_only_orders"] == 1
    assert hl.cancel_order.call_count == 3
