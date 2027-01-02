"""Volume validation must never change a valid signed request or obstruct an exit."""
from __future__ import annotations

from collections import deque
import hashlib
import json
import time
from unittest.mock import Mock

from eth_account import Account
import hyperliquid.exchange as sdk
from hyperliquid.utils import constants
from hyperliquid.utils.signing import sign_l1_action
import pytest

from forven.exchange import hyperliquid as hl, liquidity


@pytest.fixture
def feed(monkeypatch: pytest.MonkeyPatch) -> dict:
    state = {"ctx": {"dayNtlVlm": "1000000"}, "floor": 1_000_000, "enabled": True}
    monkeypatch.setattr(liquidity, "_load_settings", lambda: {
        "live_min_daily_volume_usd": state["floor"], "live_liquidity_guard_enabled": state["enabled"],
    })
    monkeypatch.setattr(liquidity, "_RECENT_DECISIONS", deque(maxlen=25))
    monkeypatch.setattr(liquidity, "fetch_asset_ctx", lambda asset: state["ctx"])
    monkeypatch.setattr(liquidity, "_post_info", lambda request: {
        "coin": "BTC", "time": time.time_ns() // 1_000_000,
        "levels": [[{"px": 99.99, "sz": 10_000.0}], [{"px": 100.01, "sz": 10_000.0}]],
    })
    return state


@pytest.mark.parametrize("ctx", [
    {}, [], "offline", {"dayNtlVlm": None}, {"dayNtlVlm": False}, {"dayNtlVlm": True},
    {"dayNtlVlm": ""}, {"dayNtlVlm": "  "}, {"dayNtlVlm": []}, {"dayNtlVlm": "unknown"},
    {"dayNtlVlm": -1}, {"dayNtlVlm": "-0.0001"}, {"dayNtlVlm": "NaN"},
    {"dayNtlVlm": float("inf")}, {"dayNtlVlm": "-Infinity"}, {"dayNtlVlm": "1e500"},
    {"dayNtlVlm": "1e-500"}, {"dayNtlVlm": 10**400}, {"dayNtlVlm": "1_000_000"},
])
def test_invalid_volume_never_counts_as_a_measurement_even_at_zero_floor(
    feed: dict, monkeypatch: pytest.MonkeyPatch, ctx: object,
) -> None:
    feed.update(ctx=ctx, floor=0)
    book = Mock(return_value=None)
    monkeypatch.setattr(liquidity, "fetch_l2_book", book)
    allowed, reason = liquidity.check_order_liquidity("BTC", True, 1, 100)
    assert not allowed and "volume unavailable" in reason
    book.assert_not_called()
    snapshot = liquidity.liquidity_guard_snapshot()
    json.dumps(snapshot, allow_nan=False)
    [decision] = snapshot["recent_decisions"]
    assert not decision["allowed"] and decision["day_volume_usd"] is None


NONCE = 1_700_000_000_000


def _expected_action(*, close: bool) -> dict:
    def client_id(label: str) -> str:
        return "0x" + hashlib.md5(f"volume-proof:{label}".encode()).hexdigest()

    ioc = {"limit": {"tif": "Ioc"}}
    if close:
        orders = [{"a": 0, "b": False, "p": "97", "s": "1", "r": True, "t": ioc}]
    else:
        orders = [
            {"a": 0, "b": True, "p": "102", "s": "1", "r": False, "t": ioc, "c": client_id("entry")},
            {"a": 0, "b": False, "p": "85.5", "s": "1", "r": True,
             "t": {"trigger": {"isMarket": True, "triggerPx": "90", "tpsl": "sl"}}, "c": client_id("stop")},
            {"a": 0, "b": False, "p": "110", "s": "1", "r": True,
             "t": {"trigger": {"isMarket": False, "triggerPx": "110", "tpsl": "tp"}}, "c": client_id("take_profit")},
        ]
    return {"type": "order", "orders": orders, "grouping": "na"}


