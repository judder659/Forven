"""Incomplete exchange responses must never count as verified empty reads."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from forven import db
from forven.exchange import hyperliquid as hl, risk


def _open_position() -> None:
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO trades (id, strategy, strategy_id, asset, direction, status, execution_type,
               size, risk_pct, entry_price, signal_data, opened_at)
               VALUES ('E0001','S1','S1','BTC','long','OPEN','live',1,0.01,100,
                       '{"exchange_stop_order_id":"456"}',datetime('now'))"""
        )
        conn.execute(
            """INSERT INTO portfolio_positions (trade_id, asset, direction, strategy, strategy_id,
               risk_pct, entry_price, correlation_group, opened_at, execution_type)
               VALUES ('E0001','BTC','long','S1','S1',0.01,100,'crypto_major',datetime('now'),'live')"""
        )


def _observed_state(cancellations: Mock) -> tuple:
    with db.get_db() as conn:
        trade = conn.execute("SELECT status, exit_price FROM trades WHERE id='E0001'").fetchone()
        reserved = conn.execute("SELECT COUNT(*) FROM portfolio_positions WHERE trade_id='E0001'").fetchone()[0]
    return trade["status"], trade["exit_price"], reserved, cancellations.call_count


@pytest.mark.parametrize("invalid", [
    "absent", "missing-list", "bad-size", "missing-coin", "invalid-order-list", "order-timeout", "degraded",
    "nan", "bool", "mixed", "bad-order", "empty-status-error", "duplicate-asset", "duplicate-order",
    "blank-order", "boolean-order", "invalid-leverage", "invalid-price", "missing-leverage", "zero-price",
])
def test_two_incomplete_responses_cannot_synthesize_a_close_or_remove_its_stop(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, invalid: str,
) -> None:
    _open_position()
    account = Mock()
    state = {
        "absent": {}, "missing-list": {"assetPositions": None},
        "bad-size": {"assetPositions": [{"position": {"coin": "BTC", "szi": "unknown"}}]},
        "missing-coin": {"assetPositions": [{"position": {"szi": "1"}}]},
        "degraded": {"assetPositions": [], "error": "venue state unavailable"},
        "empty-status-error": {"assetPositions": [], "status": "err"},
        "nan": {"assetPositions": [{"position": {"coin": "BTC", "szi": "nan"}}]},
        "bool": {"assetPositions": [{"position": {"coin": "BTC", "szi": False}}]},
        "duplicate-asset": {"assetPositions": [
            {"position":{"coin":"eth","szi":"1"}}, {"position":{"coin":"ETH","szi":"-1"}},
        ]},
        "invalid-leverage": {"assetPositions":[{"position":{"coin":"ETH","szi":"1","leverage":{"value":"nan"}}}]},
        "invalid-price": {"assetPositions":[{"position":{"coin":"ETH","szi":"1","entryPx":"inf"}}]},
        "missing-leverage": {"assetPositions":[{"position":{"coin":"ETH","szi":"1","leverage":{}}}]},
        "zero-price": {"assetPositions":[{"position":{"coin":"ETH","szi":"1","entryPx":"0"}}]},
        "mixed": {"assetPositions": [
            {"position": {"coin": "ETH", "szi": "1", "entryPx": "200"}},
            {"position": {"coin": "BTC", "szi": "unknown"}},
        ]},
    }.get(invalid, {"assetPositions": []})
    account.user_state.return_value = state
    monkeypatch.setattr(hl, "get_exchange", lambda *a, **k: (object(), account, "dummy"))
    orders = Mock(return_value=[{"coin": "BTC", "oid": 456, "reduceOnly": True}])
    if invalid == "order-timeout":
        orders.side_effect = TimeoutError("No response")
    elif invalid == "invalid-order-list":
        orders.return_value = None
    elif invalid == "bad-order":
        orders.return_value = [{"coin": "BTC", "reduceOnly": True}]
    elif invalid == "duplicate-order":
        orders.return_value = [{"coin":"ETH","oid":456},{"coin":"BTC","oid":"456"}]
    elif invalid in ("blank-order", "boolean-order"):
        orders.return_value = [{"coin":"BTC", "oid":True if invalid == "boolean-order" else " "}]
    cancel = Mock(return_value={"status": "ok"})
    monkeypatch.setattr(hl, "get_open_orders", orders)
    monkeypatch.setattr(hl, "cancel_order", cancel)
    monkeypatch.setattr(hl, "get_all_mids", lambda **kwargs: {"BTC": 110.0})
    monkeypatch.setattr(risk, "_recover_exit_from_fills", lambda *args, **kwargs: None)
    monkeypatch.setattr(risk, "log_activity", lambda *args, **kwargs: None)
    monkeypatch.setattr(risk, "_live_netting_on", lambda: False)
    results = [risk.reconcile_exchange_positions(testnet=True) for _ in range(2)]
    assert _observed_state(cancel) == ("OPEN", None, 1, 0)
    assert all(r.get("error_kind") == "fetch_unavailable" for r in results)
    assert not db.kv_get("reconcile_empty_read_streak:master", 0)


