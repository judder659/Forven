"""Rebuilding the local ledger must not change venue routing or a signed order."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

from eth_account import Account
from hyperliquid.utils.signing import order_request_to_order_wire, order_wires_to_order_action, sign_l1_action
import pytest

from forven import db
from forven.exchange import hyperliquid as hl, risk
from tests.test_engine_audit_phase1 import _patch_hl


def test_rebuild_retains_uncertain_live_exposure_without_venue_order_or_signing_changes(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No network or stored credentials. The actual connector builds the bracket
    # and SDK signs it locally with one ephemeral wallet and a fixed nonce.
    wallet = Account.create()
    vault = "0x" + "a1" * 20
    exchange = Mock()
    exchange.bulk_orders.return_value = {"status": "ok", "response": {"data": {"statuses": [
        {"filled": {"oid": 1, "avgPx": "100", "totalSz": "1"}},
        {"resting": {"oid": 2}}, {"resting": {"oid": 3}},
    ]}}}
    _patch_hl(monkeypatch, hl, exchange)
    route = Mock(return_value=(exchange, object(), wallet.address))
    monkeypatch.setattr(hl, "_exchange_for_trading", route)

    def capture() -> tuple:
        receipt = hl.market_order(
            "BTC", "buy", 1.0, stop_loss_price=95, take_profit_price=110,
            idempotency_key="rebuild-test", testnet=True, vault_address=vault,
        )
        assert route.call_args.args == (True,) and route.call_args.kwargs == {"vault_address": vault}
        requests = exchange.bulk_orders.call_args.args[0]
        assert [order["reduce_only"] for order in requests] == [False, True, True]
        assert [order["is_buy"] for order in requests] == [True, False, False]
        action = order_wires_to_order_action([order_request_to_order_wire(order, 0) for order in requests])
        signature = sign_l1_action(wallet, action, vault, 1700000000000, None, False)
        return receipt, action, signature

    before = capture()
    signals = {
        "BTC": {"entry_finalization_state": "reconcile_required"},
        "ETH": {"entry_finalization_state": "order_pending"},
        "SOL": {"fill_persistence_failed": True},
        "ADA": {},  # Legacy failed intent without any evidence of submission.
    }
    with db.get_db() as conn:
        for coin, signal in signals.items():
            conn.execute(
                """INSERT INTO trades(id, strategy, strategy_id, asset, direction, status, execution_type, book,
                                      size, risk_pct, entry_price, signal_data, opened_at)
                   VALUES (?, 'S1', 'S1', ?, 'long', 'OPEN', 'live', 'long', 1, 0.01, 100, ?, datetime('now'))""",
                (coin, coin, json.dumps({"pending_open_reconcile": True, **signal})),
            )
    risk.sync_from_trades()
    route.assert_called_once()
    exchange.bulk_orders.assert_called_once()
    assert capture() == before
    with db.get_db() as conn:
        slots = conn.execute(
            "SELECT trade_id, asset, execution_type, book, risk_pct FROM portfolio_positions ORDER BY trade_id",
        ).fetchall()
    assert [tuple(row) for row in slots] == [
        (coin, coin, "live", "long", 0.01) for coin in ("BTC", "ETH", "SOL")
    ]
