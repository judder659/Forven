"""Exercise desk confirmations against a disposable SQLite ledger."""
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from forven.api_domains import paper_control
from forven.api_security import require_operator_access
from forven.db import get_db, get_recent_trades, kv_set
from forven.routers import paper

URL = "/api/paper/sessions/S99001"
HEADER = "X-Forven-Position-Review"
SCOPE = {"X-Forven-Account-Scope": "paper"}


@pytest.fixture
def desk(forven_db) -> Iterator[TestClient]:
    with get_db() as db:
        db.execute("""INSERT INTO strategies (id, name, type, symbol, timeframe, params, stage, status, created_at, updated_at)
                      VALUES ('S99001','Review','rule_engine','BTC/USDT','15m','{}','paper',
                              'paper','2026-01-01','2026-01-01')""")
        db.execute("""INSERT INTO trades (id, strategy, strategy_id, asset, direction, entry_price, size,
                       status, execution_type, signal_data, opened_at)
                      VALUES ('original','S99001','S99001','BTC','long',100,2,
                              'OPEN','paper','{}','2026-01-02')""")
    app = FastAPI()
    app.include_router(paper.router)
    app.dependency_overrides[require_operator_access] = lambda: None
    with TestClient(app) as client:
        yield client


def test_old_open_position_survives_history_cap(desk: TestClient) -> None:
    with get_db() as db:
        db.executemany("""INSERT INTO trades (id, strategy, asset, direction, entry_price, size, status, opened_at)
                          VALUES (?, 'other','ETH','long',10,1,'CLOSED','2026-02-01')""",
                       [(f"other-{i}",) for i in range(5001)])
    assert len(get_recent_trades(5)) == 5
    assert [p["id"] for p in desk.get(URL).json()["positions"]] == ["original"]
    assert desk.post(URL + "/open-position", headers=SCOPE, json={"direction": "long", "size": 1}).status_code == 409


@pytest.mark.parametrize("change", [
    "id = 'replacement'", "size = 1", "direction = 'short'", "entry_price = 99", "status = 'CLOSED'",
    """signal_data = '{"stop_loss_price": 95}'""", """signal_data = '{"manual_pause": true}'""",
])
def test_cannot_apply_old_review_to_changed_position(desk: TestClient, change: str) -> None:
    before = desk.get(URL).json()["position"]
    headers = {**SCOPE, HEADER: before.get("position_review", "0" * 64)}
    with get_db() as db:
        db.execute(f"UPDATE trades SET {change} WHERE id = 'original'")
    result = desk.post(URL + "/position/auto-management", headers=headers, json={"paused": True})
    assert result.status_code == 409
    assert headers[HEADER] not in result.text


def test_mark_ticks_do_not_invalidate_review_and_retry_is_rejected(desk: TestClient) -> None:
    before = desk.get(URL).json()["position"]
    headers = {**SCOPE, HEADER: before["position_review"]}
    kv_set("daemon_state", {"last_prices": {"BTC": 110}})
    url = URL + "/position/auto-management"
    accepted = desk.post(url, headers=headers, json={"paused": True})
    assert accepted.status_code == 200 and accepted.json()["position"]["manual_pause"]
    assert desk.post(url, headers=headers, json={"paused": True}).status_code == 409
    assert desk.post(url, headers={**SCOPE, HEADER: accepted.json()["position"]["position_review"]},
                     json={"paused": False}).status_code == 200