@pytest.mark.parametrize("testnet", [True, False])
def test_valid_snapshot_preserves_account_route_order_bracket_and_signature(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, testnet: bool,
) -> None:
    from eth_account import Account
    from hyperliquid.utils.signing import order_request_to_order_wire, order_wires_to_order_action, sign_l1_action
    from tests.test_engine_audit_phase1 import _patch_hl

    # Sign locally with an ephemeral SDK key. No HTTP client or real order
    # transport exists in this fixture, even for the Mainnet signing domain.
    wallet = Account.create()
    vault = "0x" + "b2" * 20
    exchange, account = Mock(), Mock()
    exchange.bulk_orders.return_value = {"status": "ok", "response": {"data": {"statuses": [
        {"filled": {"oid": 1, "avgPx": "100", "totalSz": "1"}},
        {"resting": {"oid": 2}}, {"resting": {"oid": 3}},
    ]}}}
    import time
    from forven.exchange import liquidity

    read_book = liquidity.fetch_l2_book
    _patch_hl(monkeypatch, hl, exchange)
    monkeypatch.setattr(liquidity, "fetch_l2_book", read_book)
    monkeypatch.setattr(liquidity, "_post_info", lambda query: {
        "coin":"BTC", "time": time.time_ns() // 1_000_000,
        "levels":[[{"px":"99.99","sz":"100000"}],[{"px":"100.01","sz":"100000"}]],
    })
    monkeypatch.setattr(hl, "_get_creds", lambda: {"USE_TESTNET": testnet, "HL_WALLET_ADDRESS": wallet.address})
    venue = Mock(return_value=(exchange, account, vault))
    monkeypatch.setattr(hl, "get_exchange", venue)
    route = Mock(return_value=(exchange, account, vault))
    monkeypatch.setattr(hl, "_exchange_for_trading", route)
    guard = Mock()
    monkeypatch.setattr(hl, "_assert_execution_allowed", guard)
    raw = [{"position": {"coin": "BTC", "szi": "1", "entryPx": "100", "leverage": {"value": 2}}}]
    orders = [{"coin": "BTC", "oid": 456, "reduceOnly": True}]
    account.user_state.return_value = {"assetPositions": raw, "marginSummary": {"accountValue": "100"}}
    order_read = account.open_orders if testnet else account.frontend_open_orders
    order_read.return_value = orders

    monkeypatch.setattr("forven.exchange.risk.recheck_entry", lambda *args, **kwargs: None)
    monkeypatch.setattr(hl, "_get_sz_decimals", lambda url: {"BTC": 5})
    bound = hl.strict_bound(trade_id="snapshot", strategy_id="S1", asset="BTC",
                                     direction="long", units=1, reference=100, stop=95,
                                     testnet=testnet, vault=vault, netted=False, take_profit=110)

    def capture() -> tuple:
        # A contrary caller preference must never override the configured endpoint.
        receipt = hl.market_order(
            "BTC", "buy", 1.0, stop_loss_price=95, take_profit_price=110,
            idempotency_key="snapshot-guard", testnet=not testnet, vault_address=vault, entry_bound=bound,
        )
        # Only receipt clocks vary. Preserve exact order, routing and signature comparisons.
        telemetry = receipt["portfolio_execution"]
        assert telemetry["ack_ms"] >= telemetry["submitted_ms"] and telemetry["duration_us"] >= 0
        for field in ("ack_ms", "submitted_ms", "duration_us"):
            del telemetry[field]
        if not testnet:
            assert 0 <= telemetry.pop("quote_age_ms") <= 2000
            book = telemetry["arrival_quote"]
            assert book.pop("received_ms") >= book.pop("at_ms")
            assert book["bid"] == "99.99" and book["ask"] == "100.01"
        guard.assert_called_with(testnet)
        route.assert_called_with(testnet, vault_address=vault)
        requests = exchange.bulk_orders.call_args.args[0]
        assert [row["is_buy"] for row in requests] == [True, False, False]
        assert [row["reduce_only"] for row in requests] == [False, True, True]
        action = order_wires_to_order_action([order_request_to_order_wire(order, 0) for order in requests])
        return receipt, action, sign_l1_action(wallet, action, vault, 1700000000000, None, not testnet)

    original = capture()
    snapshot = risk._snapshot_exchange_state(
        testnet=hl.resolve_configured_testnet(not testnet), account_address=vault,
    )
    assert snapshot["raw_positions"] == raw
    assert snapshot["positions"] == [
        {"asset": "BTC", "size": 1, "direction": "long", "entry_price": 100, "leverage": 2, "raw": raw[0]["position"]},
    ]
    assert snapshot["open_orders"] == orders
    assert venue.call_count == 2
    for call in venue.call_args_list:
        assert call.args == (testnet,) and call.kwargs == {"vault_address": vault}
    account.user_state.assert_called_once_with(vault)
    order_read.assert_called_once_with(vault)
    (account.frontend_open_orders if testnet else account.open_orders).assert_not_called()
    route.assert_called_once()
    exchange.bulk_orders.assert_called_once()
    assert capture() == original


