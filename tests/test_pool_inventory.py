"""Pin known callers and exercise the actual final write boundaries without credentials."""

from __future__ import annotations

import ast
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest

from forven.exchange import hyperliquid as hl
from forven.exchange import propr, subaccounts

PUBLIC_METHODS = {
    "market_order": ("BTC", "buy", 0.001),
    "limit_order": ("BTC", "buy", 0.001, 100000),
    "cancel_order": ("BTC", 1),
    "place_protective_stop": ("BTC", "long", 0.001, 95000),
    "place_take_profit": ("BTC", "long", 0.001, 110000),
    "close_position": ("BTC", 0.001),
    "set_leverage": ("BTC", 1),
}

# A new caller is an explicit review item, even where the SDK is already guarded.
ORDER_CALLERS = {
    "api_domains/paper_control.py",
    "api_domains/trading.py",
    "bot_factory/live_exec.py",
    "exchange/risk.py",
    "live_netting.py",
    "propr_mirror.py",
    "routers/propr.py",
    "scanner.py",
    "testnet_harness.py",
    "trading_smoke.py",
}


def test_inventory_covers_callers_and_signed_sdk_sinks() -> None:
    root = Path(__file__).resolve().parents[1] / "forven"
    watched = set(PUBLIC_METHODS) | {
        "cancel_all_orders",
        "_execute_direct",
        "create_order",
        "create_orders",
        "create_market_order",
        "create_limit_order",
        "cancel_orders",
    }
    callers = set()
    sinks = set()
    imports = set()
    aliases = set()
    # Public data acquisition has its own unrelated get_exchange and _submit.
    for p in root.rglob("*.py"):
        name = p.relative_to(root).as_posix()
        if name.startswith("strategies/custom/"):
            continue
        raw = p.read_text(encoding="utf-8-sig")
        if not any(
            k in raw
            for k in watched
            | {"hyperliquid.exchange", "exchange.", "hyperliquid import"}
        ):
            continue
        tree = ast.parse(raw)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any(
                x.name == "hyperliquid.exchange" for x in node.names
            ):
                imports.add(name)
            if isinstance(node, ast.ImportFrom):
                if node.module == "hyperliquid.exchange" or (
                    node.module == "hyperliquid"
                    and any(x.name == "exchange" for x in node.names)
                ):
                    imports.add(name)
                aliases.update(
                    (name, x.name, x.asname)
                    for x in node.names
                    if x.name in watched and x.asname
                )
            if isinstance(node, ast.Call):
                method = getattr(node.func, "attr", None) or getattr(
                    node.func, "id", None
                )
                if method in watched:
                    callers.add(name)
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "exchange"
                and node.attr
                in {
                    "create_sub_account",
                    "sub_account_transfer",
                    "usd_class_transfer",
                    "bulk_orders",
                    "bulk_cancel",
                    "order",
                    "cancel",
                    "market_open",
                    "market_close",
                    "update_leverage",
                    "modify_order",
                    "bulk_modify_orders",
                    "usd_transfer",
                    "schedule_cancel",
                    "cancel_by_cloid",
                }
            ):
                sinks.add((name, node.attr))
    assert aliases == {
        ("trading_smoke.py", method, "_" + method)
        for method in ("market_order", "close_position", "cancel_all_orders")
    }
    assert callers == ORDER_CALLERS
    assert imports == {"exchange/hyperliquid.py"}
    assert sinks == {
        ("exchange/hyperliquid.py", op)
        for op in ("bulk_orders", "cancel", "order", "update_leverage")
    } | {
        ("exchange/subaccounts.py", op)
        for op in ("create_sub_account", "sub_account_transfer", "usd_class_transfer")
    }


@pytest.mark.parametrize("adapter", [hl, propr])
@pytest.mark.parametrize("method", PUBLIC_METHODS)
def test_order_routes_fail_before_any_signer_or_network(
    monkeypatch: pytest.MonkeyPatch, adapter: ModuleType, method: str
) -> None:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    monkeypatch.setattr(hl, "_get_creds", lambda: pytest.fail("read signing key"))
    monkeypatch.setattr(propr, "get_api_key", lambda: pytest.fail("read mirror key"))
    with pytest.raises(RuntimeError, match="pool_owner_required"):
        getattr(adapter, method)(*PUBLIC_METHODS[method])


@pytest.mark.parametrize("mode", ["pool", "bad"])
def test_unguarded_factory_smoke_mirror_and_subaccount_calls_denied(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", mode)
    effects = [
        hl.get_exchange,
        hl.cancel_all_orders,
        lambda: subaccounts.create_subaccount("bots"),
        lambda: subaccounts.class_transfer(None, 10, to_perp=True),
        lambda: subaccounts.transfer("bots", 10, deposit=False),
        lambda: propr._request("POST", "/orders", breaker=Mock()),
        lambda: propr._request("PUT", "/margin-config", breaker=Mock()),
        lambda: propr._request("DELETE", "/orders/1", breaker=Mock()),
    ]
    for effect in effects:
        with pytest.raises(RuntimeError, match="owner_required|allocator_unavailable"):
            effect()


def test_mirror_retry_loses_permission(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "compare")
    monkeypatch.setattr(propr, "get_api_key", lambda: "fake")
    monkeypatch.setattr(propr, "get_base_url", lambda: "https://invalid.invalid")
    post = Mock(return_value=Mock(status_code=503))
    monkeypatch.setattr(propr.requests, "request", post)
    monkeypatch.setattr(
        propr.time,
        "sleep",
        lambda _: monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool"),
    )
    with pytest.raises(RuntimeError, match="pool_owner_required"):
        propr._request("POST", "/orders", breaker=Mock())
    assert post.call_count == 1


def test_only_the_fenced_gateway_can_call_the_l1_signer_or_exchange() -> None:
    root = Path(__file__).resolve().parents[1] / "forven"
    seen = {}
    for p in root.rglob("*.py"):
        name = p.relative_to(root).as_posix()
        if name.startswith("strategies/custom/"):
            continue
        raw = p.read_text(encoding="utf-8-sig")
        if not any(
            needle in raw
            for needle in ("sign_l1_action", "/exchange", "pool_live.gateway")
        ):
            continue
        for x in ast.walk(ast.parse(raw)):
            if (
                isinstance(x, ast.ImportFrom)
                and x.module == "hyperliquid.utils.signing"
                and any(n.name == "sign_l1_action" for n in x.names)
            ):
                seen.setdefault("signer", []).append(name)
            if (
                isinstance(x, ast.Constant)
                and isinstance(x.value, str)
                and (
                    x.value == "/exchange"
                    or "hyperliquid.xyz/exchange" in x.value
                    or "hyperliquid-testnet.xyz/exchange" in x.value
                )
            ):
                seen.setdefault("transport", []).append(name)
            if (
                isinstance(x, ast.ImportFrom)
                and x.module == "forven.exchange.pool_live.gateway"
            ):
                assert name.startswith("exchange/pool_live/")
    expected = ["exchange/pool_live/gateway.py"]
    assert seen == {"signer": expected, "transport": expected}