def test_rechecks_trade_after_slow_pricing(desk: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def mid(*args: object) -> float:
        with get_db() as db:
            db.execute("UPDATE trades SET size = 1 WHERE id = 'original'")
        return 110

    monkeypatch.setattr(paper_control, "_fresh_manual_mark", mid)
    headers = {**SCOPE, HEADER: desk.get(URL).json()["position"].get("position_review", "0" * 64)}
    assert desk.post(URL + "/close-position", headers=headers, json={}).status_code == 409
    assert get_recent_trades(1)[0]["status"] == "OPEN"


@pytest.mark.parametrize("path,body", [
    ("close-position", {}), ("partial-close", {"pct": 25}), ("flip", {}),
    ("position/stop-loss", {"price": 90}), ("position/take-profit", {"price": 120}),
    ("position/auto-management", {"paused": True}),
])
def test_changed_live_book_is_rejected_before_acting(
    desk: TestClient, monkeypatch: pytest.MonkeyPatch, path: str, body: dict
) -> None:
    from forven.api_domains import trading

    scope = "b" * 64
    with get_db() as db:
        db.execute("UPDATE strategies SET stage = 'live_graduated', status = 'live_graduated'")
        db.execute("UPDATE trades SET execution_type = 'live', book = 'long'")
    monkeypatch.setattr(trading, "current_account_scope", lambda: scope)
    kv_set("daemon_state", {"exchange_account": {"account_scope": scope, "accountValue": 500, "source": "exchange"}})
    position = desk.get(URL).json()["position"]
    assert position["book"] == "long"
    headers = {"X-Forven-Account-Scope": scope, HEADER: position["position_review"]}
    with get_db() as db:
        db.execute("UPDATE trades SET book = 'main'")
    for name in ("_live_vault_for_trade", "_fresh_manual_mark", "_live_close_trade", "_live_reduce",
                 "_adjust_protective", "_update_open_trade_signal_data"):
        monkeypatch.setattr(paper_control, name, lambda *a, **kw: pytest.fail("stale action reached dispatch"))
    result = desk.post(URL + "/" + path, headers=headers, json=body)
    assert result.status_code == 409 and "position changed" in result.text


def test_reject_concurrent_desk_actions_and_release_after_failure(
    desk: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from fastapi import HTTPException

    entered, finish = Event(), Event()

    def wait_for_price(*args: object) -> float:
        entered.set()
        assert finish.wait(timeout=10)
        raise HTTPException(status_code=503, detail="No price available")

    monkeypatch.setattr(paper_control, "_fresh_manual_mark", wait_for_price)
    headers = {**SCOPE, HEADER: desk.get(URL).json()["position"]["position_review"]}
    url = URL + "/position/auto-management"
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(desk.post, URL + "/close-position", headers=headers, json={})
        try:
            assert entered.wait(timeout=10)
            result = desk.post(url, headers=headers, json={"paused": True})
            assert result.status_code == 409 and "in progress" in result.text
        finally:
            finish.set()
        assert pending.result(timeout=10).status_code == 503
    assert desk.post(url, headers=headers, json={"paused": True}).status_code == 200


def test_duplicate_malformed_or_unscoped_reviews_fail_closed(desk: TestClient) -> None:
    review = desk.get(URL).json()["position"]["position_review"]
    for headers in [
        [*SCOPE.items(), (HEADER, review), (HEADER, review)],
        [*SCOPE.items(), (HEADER, "")],
        [(HEADER, review)],
        [*SCOPE.items(), (HEADER, "invalid")],
    ]:
        response = desk.post(URL + "/position/auto-management", headers=headers, json={"paused": True})
        assert response.status_code == 409
    assert desk.get(URL).json()["position"]["manual_pause"] is False


@pytest.mark.parametrize("review_first", [True, False])
def test_legacy_and_reviewed_clients_share_the_same_position_lock(
    desk: TestClient, monkeypatch: pytest.MonkeyPatch, review_first: bool,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered, finish = Event(), Event()
    snapshot = desk.get(URL).json()
    headers = {**SCOPE, HEADER: snapshot["position"]["position_review"]}
    alias = f"/api/paper/sessions/{snapshot['id']}"

    def hold_price(*args: object) -> float:
        entered.set()
        assert finish.wait(timeout=10)
        return 101.0

    monkeypatch.setattr(paper_control, "_fresh_manual_mark", hold_price)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(
            desk.post, URL + "/close-position", headers=headers if review_first else {}, json={},
        )
        try:
            assert entered.wait(timeout=10)
            update = desk.post(
                alias + "/position/auto-management", headers={} if review_first else headers, json={"paused": True},
            )
            assert update.status_code == 409 and "in progress" in update.text
        finally:
            finish.set()
        assert pending.result(timeout=10).status_code == 200


def test_previous_session_link_can_still_read_but_cannot_open_on_recreated_strategy(
    desk: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with get_db() as db:
        db.execute("DELETE FROM trades")
    old_id = desk.get(URL).json()["id"]
    with get_db() as db:
        db.execute("UPDATE strategies SET created_at='2026-05-01', symbol='ETH/USDT'")
    old_url = "/api/paper/sessions/" + old_id
    replacement = desk.get(old_url).json()
    assert replacement["id"] != old_id
    monkeypatch.setattr(paper_control, "_fresh_manual_mark", lambda *a: 100)
    body = {"direction": "long", "size": 1}
    assert desk.post(old_url + "/open-position", headers=SCOPE, json=body).status_code == 409
    assert not get_recent_trades(1)
    current = "/api/paper/sessions/" + replacement["id"]
    assert desk.post(current + "/open-position", headers=SCOPE, json=body).status_code == 200
    assert get_recent_trades(1)[0]["asset"] == "ETH"


@pytest.mark.parametrize("change", ["symbol='ETH/USDT'", "created_at='2026-02-02'",
                                    "status='live_graduated', stage='live_graduated'"])
def test_recheck_open_target_when_pricing_returns(
    desk: TestClient, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    with get_db() as db:
        db.execute("DELETE FROM trades")
    sid = desk.get(URL).json()["id"]

    def mark(*args: object) -> float:
        with get_db() as db:
            db.execute(f"UPDATE strategies SET {change}")
        return 100

    monkeypatch.setattr(paper_control, "_fresh_manual_mark", mark)
    result = desk.post(f"/api/paper/sessions/{sid}/open-position", headers=SCOPE, json={"direction": "long", "size": 1})
    assert result.status_code == 409
    assert not get_recent_trades(1)


def test_overlapping_open_requests_share_the_same_session_across_aliases(
    desk: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered, finish = Event(), Event()
    with get_db() as db:
        db.execute("DELETE FROM trades")
    sid = desk.get(URL).json()["id"]
    body = {"direction": "long", "size": 1}

    def mark(*args: object) -> float:
        entered.set()
        assert finish.wait(timeout=10)
        return 100

    monkeypatch.setattr(paper_control, "_fresh_manual_mark", mark)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(desk.post, URL + "/open-position", headers=SCOPE, json=body)
        try:
            assert entered.wait(timeout=10)
            second = desk.post(f"/api/paper/sessions/{sid}/open-position", headers=SCOPE, json=body)
            assert second.status_code == 409 and "in progress" in second.text
        finally:
            finish.set()
        assert first.result(timeout=10).status_code == 200
    assert len(get_recent_trades(5)) == 1


def test_recheck_after_simulated_leverage_change(desk: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import live_netting
    from forven.api_domains import trading
    from forven.exchange import hyperliquid

    scope = "a" * 64
    with get_db() as db:
        db.execute("DELETE FROM trades")
        db.execute("UPDATE strategies SET stage = 'live_graduated', status = 'live_graduated'")
    kv_set("daemon_state", {"exchange_account": {"account_scope": scope, "accountValue": 500, "source": "exchange"}})
    monkeypatch.setattr(trading, "current_account_scope", lambda: scope)
    monkeypatch.setattr(paper_control, "_live_testnet", lambda: True)
    monkeypatch.setattr(paper_control, "_fresh_manual_mark", lambda *a: 100)
    monkeypatch.setattr(paper_control.risk_mod, "can_open", lambda *a, **kw: (True, 0.01, "ok"))
    monkeypatch.setattr(paper_control.risk_mod, "is_trading_allowed", lambda: (True, "OK"))
    monkeypatch.setattr(paper_control, "_assert_live_open_bounds", lambda *a, **kw: None)
    monkeypatch.setattr(live_netting, "active_for", lambda vault: False)
    calls = []

    def change(*args: object, **kwargs: object) -> dict:
        calls.append("leverage")
        with get_db() as db:
            db.execute("UPDATE strategies SET symbol = 'ETH/USDT'")
        return {"status": "ok"}

    monkeypatch.setattr(hyperliquid, "set_leverage", change)
    monkeypatch.setattr(hyperliquid, "market_order", lambda *a, **kw: pytest.fail("stale order"))
    result = desk.post(URL + "/open-position", headers={"X-Forven-Account-Scope": scope},
                       json={"direction": "long", "size": 1, "stop_loss_price": 95})
    assert result.status_code == 409 and calls == ["leverage"]
    # The unsent FAILED row is retained for audit and the retry brake.
    [refusal] = get_recent_trades(1)
    assert refusal["status"] == "FAILED" and refusal["fill_entry_price"] is None
    with get_db() as conn:
        assert not conn.execute("SELECT 1 FROM portfolio_positions WHERE trade_id=?", (refusal["id"],)).fetchone()