def test_two_verified_empty_snapshots_still_reconcile_a_true_flatten(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _open_position()
    account = Mock()
    account.user_state.return_value = {"assetPositions": []}
    monkeypatch.setattr(hl, "get_exchange", lambda *a, **k: (object(), account, "dummy"))
    monkeypatch.setattr(hl, "get_open_orders", lambda **kwargs: [{"coin": "BTC", "oid": 456, "reduceOnly": True}])
    cancel = Mock(return_value={"status": "ok"})
    monkeypatch.setattr(hl, "cancel_order", cancel)
    monkeypatch.setattr(hl, "get_all_mids", lambda **kwargs: {"BTC": 110.0})
    monkeypatch.setattr(risk, "_recover_exit_from_fills", lambda *args, **kwargs: None)
    monkeypatch.setattr(risk, "log_activity", lambda *args, **kwargs: None)
    monkeypatch.setattr(risk, "_live_netting_on", lambda: False)
    first = risk.reconcile_exchange_positions(testnet=True)
    assert first["suspicious_empty_read_streak"] == 1
    assert _observed_state(cancel) == ("OPEN", None, 1, 0)
    final = risk.reconcile_exchange_positions(testnet=True)
    assert final["resolved_actions"][0]["action"] == "auto_closed"
    assert final["resolved_actions"][0]["close_incomplete"] is True
    assert _observed_state(cancel) == ("CLOSED", None, 0, 1)
    cancel.assert_called_once_with("BTC", 456, testnet=True, protective_cleanup=True)
