"""Retained engine permissions must still match when the operator commits them."""

from __future__ import annotations

import json
import socket
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, NoReturn

import pytest
from fastapi.testclient import TestClient

from forven import api_core, db, notifications
from forven.api import app
from forven.api_domains import trading
from forven.portfolio import engine_replay as worker, engine_review as review, pool_access as access
from forven.portfolio.book import read as read_book
from forven.portfolio.pool_access import equity as read_equity
from forven.strategies import execution_check, live_revalidation as live
from tests import test_live_engine_review as fixtures
from tests.test_live_engine_review import _ready, pool as pool

ROUTE = "/api/live/netting/engine-review"


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("A local replay or approval attempted network access")

    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)


def _assert_stale(token: str, grants: dict) -> None:
    with pytest.raises(live.StaleReviewError):
        review.approve(token, review.CONFIRM)
    assert db.kv_get(access.APPROVALS) == grants
    assert db.kv_get(access.APPROVALS + ":renewal:" + token) is None


@pytest.mark.parametrize("report", ["baseline", "fresh"])
@pytest.mark.parametrize("field,value,reason", [
    ("data_fingerprint", "000000000000", "fingerprint"),
    ("leverage", 2, "leverage"),
    ("include_funding", 1, "include_funding"),
    ("data_identity", {"symbol": "BTC", "timeframe": "1h"}, "market"),
    ("data_identity", {"symbol": "ETH", "timeframe": "1h", "as_of": "2023-01-01T00:00:00Z"}, "as_of"),
    ("data_identity", {"as_of": "2025-01-03T00:00:00Z"}, "as_of"),
    ("scope", "paper_only", "paper"),
])
def test_either_report_can_invalidate_the_group_but_only_the_bad_member_stays_held(
    pool: list[str], report: str, field: str, value: object, reason: str,
) -> None:
    bad, good = pool
    token = _ready()["review_id"]
    before = db.kv_get(access.APPROVALS)
    with db.get_db() as conn:
        conn.execute("UPDATE backtest_results SET config_json=json_set(config_json,?,json(?)) WHERE result_id=?",
                     ("$." + field, json.dumps(value), f"{bad}-{report}"))
    _assert_stale(token, before)
    view = review.overview()
    held, matched = view["items"]
    assert held["status"] == "held" and reason in held["reason"]
    assert matched["status"] == "matched" and matched["strategy_id"] == good
    assert matched["previous_created_at"] and matched["created_at"]
    assert review.approve(view["review_id"], review.CONFIRM) == 1
    after = db.kv_get(access.APPROVALS)
    assert after[bad] == before[bad] and after[good] != before[good]