@pytest.mark.parametrize("testnet", [True, False])
@pytest.mark.parametrize("use_vault", [True, False])
def test_real_sdk_signs_only_verified_opens_and_keeps_reduce_only_exits_available(
    feed: dict, monkeypatch: pytest.MonkeyPatch, testnet: bool, use_vault: bool,
) -> None:
    # Supply all market metadata locally. No SDK bootstrap, credential, or
    # request can use an operator account. Only the final HTTP transport is fake.
    wallet = Account.create()
    vault = Account.create().address if use_vault else None
    endpoint = constants.TESTNET_API_URL if testnet else constants.MAINNET_API_URL
    exchange = sdk.Exchange(
        wallet=wallet, base_url=endpoint, vault_address=vault, account_address=wallet.address,
        meta={"universe": [{"name": "BTC", "szDecimals": 5}]}, spot_meta={"tokens": [], "universe": []},
    )
    transport = Mock(return_value={"status": "ok", "response": {"data": {"statuses": [
        {"filled": {"oid": 41, "avgPx": "100", "totalSz": "1"}},
        {"resting": {"oid": 42}}, {"resting": {"oid": 43}},
    ]}}})
    monkeypatch.setattr(exchange, "post", transport)
    signer = Mock(wraps=sdk.sign_l1_action)
    monkeypatch.setattr(sdk, "sign_l1_action", signer)
    monkeypatch.setattr(sdk, "get_timestamp_ms", lambda: NONCE)
    monkeypatch.setattr(hl, "_HL_NONCE_INSTALLED", True)
    monkeypatch.setattr(hl, "hl_trade_breaker", Mock(can_execute=Mock(return_value=True)))
    monkeypatch.setattr("forven.sim.clock.is_sim_active", lambda: False)
    monkeypatch.setattr(hl, "_get_creds", lambda: {"USE_TESTNET": testnet})
    guard = Mock()
    route = Mock(return_value=(exchange, exchange.info, vault or wallet.address))
    pricing = Mock(return_value={"BTC": 100})
    precision = Mock(return_value={"BTC": 5})
    monkeypatch.setattr(hl, "_assert_execution_allowed", guard)
    monkeypatch.setattr(hl, "_exchange_for_trading", route)
    monkeypatch.setattr(hl, "get_all_mids", pricing)
    monkeypatch.setattr(hl, "_get_sz_decimals", precision)

    # This suite isolates volume and wire parity. The separate order-bound
    # suite exercises registration, budget, lifecycle and stale evidence.
    monkeypatch.setattr(hl, "_configured_main_wallet", lambda: wallet.address)
    monkeypatch.setattr("forven.exchange.risk.recheck_entry", lambda bound, key, **kwargs: None)

    def open_order() -> dict:
        bound = hl.strict_bound(
            trade_id="volume", strategy_id="S1", asset="BTC", direction="long", units=1.0,
            reference=100.0, stop=90.0, testnet=testnet, vault=vault, netted=False, take_profit=110,
        )
        return hl.market_order("BTC", "buy", 1, stop_loss_price=90, take_profit_price=110,
                               idempotency_key="volume-proof", testnet=not testnet, vault_address=vault,
                               entry_bound=bound)

    def verify_signed(*, close: bool = False) -> None:
        route.assert_called_with(testnet, vault_address=vault)
        if close:
            guard.assert_called_with(testnet, exit_only=True)
        else:
            guard.assert_called_with(testnet)
        pricing.assert_called_with(testnet)
        precision.assert_called_with(endpoint)
        action = _expected_action(close=close)
        signer.assert_called_once_with(wallet, action, vault, NONCE, None, not testnet)
        expected = sign_l1_action(wallet, action, vault, NONCE, None, not testnet)
        transport.assert_called_once_with("/exchange", {
            "action": action, "nonce": NONCE, "signature": expected, "vaultAddress": vault, "expiresAfter": None,
        })
        signer.reset_mock()
        transport.reset_mock()

    # Valid equality, including a measured zero against a zero floor.
    for amount, floor in (("1000000", 1_000_000), (0, 0), ("0.0000", 0)):
        feed.update(ctx={"dayNtlVlm": amount}, floor=floor)
        receipt = open_order()
        assert receipt["order_ids"] == {"entry": "41", "stop": "42", "take_profit": "43"}
        verify_signed()

    feed["floor"] = 1
    assert "below" in open_order()["error"]
    signer.assert_not_called()
    transport.assert_not_called()
    for ctx in (None, {}, {"dayNtlVlm": "NaN"}, {"dayNtlVlm": "Infinity"}):
        feed["ctx"] = ctx
        assert open_order().get("liquidity_blocked") is True
        signer.assert_not_called()
        transport.assert_not_called()

    # Mainnet cannot opt out. Testnet may do so explicitly.
    feed["enabled"] = False
    if testnet:
        assert open_order()["entry_order_id"] == "41"
        verify_signed()
    else:
        assert open_order().get("liquidity_blocked") is True
        signer.assert_not_called()
        transport.assert_not_called()

    feed["enabled"] = True
    lookup = Mock(side_effect=AssertionError("an exit must never query public volume"))
    monkeypatch.setattr(liquidity, "fetch_asset_ctx", lookup)
    assert hl.close_position("BTC", 1, "sell", testnet=not testnet, vault_address=vault)["filled_size"] == 1
    verify_signed(close=True)
    lookup.assert_not_called()
