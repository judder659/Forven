"""A wallet action must use the routes the operator actually reviewed."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
from threading import Event
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from forven import db
from forven.exchange import hyperliquid, subaccounts

MASTER = "0x" + "a" * 40
SUB = "0x" + "b" * 40
OTHER = "0x" + "c" * 40
SETTINGS = {
    "hyperliquid_testnet": True,
    "hyperliquid_wallet": MASTER,
    "hyperliquid_named_wallets": {"research": SUB},
}
ACTION = "/api/wallets/class-transfer"


@pytest.fixture
def client(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from forven.routers import system, wallets

    app = FastAPI()
    app.include_router(wallets.router)
    app.include_router(system.router)
    db.kv_set("forven:settings", SETTINGS)
    # Exercise the complete HTTP routes without an exchange connection.
    monkeypatch.setattr(subaccounts, "_trading_client", Mock(side_effect=ValueError("offline")))
    return TestClient(app)


def _scope(client: TestClient) -> str:
    response = client.get("/api/wallets?light=true")
    assert response.status_code == 200
    return response.json()["wallet_scope"]


def test_light_and_full_review_cover_the_same_public_route(client: TestClient) -> None:
    scope = _scope(client)
    full = client.get("/api/wallets").json()
    assert scope and full["wallet_scope"] == scope
    assert full["testnet"] is True
    db.kv_set("forven:settings", {**SETTINGS, "initial_capital": 200, "hyperliquid_wallet": MASTER.upper()})
    assert _scope(client) == scope


@pytest.mark.parametrize("change", [
    {"hyperliquid_wallet": OTHER}, {"hyperliquid_testnet": False}, {"hyperliquid_api_address": SUB},
    {"hyperliquid_named_wallets": {"research": OTHER}}, {"hyperliquid_long_book_address": OTHER},
    {"hyperliquid_short_book_address": OTHER},
])
def test_stale_wallet_review_never_moves_funds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, change: dict,
) -> None:
    move = Mock(return_value={"status": "ok"})
    monkeypatch.setattr(subaccounts, "class_transfer", move)
    token = _scope(client)
    db.kv_set("forven:settings", {**SETTINGS, **change})
    result = client.post(ACTION, json={"amount_usd": 250, "expected_wallet_scope": token})
    assert result.status_code == 409 and "refresh" in result.json()["detail"].lower()
    move.assert_not_called()


@pytest.mark.parametrize(("method", "path", "action", "payload"), [
    ("POST", "register", "register_wallet", {"label": "other", "address": OTHER}),
    ("POST", "subaccounts", "create_subaccount", {"name": "other"}),
    ("POST", "research/transfer", "transfer", {"amount_usd": 10, "direction": "withdraw"}),
    ("POST", "class-transfer", "class_transfer", {"amount_usd": 10, "wallet": "research"}),
    ("DELETE", "research", "remove_wallet", {}),
])
def test_all_actions_require_a_current_review(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, method: str, path: str, action: str, payload: dict,
) -> None:
    target = Mock(return_value={"status": "ok"})
    monkeypatch.setattr(subaccounts, action, target)
    url = f"/api/wallets/{path}"
    for token in (None, "outdated", _scope(client)):
        review = {"expected_wallet_scope": token} if token else {}
        result = client.request(method, url, **(
            {"params": review} if method == "DELETE" else {"json": {**payload, **review}}
        ))
        if token in (None, "outdated"):
            assert result.status_code == 409
            target.assert_not_called()
        else:
            assert result.status_code == 200
            target.assert_called_once()


def test_wallet_read_cannot_label_earlier_balances_with_a_new_network(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def switch_while_reading() -> None:
        db.kv_set("forven:settings", {**SETTINGS, "hyperliquid_testnet": False})
        raise ValueError("offline")

    monkeypatch.setattr(subaccounts, "_trading_client", switch_while_reading)
    assert client.get("/api/wallets").status_code == 409
    assert client.get("/api/wallets?light=true").json()["testnet"] is False


def test_inflight_action_pins_routes_without_holding_database_writer(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, finish = Event(), Event()

    def move(wallet: str | None, amount: float, *, to_perp: bool) -> dict:
        started.set()
        assert finish.wait(10)
        return {"status": "ok"}

    monkeypatch.setattr(subaccounts, "class_transfer", move)
    body = {"amount_usd": 5, "expected_wallet_scope": _scope(client)}
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(client.post, ACTION, json=body)
        try:
            assert started.wait(5)
            with db.kv_write_scope(timeout_seconds=0.1):
                db.kv_set("heartbeat", 1)
            assert client.put("/api/settings/hyperliquid", json={"use_testnet": False}).status_code == 409
            assert client.put("/api/settings/risk", json={"hyperliquid_long_book_address": OTHER}).status_code == 409
            assert client.post("/api/settings/reset").status_code == 409
            assert client.put("/api/settings/risk", json={"max_drawdown_pct": 12}).status_code == 200
            assert client.post(ACTION, json=body).status_code == 409
        finally:
            finish.set()
        assert request.result().status_code == 200
    assert client.put("/api/settings/hyperliquid", json={"use_testnet": False}).status_code == 200
    assert client.post(ACTION, json=body).status_code == 409


def test_a_different_owner_cannot_appear_inside_a_review(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock = Mock(return_value=(None, None, OTHER, True))
    monkeypatch.setattr(subaccounts, "_trading_client", mock)
    assert client.get("/api/wallets").status_code == 409


def test_wallet_picker_reuses_its_local_connection(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    connect = Mock(wraps=db._connect_db)
    monkeypatch.setattr(db, "_connect_db", connect)
    assert _scope(client)
    assert connect.call_count == 1


@pytest.mark.parametrize("change", [
    {"account_scope": "different"}, {"network": "mainnet"}, {"degraded": True},
    {"synced_at": "2000-01-01T00:00:00Z"}, {"synced_at": None},
    {"books": {"research": "NaN"}}, {"books": {"research": True}}, {},
])
def test_equity_requires_a_current_snapshot_for_this_route(
    client: TestClient, change: dict,
) -> None:
    from forven.daemon import account_scope

    account = {
        "account_scope": account_scope(True), "network": "testnet", "source": "books_aggregate",
        "synced_at": db._now(), "books": {"research": 360}, "degraded": False,
    }
    db.kv_set("daemon_state", {"exchange_account": {**account, **change}})
    response = client.get("/api/wallets")
    assert response.status_code == 200
    wallet = response.json()["registered"][0]
    assert wallet["equity_usd"] == (None if change else 360)
    assert wallet["perp_usd"] is None


def test_registry_keeps_the_account_set_while_exchange_orders_are_outstanding(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.daemon import account_scope

    db.kv_set("forven:settings", {**SETTINGS, "hyperliquid_testnet": False})
    db.kv_set("daemon_state", {
        "recovery_active": False, "recovery_status": "ok", "recovery_network": "mainnet",
        "recovery_open_order_count": 1, "last_reconcile_scope": account_scope(False),
    })
    create = Mock(side_effect=AssertionError("Check routing before submitting to the exchange"))
    monkeypatch.setattr(subaccounts, "create_subaccount", create)
    review = {"expected_wallet_scope": _scope(client)}
    assert client.post("/api/wallets/subaccounts", json={**review, "name": "other"}).status_code == 409
    assert client.post("/api/wallets/register", json={**review, "label": "other", "address": OTHER}).status_code == 409
    assert client.delete("/api/wallets/research", params=review).status_code == 409
    create.assert_not_called()
    assert _scope(client) == review["expected_wallet_scope"]


def test_signer_hold_is_a_conflict_and_does_not_block_local_registry(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    exchange = Mock(side_effect=AssertionError("Do not contact a venue under a signer hold"))
    monkeypatch.setattr(hyperliquid, "get_exchange", exchange)
    review = {"expected_wallet_scope": _scope(client)}
    for path, payload in (
        ("subaccounts", {"name": "other"}), ("class-transfer", {"amount_usd": 2}),
        ("research/transfer", {"amount_usd": 3}),
    ):
        response = client.post(f"/api/wallets/{path}", json={**payload, **review})
        assert response.status_code == 409
    exchange.assert_not_called()
    assert client.post("/api/wallets/register", json={**review, "label": "other", "address": OTHER}).status_code == 200
    assert _scope(client) != review["expected_wallet_scope"]


@pytest.mark.parametrize("operation", ["seed", "risk", "ui"])
def test_unrelated_edits_preserve_the_external_account_source(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    from forven import api_core

    db.kv_set("forven:settings", {})
    monkeypatch.setattr(hyperliquid, "_load_creds_from_env", lambda: {"HL_WALLET_ADDRESS": MASTER, "USE_TESTNET": "false"})
    scope = _scope(client)
    assert client.get("/api/wallets?light=true").json()["testnet"] is False
    if operation == "seed":
        api_core.seed_default_research_settings()
    else:
        changes = (
            {"max_drawdown_pct": 12} if operation == "risk"
            else {"setup_wizard_completed_at": "2026-04-23T12:34:56Z"}
        )
        response = client.put(f"/api/settings/{operation}", json=changes)
        assert response.status_code == 200
        assert "hyperliquid_testnet" not in response.json()
    assert "hyperliquid_testnet" not in db.kv_get("forven:settings")
    assert _scope(client) == scope
    assert hyperliquid._configured_main_wallet() == MASTER


def test_explicit_network_edit_must_not_mask_an_external_account_during_recovery(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db.kv_set("forven:settings", {})
    db.kv_set("daemon_state", {"recovery_active": True, "recovery_requires_operator": True})
    monkeypatch.setattr(hyperliquid, "_load_creds_from_env", lambda: {"HL_WALLET_ADDRESS": MASTER, "USE_TESTNET": "false"})
    scope = _scope(client)
    assert client.put("/api/settings/hyperliquid", json={"use_testnet": True}).status_code == 409
    assert _scope(client) == scope


@pytest.mark.parametrize("remove", [False, True], ids=["register", "remove"])
@pytest.mark.parametrize("conflict", [False, True], ids=["risk_edit", "route_edit"])
def test_registry_merges_the_latest_settings_and_rejects_reused_labels(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, remove: bool, conflict: bool,
) -> None:
    from forven import api_core

    # Hold a separate writer across the review and wait for an actual write
    # attempt from the registry. Both readers initially see the old settings.
    attempted = Event()
    connect = db._connect_db

    def trace(timeout: float, isolation_level: str | None = "") -> sqlite3.Connection:
        conn = connect(timeout, isolation_level)
        conn.set_trace_callback(lambda sql: attempted.set() if sql.startswith("BEGIN") else None)
        return conn

    review = {"expected_wallet_scope": _scope(client)}
    with ThreadPoolExecutor(max_workers=1) as pool:
        with api_core._SETTINGS_MUTATION_LOCK, db.kv_write_scope():
            api_core._apply_settings_section("risk", {"max_drawdown_pct": 12})
            updated = db.kv_get("forven:settings")
            assert updated["max_drawdown_pct"] == 12
            assert any(item["id"] == "risk.max_drawdown_pct" for item in updated["audit_log"])
            if conflict:
                updated["hyperliquid_named_wallets"] = {"research": OTHER}
                db.kv_set("forven:settings", updated)
            monkeypatch.setattr(db, "_connect_db", trace)
            if remove:
                result = pool.submit(client.delete, "/api/wallets/research", params=review)
            else:
                result = pool.submit(client.post, "/api/wallets/register", json={
                    **review, "label": "other", "address": OTHER,
                })
            assert attempted.wait(5)
        response = result.result(timeout=5)

    if conflict:
        assert response.status_code == 409
        assert db.kv_get("forven:settings") == updated
    else:
        assert response.status_code == 200
        expected = {} if remove else {"research": SUB, "other": OTHER}
        assert db.kv_get("forven:settings") == {**updated, "hyperliquid_named_wallets": expected}


@pytest.mark.parametrize("source", ["settings", "invalid_setting", "environment", "invalid_environment"])
def test_live_wallet_cannot_issue_or_reuse_a_review_on_an_unconfirmed_network(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "live")
    # Confirmed Mainnet and the old unconfirmed fallback have the same wallet,
    # network and books, so comparing their fingerprints alone is insufficient.
    saved = {k: v for k, v in SETTINGS.items() if k != "hyperliquid_testnet"}
    if source.endswith("environment"):
        saved.pop("hyperliquid_wallet")
        creds = {"HL_WALLET_ADDRESS": MASTER, "USE_TESTNET": "false"}
        monkeypatch.setattr(hyperliquid, "_load_creds_from_env", lambda: creds)
        db.kv_set("forven:settings", saved)
    else:
        db.kv_set("forven:settings", {**saved, "hyperliquid_testnet": False})
    scope = _scope(client)
    assert scope and client.get("/api/settings").json()["risk_effective"]["on_mainnet"] is True
    if source.endswith("environment"):
        creds.pop("USE_TESTNET")
        if source == "invalid_environment":
            creds["USE_TESTNET"] = "unknown"
    elif source == "invalid_setting":
        saved["hyperliquid_testnet"] = "unknown"
    db.kv_set("forven:settings", saved)
    sign = Mock(return_value={"status": "stub"})
    monkeypatch.setattr(subaccounts, "class_transfer", sign)
    response = client.post(ACTION, json={"expected_wallet_scope": scope, "amount_usd": 2})
    assert response.status_code == 409
    sign.assert_not_called()
    for light in ("true", "false"):
        result = client.get(f"/api/wallets?light={light}").json()
        assert not result.get("wallet_scope") and result.get("testnet") is None
        assert not result["can_transfer"] and "network" in result["discovery_error"].lower()
        if source.endswith("environment"):
            assert "FORVEN_HL_USE_TESTNET" in result["discovery_error"]
            assert "restart" in result["discovery_error"].lower()
            assert "Exchange settings" not in result["discovery_error"]
        else:
            assert "Exchange settings" in result["discovery_error"]
            assert "FORVEN_HL_USE_TESTNET" not in result["discovery_error"]
        assert result["registered"][0]["address"] == SUB
    subaccounts._trading_client.assert_not_called()
    settings = client.get("/api/settings").json()
    assert settings["hyperliquid_testnet"] is None
    report = settings["risk_effective"]
    assert report["on_mainnet"] is None
    assert "locked" in report
    assert db.kv_get("forven:settings") == saved