@pytest.mark.parametrize("fault", ["fingerprint", "frame", "equity", "pending"])
def test_real_writer_only_renews_the_unchanged_inputs_and_ledgers(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, tmp_path: Path, fault: str,
) -> None:
    import pandas as pd

    from forven.strategies import backtest
    from tests.test_scanner_kernel_paper_integration import _frame

    frame = _frame(3210)
    frame.index -= pd.Timedelta(hours=210)
    frame["funding_rate"] = 0.00001
    run = backtest.backtest_strategy
    monkeypatch.setattr(fixtures, "END", frame.index[-1].isoformat())
    monkeypatch.setattr(backtest, "_should_use_process_isolation", lambda: False)
    monkeypatch.setattr(backtest, "backtest_strategy", lambda **kw: run(candles_df=frame.copy(), **kw))
    monkeypatch.setattr(api_core, "_build_backtest_chart_context_payload", lambda **kw: None)
    monkeypatch.setattr("forven.quant_skills_extractor.record_backtest_for_learning", lambda **kw: None)
    monkeypatch.setattr(api_core, "publish_committed_result", lambda *args: None)

    def save(sid: str, rid: str, params: dict, replay: bool) -> None:
        assert not replay
        monkeypatch.setattr(fixtures.registry, "discover", lambda **kwargs: None)
        body = api_core.BacktestSubmitBody(
            strategy_id=sid, symbol="ETH", timeframe="1h", preserve_result=True, whole_window=True,
            fee_bps=3, slippage_bps=1, initial_capital=10000, leverage=1,
            start=fixtures.START, end=fixtures.END, as_of=fixtures.AS_OF,
        )
        assert fixtures._SUBMIT(body, result_id=rid)["status"] == "succeeded"

    monkeypatch.setattr(fixtures, "_save", save)
    bad, good = request.getfixturevalue("pool")
    before = db.kv_get(access.APPROVALS)
    if fault == "fingerprint":
        with db.get_db() as conn:
            conn.execute("UPDATE backtest_results SET config_json=json_set(config_json,'$.data_fingerprint','damaged') "
                         "WHERE result_id=?", (bad + "-baseline",))
    elif fault == "equity":
        (tmp_path / f"{bad}-baseline_equity.json").write_text("[]")
    elif fault == "pending":
        with db.get_db() as conn:
            conn.execute("UPDATE backtest_results SET config_json=json_set(config_json,'$.scored_artifacts',"
                         "json_object('pending','interrupted')) WHERE result_id=?", (bad + "-baseline",))
    submitted = []

    def replay(body: Any, *, live_replay: bool) -> dict:
        submitted.append(body.strategy_id)
        if fault == "frame":
            # The RSI kernel still makes the very same trades.
            frame.loc[frame.index[900], "volume"] = 1001.0 if body.strategy_id == bad else 1000.0
        return fixtures._SUBMIT(body, live_replay=live_replay)

    monkeypatch.setattr(api_core, "post_backtest_submit", replay)
    result = _ready()
    assert submitted == ([bad, good] if fault == "frame" else [good])
    reason = {"fingerprint": "fingerprint", "frame": "scored inputs"}.get(fault, "ledgers")
    assert reason in result["items"][0]["reason"]
    assert review.approve(result["review_id"], review.CONFIRM) == 1
    assert db.kv_get(access.APPROVALS)[bad] == before[bad]


def _manual_cutoff(date: str) -> None:
    holdout = {"enabled": True, "roll": "manual", "cutoff": date}
    db.kv_set("forven:settings", {"live_allocator": "pool", "research_settings": {"research_holdout": holdout}})


@pytest.mark.parametrize("cutoff", ["2025-01-01", "2025-02-30", "2025-01-03"])
def test_cutoff_rechecked_before_any_grant_changes(pool: list[str], cutoff: str) -> None:
    _manual_cutoff("2025-01-02")
    token = _ready()["review_id"]
    before = db.kv_get(access.APPROVALS)
    _manual_cutoff(cutoff)
    _assert_stale(token, before)
    view = review.overview()
    if cutoff == "2025-01-03":
        assert view["review_id"] and view["review_id"] != token
        assert review.approve(view["review_id"], review.CONFIRM) == len(pool)
    else:
        assert not view["review_id"]
        assert all(i["status"] == "held" and "held-back" in i["reason"] for i in view["items"])


