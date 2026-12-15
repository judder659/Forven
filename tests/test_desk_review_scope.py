"""Exercise the HTTP boundary with disposable sessions. No exchange calls."""
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from forven import daemon
from forven.api_domains import paper_control, trading
from forven.api_security import require_operator_access
from forven.routers import paper, strategies

SCOPE = "a" * 64
HEADER = "X-Forven-Account-Scope"


@pytest.fixture
def desk(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, list[str], dict]]:
    app = FastAPI()
    app.include_router(paper.router)
    app.include_router(strategies.router)
    app.dependency_overrides[require_operator_access] = lambda: None
    flags = {"compat_kind": "deployed", "account_scope": SCOPE}
    monkeypatch.setattr(paper_control, "_resolve_session", lambda sid: flags)
    monkeypatch.setattr(trading, "_resolve_exchange_testnet", lambda: True)
    monkeypatch.setattr(daemon, "account_scope", lambda testnet: SCOPE if testnet else "b" * 64)
    calls: list[str] = []

    def action(sid: str, **kwargs: object) -> dict:
        calls.append(sid)
        return {"id": sid}

    for name in ("close_paper_position", "partial_close_paper_position", "open_manual_position",
                 "adjust_stop_loss", "adjust_take_profit", "flip_position", "set_manual_pause"):
        monkeypatch.setattr(paper_control, name, action)
    with TestClient(app) as client:
        yield client, calls, flags


@pytest.mark.parametrize("path,body", [
    ("close-position", {}), ("partial-close", {"pct": 30}), ("open-position", {"direction": "long", "size": 1}),
    ("position/stop-loss", {"price": 4}), ("position/take-profit", {"price": 8}),
    ("flip", {}), ("position/auto-management", {"paused": True}),
])
def test_rejects_changed_wallet_before_dispatch(desk: tuple, path: str, body: dict) -> None:
    client, calls, flags = desk
    url = f"/api/paper/sessions/S1/{path}"
    for value in ("b" * 64, "paper", "", "invalid"):
        response = client.post(url, json=body, headers={HEADER: value})
        assert response.status_code == 409
        assert SCOPE not in response.text
    assert not calls
    assert client.post(url, json=body, headers={HEADER: SCOPE}).status_code == 200
    assert calls == ["S1"]


def test_same_balance_cannot_authorize_a_different_wallet_or_network(desk: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    client, calls, flags = desk
    flags["account_value"] = 500
    url = "/api/paper/sessions/S1/flip"
    flags["account_scope"] = "c" * 64
    assert client.post(url, headers={HEADER: SCOPE}).status_code == 409
    flags["account_scope"] = SCOPE
    monkeypatch.setattr(trading, "_resolve_exchange_testnet", lambda: False)
    assert client.post(url, headers={HEADER: SCOPE}).status_code == 409
    assert not calls


def test_paper_review_stays_paper_and_legacy_client_still_works(desk: tuple) -> None:
    client, calls, flags = desk
    flags["compat_kind"] = "paper"
    url = "/api/paper/sessions/S1/flip"
    assert client.post(url, headers={HEADER: SCOPE}).status_code == 409
    assert client.post(url, headers={HEADER: "paper"}).status_code == 200
    assert client.post(url).status_code == 200
    assert calls == ["S1", "S1"]


def test_ceiling_review_checks_routing_before_strategy_lookup(desk: tuple) -> None:
    client, _, _ = desk
    for value in ("b" * 64, "paper"):
        response = client.put("/api/strategies/S1/live-ceiling", json={"ceiling_usd": 100}, headers={HEADER: value})
        assert response.status_code == 409


def test_change_after_dispatch_cannot_reuse_review(desk: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    client, calls, _ = desk

    def delayed(session_id: str) -> dict:
        paper_control.verify_review_target(live=True)
        monkeypatch.setattr(daemon, "account_scope", lambda testnet: "c" * 64)
        paper_control.verify_review_target(live=True)
        calls.append(session_id)
        return {}

    monkeypatch.setattr(paper_control, "flip_position", delayed)
    response = client.post("/api/paper/sessions/S1/flip", headers={HEADER: SCOPE})
    assert response.status_code == 409
    assert not calls


def test_real_session_matches_daemon_until_same_network_wallet_switch(
    forven_db, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep real SQLite, routing resolution, session builder and request validation."""
    from forven.db import get_db, kv_set
    from forven.exchange import hyperliquid

    wallet = ["0x" + "1" * 40]
    monkeypatch.setattr(hyperliquid, "_configured_main_wallet", lambda: wallet[0])
    monkeypatch.setattr(trading, "_resolve_exchange_testnet", lambda: True)
    monkeypatch.setattr(daemon, "_LAST_BOOKS_ENABLED", False)
    monkeypatch.setattr(daemon, "get_account_value", lambda **kw: {
        "source": "exchange", "accountValue": 500, "withdrawable": 480,
    })
    with get_db() as db:
        db.execute("""INSERT INTO strategies (id, name, type, symbol, timeframe, params, stage, status, created_at, updated_at)
                      VALUES ('S99001','Desk fixture','rule_engine','BTC/USDT','15m','{}','live_graduated',
                              'live_graduated','2026-01-01','2026-01-01')""")
    app = FastAPI()
    app.include_router(paper.router)
    app.dependency_overrides[require_operator_access] = lambda: None
    calls: list[str] = []
    monkeypatch.setattr(paper_control, "flip_position", lambda sid: calls.append(sid) or {"id": sid})

    def sync() -> str:
        state: dict = {}
        raw = daemon._book_aware_account_value(testnet=True)
        assert raw and raw["accountValue"] == 500
        daemon._persist_exchange_account_snapshot(state, raw, testnet=True)
        kv_set("daemon_state", state)
        return raw["account_scope"]

    first = sync()
    with TestClient(app) as client:
        session = client.get("/api/paper/sessions/S99001").json()
        assert session["account_scope"] == first and session["account_value"] == 500
        assert wallet[0] not in str(session)
        url = "/api/paper/sessions/S99001/flip"
        assert client.post(url, headers={HEADER: first}).status_code == 200
        wallet[0] = "0x" + "2" * 40
        assert client.post(url, headers={HEADER: first}).status_code == 409
        second = sync()
        assert first != second
        assert client.post(url, headers={HEADER: first}).status_code == 409
        assert client.post(url, headers={HEADER: second}).status_code == 200
        assert calls == ["S99001", "S99001"]
