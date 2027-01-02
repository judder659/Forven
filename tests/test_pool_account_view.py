"""Disarmed R8 installation. Mock HTTP transport only, no exchange credentials."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import Response

from forven import db
from forven.exchange import hyperliquid as hl
from forven.portfolio import pool_account as view, pool_status
from forven.portfolio.ledger import Conflict
from forven.routers.portfolio import pool_account_readback, pool_status_readback

OWNER = "0x" + "1" * 40
AGENT = "0x" + "2" * 40
SETTINGS = dict(
    hyperliquid_testnet=False, hyperliquid_wallet=OWNER, hyperliquid_api_address=AGENT
)
T = 1_780_000_000_000


@pytest.fixture
def account(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    for k, v in dict(
        FORVEN_ALLOW_MAINNET="0",
        FORVEN_POOL_ACCOUNT_VIEW="1",
        FORVEN_ALLOCATION_MODE="pool",
        FORVEN_POOL_NETWORK="mainnet",
    ).items():
        monkeypatch.setenv(k, v)
    for k in ("TRUST_ID", "PACKET_ID", "STATUS_DIR"):
        monkeypatch.delenv("FORVEN_POOL_" + k, raising=False)
    db.kv_set("forven:settings", SETTINGS)
    state: dict[str, Any] = dict(
        clearinghouseState=dict(
            time=T,
            assetPositions=[],
            marginSummary=dict(totalMarginUsed="0.0", totalNtlPos="0"),
        ),
        userAbstraction="unifiedAccount",
        openOrders=[],
        frontendOpenOrders=[],
        spotClearinghouseState=dict(
            balances=[dict(coin="USDC", total="303.1245", hold="0.01")]
        ),
        userFillsByTime=[
            dict(
                coin="BTC",
                px="90121",
                sz="0.1",
                time=T - 3,
                side="A",
                dir="Close Long",
                closedPnl="2.001",
                fee="0.023",
                feeToken="USDC",
                hash="never sent to UI",
            )
        ],
        calls=[],
        now=T,
    )

    def request(r: httpx.Request) -> httpx.Response:
        assert (
            r.url == httpx.URL("https://api.hyperliquid.xyz/info")
            and r.method == "POST"
        )
        payload = json.loads(r.content)
        assert payload["user"] == OWNER and payload["type"] in view.WEIGHTS
        assert set(payload) <= {"type", "user", "startTime"}
        state["calls"].append(payload["type"])
        data = state[payload["type"]]
        if callable(data):
            data = data()
        return httpx.Response(200, json=data)

    monkeypatch.setattr(
        view.wire,
        "tls_client",
        lambda: httpx.Client(transport=httpx.MockTransport(request)),
    )
    monkeypatch.setattr(view.wire, "utc_ms", lambda: state["now"])
    budget = view.wire.Budget(view.wire.utc_ms)
    monkeypatch.setattr(view, "BUDGET", budget)
    monkeypatch.setattr(view.account_info, "BUDGET", budget)
    monkeypatch.setattr(view, "_recent", None)
    monkeypatch.setattr(
        hl, "_get_creds", lambda: pytest.fail("no private credentials on a public read")
    )
    return state


def test_signed_status_requires_posix_without_local_fallback(
    account: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("FORVEN_POOL_STATUS_DIR", str(tmp_path))
    monkeypatch.setenv("FORVEN_POOL_TRUST_ID", "trust")
    monkeypatch.setenv("FORVEN_POOL_PACKET_ID", "packet")
    monkeypatch.setenv("FORVEN_API_KEY", "sample-reader")
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "sample-operator")
    monkeypatch.setattr(pool_status, "os", SimpleNamespace(name="nt", environ=os.environ, getenv=os.getenv))
    response = Response()
    result = pool_status_readback(response)
    assert response.headers["Cache-Control"] == "no-store, private"
    assert result["reason"] == "unsupported_service_host"
    assert not result["verified"] and not result["activation_allowed"]
    assert result["current"] is None and result["valid_ms"] == 0
    assert "read_only_network" not in result and account["calls"] == []


def test_redacted_readback_no_activation_or_signer(account: dict[str, Any]) -> None:
    r = Response()
    result = pool_account_readback(r)
    assert result["positions"] == [] and result["orders"] == []
    assert result["cash"] == dict(total="303.1245", hold="0.01")
    assert result["fills"][0]["realized"] == "2.001"
    assert "no-store" in r.headers["Cache-Control"]
    assert result["activation_allowed"] is False and all(
        secret not in json.dumps(result) for secret in (OWNER, AGENT, "never sent")
    )
    status = pool_status.snapshot()
    assert (
        status["read_only_network"] == "mainnet"
        and not status["verified"]
        and status["current"] is None
    )
    account["now"] += 1_000
    assert view.snapshot()["valid_ms"] == 29_000 and len(account["calls"]) == 6
    assert hl.get_positions(False)["positions"] == []
    assert hl.get_open_orders(False) == []
    assert len(account["calls"]) == 9
    with pytest.raises(RuntimeError, match="pool_owner_required"):
        hl.get_exchange(False)
    with pytest.raises(RuntimeError, match="pool_owner_required"):
        hl.market_order("BTC", "buy", 0.001, testnet=False)


@pytest.mark.parametrize(
    ("k", "value"),
    [
        ("FORVEN_ALLOW_MAINNET", "1"),
        ("FORVEN_POOL_ACCOUNT_VIEW", "0"),
        ("FORVEN_ALLOCATION_MODE", "compare"),
        ("FORVEN_POOL_NETWORK", "invalid"),
        ("FORVEN_POOL_TRUST_ID", "any"),
        ("FORVEN_POOL_PACKET_ID", "any"),
        ("FORVEN_POOL_STATUS_DIR", "missing"),
    ],
)
def test_never_falls_back_on_signed_deployment(
    account: dict[str, Any], monkeypatch: pytest.MonkeyPatch, k: str, value: str
) -> None:
    monkeypatch.setenv(k, value)
    assert (
        not view.local_network() and "read_only_network" not in pool_status.snapshot()
    )
    with pytest.raises(Conflict):
        view.snapshot()
    assert account["calls"] == []


@pytest.mark.parametrize(
    "change",
    [
        dict(hyperliquid_testnet=True),
        dict(hyperliquid_testnet=None),
        dict(hyperliquid_wallet=AGENT),
        dict(hyperliquid_wallet=""),
        dict(live_books_enabled=True),
        dict(hyperliquid_named_wallets={"other": AGENT}),
    ],
)
def test_unsupported_scope_never_serves_cached_data(
    account: dict[str, Any], change: dict[str, Any]
) -> None:
    view.snapshot()
    db.kv_set("forven:settings", SETTINGS | change)
    with pytest.raises(Conflict):
        view.snapshot()
    assert len(account["calls"]) == 6


def test_changed_during_read(account: dict[str, Any]) -> None:
    def change() -> list[Any]:
        db.kv_set(
            "forven:settings", SETTINGS | dict(hyperliquid_wallet="0x" + "3" * 40)
        )
        return []

    account["userFillsByTime"] = change
    with pytest.raises(Conflict, match="wallet_changed"):
        view.snapshot()


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"assetPositions": []},
        {"error": "fail"},
        {
            "assetPositions": [],
            "time": T - 60_000,
            "marginSummary": {"totalNtlPos": "0", "totalMarginUsed": "0"},
        },
        {
            "assetPositions": [],
            "time": T,
            "marginSummary": {"totalNtlPos": "100", "totalMarginUsed": "3"},
        },
    ],
)
def test_unverified_positions_never_appear_flat(
    account: dict[str, Any], bad: Any
) -> None:
    account["clearinghouseState"] = bad
    output = view.snapshot()
    assert (
        output["positions"] is None
        and output["margin"] is None
        and output["orders"] == []
    )
    assert output["cash"]["total"] == "303.1245"
    with pytest.raises(RuntimeError, match="idle shared-capital"):
        hl.get_positions(False)


def test_observation_never_adopts_or_repairs_exposure(account: dict[str, Any]) -> None:
    account["clearinghouseState"]["assetPositions"] = [
        {
            "position": {
                "szi": "-2.1",
                "coin": "XYZ",
                "entryPx": "14",
                "positionValue": "29.4",
                "unrealizedPnl": "0",
            }
        }
    ]
    account["clearinghouseState"]["marginSummary"]["totalNtlPos"] = "29.4"
    account["openOrders"] = [dict(oid=1, coin="XYZ")]
    account["frontendOpenOrders"] = [
        dict(
            oid=1,
            coin="XYZ",
            side="B",
            sz="2.1",
            limitPx="12",
            isTrigger=True,
            triggerPx="13",
            reduceOnly=True,
        )
    ]
    observed = view.snapshot()
    assert (
        observed["positions"][0]["side"] == "short"
        and observed["orders"][0]["reduce_only"]
    )
    for fn in (hl.get_positions, hl.get_open_orders):
        with pytest.raises(RuntimeError, match="idle shared-capital"):
            fn(False)


def test_independent_unknowns(account: dict[str, Any]) -> None:
    account["openOrders"] = [dict(oid=2, coin="ABC")]
    account["spotClearinghouseState"] = dict(balances=[])
    account["userFillsByTime"] = dict(error="unknown")
    r = view.snapshot()
    assert (
        r["positions"] == []
        and r["orders"] is None
        and r["fills"] is None
        and r["cash"] is None
    )
    with pytest.raises(RuntimeError):
        hl.get_open_orders(False)


def test_no_legacy_reconcile_when_local_claim_remains(
    account: dict[str, Any], forven_db: Path
) -> None:
    with sqlite3.connect(forven_db) as c:
        c.execute(
            "INSERT INTO trades(id,strategy,asset,direction,status,execution_type) VALUES('mock','model','XYZ','LONG','PENDING_OPEN','live')"
        )
    with pytest.raises(RuntimeError):
        hl.get_positions(False)
    assert not account["calls"]
    assert view.snapshot()["positions"] == []


def test_unified_cash_is_never_added_to_the_perp_value_or_used_for_authority(
    account: dict[str, Any],
) -> None:
    a = account["spotClearinghouseState"]
    a["balances"] = [dict(coin="USDC", total="1004.395633", hold="0", token=0)]
    a["tokenToAvailableAfterMaintenance"] = [[0, "1004.395633"]]
    state = account["clearinghouseState"]
    state["marginSummary"]["accountValue"] = "913"
    state["withdrawable"] = "913"
    wallet = view.Wallet("mainnet", OWNER)
    result = view.observe(wallet, T)
    assert (
        result["account_mode"] == "unified" and result["screen_equity"] == "1004.395633"
    )
    assert view._screen_equity("standard", state, a) == "913"
    assert "screen_equity" not in view.snapshot()
    assert view._screen_equity("unknown", state, a) is None
    a["balances"][0]["hold"] = "5"
    assert view.observe(wallet, T)["screen_equity"] is None
    a["balances"][0]["hold"] = "0"
    a["tokenToAvailableAfterMaintenance"] = [[0, "1004.4"]]
    assert view.observe(wallet, T)["screen_equity"] is None
    a["tokenToAvailableAfterMaintenance"] = [[0, "1004.395633"], [0, "1004.395633"]]
    assert view.observe(wallet, T)["screen_equity"] is None


@pytest.mark.parametrize(
    "mode", [None, "", "future", [], "portfolioMargin", {"error": True}]
)
def test_unknown_account_never_loses_the_independent_readback(
    account: dict[str, Any], mode: Any
) -> None:
    account["userAbstraction"] = mode
    data = view.snapshot()
    assert data["account_mode"] not in ("standard", "unified")
    assert data["cash"]["total"] == "303.1245" and data["positions"] == []
    assert data["activation_allowed"] is False


def test_market_read_is_bounded_per_wallet_and_never_edits_margin(
    account: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.portfolio import pool_markets
    from forven.routers.portfolio import pool_account_markets

    def request(r: httpx.Request) -> httpx.Response:
        p = json.loads(r.content)
        assert r.url == httpx.URL("https://api.hyperliquid.xyz/info")
        assert p == {"type": "activeAssetData", "user": OWNER, "coin": p["coin"]}
        asset = p["coin"]
        account["calls"].append(asset)
        return httpx.Response(
            200,
            json={
                "user": OWNER if asset != "SOL" else AGENT,
                "coin": asset,
                "leverage": (
                    {"type": "cross", "value": 10}
                    if asset == "LTC"
                    else {"type": "isolated", "value": 1}
                ),
            },
        )

    monkeypatch.setattr(
        view.wire,
        "tls_client",
        lambda: httpx.Client(transport=httpx.MockTransport(request)),
    )
    monkeypatch.setattr(pool_markets, "_cached", None)
    roster = {"BTC": ("1",), "LTC": ("1",), "SOL": ("1",)}
    monkeypatch.setattr(pool_markets, "targets", lambda c: roster)
    resp = Response()
    a = pool_account_markets(resp)
    assert a["activation_allowed"] is False and OWNER not in json.dumps(a)
    assert "no-store" in resp.headers["Cache-Control"]
    assert [r["issues"] for r in a["rows"]] == [
        ["isolated_proof_required"],
        ["above_limit", "leverage_review"],
        ["unverified"],
    ]
    assert a["rows"][2]["leverage"] is None
    account["now"] += 500
    assert pool_markets.snapshot()["valid_ms"] == 119500
    assert len(account["calls"]) == 3
    roster.pop("SOL")
    assert len(pool_markets.snapshot()["rows"]) == 2
    assert len(account["calls"]) == 5
    db.kv_set("forven:settings", SETTINGS | dict(live_books_enabled=True))
    with pytest.raises(Conflict):
        pool_markets.snapshot()


def test_market_rate_limit_preserves_recovery_reads(account: dict[str, Any]) -> None:
    from forven.portfolio import pool_markets

    view.BUDGET.take(630)
    with pytest.raises(Conflict, match="cooling_down"):
        pool_markets.inspect(view.Wallet("mainnet", OWNER), {"ETH": ("1",)})
    with pytest.raises(Conflict, match="scope_unsupported"):
        pool_markets.inspect(view.Wallet("mainnet", OWNER), {"bad/submitted": ("1",)})
    assert not account["calls"]