def test_cutoff_change_during_grant_verification_rolls_back_events(
    pool: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _manual_cutoff("2025-01-02")
    token = _ready()["review_id"]
    before = db.kv_get(access.APPROVALS)
    permission = access.permission

    def change(conn: sqlite3.Connection, sid: str) -> tuple:
        if sid == pool[-1]:
            _manual_cutoff("2025-01-01")
        return permission(conn, sid)

    monkeypatch.setattr(access, "permission", change)
    _assert_stale(token, before)
    assert review.overview()["review_id"] == token


@pytest.fixture
def ready_book(pool: list[str], monkeypatch: pytest.MonkeyPatch) -> str:
    """Run production account and inventory checks on a simulated empty exchange book."""
    monkeypatch.setattr(review.book, "read", read_book)
    monkeypatch.setattr(access, "equity", read_equity)
    monkeypatch.setattr(trading, "_resolve_exchange_testnet", lambda: False)
    now = db._now()
    wallet = dict(accountValue=100, totalMarginUsed=0, totalNtlPos=0)
    account = dict(**wallet, network="mainnet", account_scope="fixture", source="exchange",
                   entry_wallets={"main": wallet}, exposure_verified=True, synced_at=now)
    db.kv_set("daemon_state", dict(
        running=True, exchange_account=account, account_equity=100, last_tick_ts=now,
        exchange_positions_synced_at=now, last_mark_check_at=now, last_reconcile=now,
        last_reconcile_scope="fixture", recovery_network="mainnet", recovery_status="ok",
        last_reconcile_status="ok", reconciliation_issues=0,
    ))
    grants = db.kv_get(access.APPROVALS)
    with db.get_db() as conn:
        for sid in pool:
            grants[sid]["scope"] = access.account(conn)
    db.kv_set(access.APPROVALS, grants)
    db.kv_set("forven:settings", {"live_allocator": "pool", "live_netting_enabled": True})
    return _ready()["review_id"]


@pytest.mark.parametrize("control", [
    "stop", "automatic", "tripped", "inventory", "unowned", "routing", "tighter", "looser",
])
def test_operator_controls_and_material_terms_at_api_confirmation(ready_book: str, control: str) -> None:
    token = ready_book
    before = db.kv_get(access.APPROVALS)
    client = TestClient(app)
    if control == "stop":
        assert client.post("/api/system/stop").json()["paused"] is True
    elif control == "automatic":
        assert client.post("/api/kill-switch/toggle", json={"enabled": True}).json()["ok"]
    elif control == "tripped":
        db.kv_set("risk_state", {"kill_switch_active": True})
    elif control == "unowned":
        state = db.kv_get("daemon_state")
        state["exchange_positions"] = {
            "BTC:long": dict(asset="BTC", direction="long", size=1, mark_price=100),
        }
        db.kv_set("daemon_state", state)
    elif control == "inventory":
        state = db.kv_get("daemon_state")
        account = state["exchange_account"]
        account["totalNtlPos"] = account["entry_wallets"]["main"]["totalNtlPos"] = 10
        db.kv_set("daemon_state", state)
    else:
        changed = {"live_allocator": "pool", "live_netting_enabled": control != "routing"}
        if control == "looser":
            db.kv_set("forven:settings", {**changed, "live_hard_max_order_notional_pct": 10})
            token = review.overview()["review_id"]
            assert token and token != ready_book
        if control == "tighter":
            changed["live_hard_max_order_notional_pct"] = 10
        db.kv_set("forven:settings", changed)
    view = client.get(ROUTE).json()
    assert "terms" not in view
    if control == "automatic":
        assert view["review_id"] and not view["hold"]
        token = view["review_id"]
    elif control in ("stop", "tripped", "inventory", "unowned"):
        assert view["hold"] and not view["review_id"]
    else:
        assert view["review_id"] != token
    response = client.post(ROUTE + "/approve", json={"review_id": token, "confirm": review.CONFIRM})
    if control == "automatic":
        assert response.status_code == 200 and response.json()["approved"] == 2
        assert db.kv_get("kill_switch_enabled") is True
    else:
        assert response.status_code == 409
        assert db.kv_get(access.APPROVALS) == before


@pytest.mark.parametrize("hold", [
    "missing_home_evidence", "unresolved_home_evidence", "nonpositive_home", "market_changed", "account",
])
def test_current_replay_cannot_clear_a_separate_admission_hold(
    pool: list[str], monkeypatch: pytest.MonkeyPatch, hold: str,
) -> None:
    from forven import paper_integrity

    sid = pool[0]
    assert review.approve(_ready()["review_id"], review.CONFIRM) == len(pool)
    assert execution_check.execution_check(sid)["executable"] is True
    if hold == "account":
        state = db.kv_get("daemon_state")
        state["exchange_account"]["account_scope"] = "other-testnet-scope"
        db.kv_set("daemon_state", state)
    else:
        db.kv_set(f"forven:multi_coin:{sid}", {"home": "BTC" if hold == "market_changed" else "ETH"})
        if hold in {"unresolved_home_evidence", "nonpositive_home"}:
            original = paper_integrity.home_problem

            def home_problem(rows: list[dict], asset: str) -> str | None:
                problem = "unverified stop" if hold == "unresolved_home_evidence" else None
                return original([{"asset": asset, "problem": problem, "net": -0.02}], asset)

            monkeypatch.setattr(paper_integrity, "home_problem", home_problem)
    with db.get_db() as conn:
        with pytest.raises(ValueError, match="approval_missing_or_account_changed" if hold == "account" else hold):
            access.permission(conn, sid)
    check = execution_check.execution_check(sid)
    assert not check["executable"] and not any(check["actions"].values()) and not check["candidates"]
    assert not check.get("pool_review") and check["kind"] == "other"
    if hold == "account":
        assert "account and admission history" in check["reason"]
    else:
        assert "fresh paper period" in check["reason"] and "new admission" in check["reason"]


def test_individual_acceptance_cannot_detach_retained_grant(pool: list[str]) -> None:
    view = _ready()
    sid = pool[0]
    before = db.kv_get(access.APPROVALS)
    path = f"/api/strategies/{sid}/execution-check"
    client = TestClient(app)
    single = client.get(path).json()
    assert single["pool_review"] and "Operations" in single["candidate_block"]
    assert not single["actions"]["accept_backtest"] and not single["candidates"]
    assert not single["executable"]
    with db.get_db() as conn:
        row = dict(conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone())
        assert not execution_check.eligible_backtests(conn, row)
        item = review.compare(conn, sid, sid + "-fresh")
    response = client.post(path + "/accept", json={
        "result_id": item["result_id"], "review_id": item["review_id"], "reason": "Operator review",
    })
    assert response.status_code in (409, 422) and "Operations" in response.json()["detail"]
    assert db.kv_get(access.APPROVALS) == before and review.overview()["review_id"] == view["review_id"]
    assert review.approve(view["review_id"], review.CONFIRM) == 2
    assert client.get(path).json()["executable"]


@pytest.mark.parametrize("column,broken", [("metrics_json", "[]"), ("config_json", "null"), ("config_json", "{")])
def test_malformed_member_does_not_break_overview(pool: list[str], column: str, broken: str) -> None:
    token = _ready()["review_id"]
    with db.get_db() as conn:
        conn.execute(f"UPDATE backtest_results SET {column}=? WHERE result_id=?", (broken, pool[0] + "-baseline"))
    response = TestClient(app, raise_server_exceptions=False).get(ROUTE)
    assert response.status_code == 200
    view = response.json()
    assert [i["status"] for i in view["items"]] == ["held", "matched"]
    assert view["review_id"] and view["review_id"] != token
    assert "unreadable" in view["items"][0]["reason"]


def test_notice_and_receipt_recover_together_without_recomputation(
    pool: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    emit = notifications.emit_notification

    def interrupt(*args: Any, **kwargs: Any) -> NoReturn:
        assert emit(*args, **kwargs)["status"] == "stored"
        raise sqlite3.OperationalError("lost transaction before receipt")

    with monkeypatch.context() as patch:
        patch.setattr(notifications, "emit_notification", interrupt)
        with pytest.raises(sqlite3.OperationalError, match="before receipt"):
            worker.run_pass()
    token = review.overview()["review_id"]
    assert token
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM notifications WHERE event_type='live_engine_review'").fetchone()[0] == 0
    monkeypatch.setattr(api_core, "post_backtest_submit", lambda *a, **kw: pytest.fail("recomputed a completed report"))
    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(lambda _: worker.run_pass(), range(2))) == [0, 0]
    assert worker.run_pass() == 0 and review.overview()["review_id"] == token
    with db.get_db() as conn:
        notices = conn.execute("SELECT status,delivery_mode FROM notifications WHERE event_type='live_engine_review'")
        assert [tuple(row) for row in notices] == [("stored", "app_only")]


def test_removing_a_member_requires_fresh_group_consent(pool: list[str]) -> None:
    view = _ready()
    grants = db.kv_get(access.APPROVALS)
    grants.pop(pool[-1])
    db.kv_set(access.APPROVALS, grants)
    _assert_stale(view["review_id"], grants)
    current = review.overview()
    assert [i["strategy_id"] for i in current["items"]] == [pool[0]]
    assert review.approve(current["review_id"], review.CONFIRM) == 1
    assert pool[-1] not in db.kv_get(access.APPROVALS)


def test_only_a_new_replay_attempt_can_reissue_the_ready_notice(pool: list[str]) -> None:
    first = _ready()
    notice = review.queue_key()
    notifications.acknowledge_open_by_dedupe_key(keys=[notice], event_type="live_engine_review")
    assert worker.run_pass() == 0
    worker.retry(pool[0], first["items"][0]["attempt"])
    assert worker.run_pass() == 1
    assert worker.run_pass() == 0
    assert review.overview()["review_id"] != first["review_id"]
    with db.get_db() as conn:
        rows = conn.execute("SELECT status FROM notifications WHERE event_type='live_engine_review' ORDER BY id")
        assert [r[0] for r in rows] == ["acknowledged", "stored"]
