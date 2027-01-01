"""Mainnet observations using an isolated ledger and recorded public account state only."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from forven import db
from forven.research_missions import journal, mainnet, mainnet_evidence, policy, research_policy
from forven.research_missions.models import MissionError
from forven.routers.research_missions import router

_WALLET = "0x" + "a" * 40
_SETTINGS = {"hyperliquid_wallet": _WALLET, "hyperliquid_testnet": False}
_AUTO = {"system_mode": "auto", "paused": False, "generation_paused": False}
_START = datetime(2026, 12, 30, 12, 30, tzinfo=timezone.utc)


def _sync(wallet: str = _WALLET) -> None:
    scope = journal.digest([False, wallet, False, False, [["main", wallet]]])
    now = time.time()
    db.kv_set("daemon_state", {
        "running": True, "last_tick_ts": now, "last_reconcile": now, "last_reconcile_status": "ok",
        "recovery_network": "mainnet", "recovery_active": False, "recovery_status": "ok",
        "recovery_requires_operator": False, "recovery_discrepancy_count": 0, "reconciliation_issues": 0,
        "last_reconcile_scope": scope,
        "exchange_account": {"network": "mainnet", "account_scope": scope, "source": "exchange", "synced_at": now},
    })


@pytest.fixture
def clock(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    for key in ("FORVEN_RESEARCH_MAINNET", "FORVEN_ALLOW_MAINNET"):
        monkeypatch.setenv(key, "1")
    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "live")
    for path in ("socket.socket.connect", "forven.exchange.hyperliquid._get_creds",
                 "forven.exchange.hyperliquid.mainnet_arming_state"):
        monkeypatch.setattr(path, lambda *args, **kwargs: pytest.fail("No venue or credentials"))
    offset = [0]
    monkeypatch.setattr(policy, "now", lambda: (_START + timedelta(seconds=offset[0])).isoformat(timespec="microseconds"))
    db.kv_set("system_state", _AUTO)
    db.kv_set("forven:settings", _SETTINGS)
    _sync()
    return offset


def _command(action: str, version: int) -> dict:
    context = mainnet.status()["start_context"] if action == "start" else None
    return mainnet.command(mainnet.Change(action=action, expected_version=version, start_context=context))


def _history() -> list[str]:
    with db.get_db() as conn:
        return [r[0] for r in conn.execute("SELECT action FROM research_mainnet_events ORDER BY id")]


def test_default_off_without_opening_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FORVEN_RESEARCH_MAINNET", raising=False)
    monkeypatch.setattr(db, "get_db_best_effort", lambda: pytest.fail("Unexpected profile read"))
    monkeypatch.setattr(db, "get_db_immediate", lambda **kwargs: pytest.fail("Unexpected profile write"))
    assert not mainnet.status()["enabled"]
    assert mainnet.tick(lambda: True) == "off"
    with pytest.raises(MissionError):
        _command("start", 0)


@pytest.mark.parametrize(("flag", "value"), [
    ("FORVEN_RESEARCH_MAINNET", "true"), ("FORVEN_RESEARCH_RUNTIME", "1"), ("FORVEN_RESEARCH_RUNNER", "1"),
    ("FORVEN_SUPERVISED_PAPER", "1"), ("FORVEN_RESEARCH_SHADOW_CLOCK", "1"),
    ("FORVEN_API_CONTROL_PLANE_ONLY", "1"), ("FORVEN_EXECUTION_MODE", "paper"), ("FORVEN_ALLOW_MAINNET", "0"),
    ("FORVEN_ENV", "beta"),
])
def test_incompatible_hosts(clock: list[int], monkeypatch: pytest.MonkeyPatch, flag: str, value: str) -> None:
    monkeypatch.setenv(flag, value)
    with pytest.raises(MissionError):
        _command("start", 0)
    assert not mainnet.status()["active"]
    assert not _history()


def test_requires_current_mainnet_account_and_auto(clock: list[int]) -> None:
    for change in ({"hyperliquid_testnet": True}, {"hyperliquid_testnet": 0},
                   {"hyperliquid_wallet": "0x" + "b" * 40}, {"live_books_enabled": True}):
        db.kv_set("forven:settings", {**_SETTINGS, **change})
        with pytest.raises(MissionError):
            _command("start", 0)
    db.kv_set("forven:settings", _SETTINGS)
    for change in ({"paused": True}, {"generation_paused": True}, {"system_mode": "manual"}, {"paused": 0}):
        db.kv_set("system_state", {**_AUTO, **change})
        with pytest.raises(MissionError):
            _command("start", 0)
    assert not _history()


def test_daily_check_manual_refresh_expiry_and_stop(clock: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_MISSIONS", "1")
    monkeypatch.setenv("FORVEN_ALLOW_MAINNET", "true")
    assert not policy.enabled() and not research_policy.enabled()
    assert mainnet.tick(lambda: True) == "waiting"
    start = _command("start", 0)
    assert start["active"] and start["pending"] and start["version"] == 1
    assert start["expires_at"] == "2027-01-13T12:30:00.000000+00:00"
    with pytest.raises(MissionError):
        _command("check", 1)
    assert mainnet.tick(lambda: False) == "off"
    assert mainnet.tick(lambda: True) == "completed"
    assert mainnet.tick(lambda: True) == "waiting"
    view = mainnet.status()
    assert view["next_check"] == "2026-12-31T00:00:00.000000+00:00"
    assert view["report"]["live_verified"] == 0 and view["report"]["live_unverified"] == 0
    assert not view["pending"] and view["last_check"] == policy.now()
    assert _WALLET not in json.dumps(view)
    assert _command("check", 1)["pending"]
    assert mainnet.tick(lambda: True) == "completed"
    assert mainnet.status()["previous"] is None
    clock[0] += 86400
    assert mainnet.tick(lambda: True) == "completed"
    assert mainnet.status()["previous"] == view["report"]
    clock[0] = 14 * 86400
    assert mainnet.tick(lambda: True) == "waiting"
    assert not mainnet.status()["active"]
    with pytest.raises(MissionError):
        _command("check", 2)
    assert _command("start", 2)["active"]
    with pytest.raises(MissionError):
        _command("stop", 2)
    assert _command("stop", 3)["expires_at"] is None
    assert mainnet.tick(lambda: True) == "waiting"
    assert _history() == ["start", "claimed", "completed", "check", "claimed", "completed",
                          "claimed", "completed", "start", "stop"]
    with db.get_db() as conn:
        for table in ("research_missions", "research_policy_versions", "research_proposals", "trades"):
            assert not conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM research_mainnet_events")


@pytest.mark.parametrize("change", ["stop", "pause", "account", "owner", "expiry", "recovery"])
def test_fences_during_measurement(clock: list[int], monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    _command("start", 0)
    owned = True
    measure = mainnet_evidence.measure

    def changed(conn: sqlite3.Connection, now: str) -> dict:
        nonlocal owned
        assert conn.in_transaction and conn.execute("PRAGMA query_only").fetchone()[0]
        result = measure(conn, now)
        if change == "stop":
            _command("stop", 1)
        elif change == "pause":
            db.kv_set("system_state", {**_AUTO, "paused": True})
        elif change == "account":
            other = "0x" + "b" * 40
            db.kv_set("forven:settings", {**_SETTINGS, "hyperliquid_wallet": other})
            _sync(other)
        elif change == "owner":
            owned = False
        elif change == "expiry":
            clock[0] += 14 * 86400
        else:
            db.kv_set("daemon_state", {})
        return result

    monkeypatch.setattr(mainnet_evidence, "measure", changed)
    assert mainnet.tick(lambda: owned) == "superseded"
    assert "completed" not in _history()
    assert mainnet.status()["report"] is None
    if change not in ("stop", "expiry"):
        assert not _command("stop", 1)["active"]


def test_recover_claim_without_publishing_old_result(clock: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    _command("start", 0)
    measure = mainnet_evidence.measure

    def lose_worker(conn: sqlite3.Connection, now: str) -> dict:
        assert mainnet.tick(lambda: True) == "waiting"
        clock[0] += 301
        monkeypatch.setattr(mainnet_evidence, "measure", measure)
        assert mainnet.tick(lambda: True) == "completed"
        return measure(conn, now)

    monkeypatch.setattr(mainnet_evidence, "measure", lose_worker)
    assert mainnet.tick(lambda: True) == "superseded"
    assert _history() == ["start", "claimed", "claimed", "completed"]


def test_invalid_report_and_retry(clock: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    _command("start", 0)
    with monkeypatch.context() as patch:
        patch.setattr(mainnet_evidence, "measure", lambda *_: {"secret": "private error"})
        assert mainnet.tick(lambda: True) == "failed"
    view = mainnet.status()
    assert view["active"] and view["hold"] and "private error" not in json.dumps(view)
    assert mainnet.tick(lambda: True) == "waiting"
    clock[0] += 1800
    assert mainnet.tick(lambda: True) == "completed"
    assert mainnet.status()["hold"] is None


def test_racing_commands_and_ticks(clock: list[int]) -> None:
    def start(_: int) -> bool:
        try:
            return _command("start", 0)["active"]
        except MissionError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(start, range(2))) == 1
        assert list(pool.map(lambda _: mainnet.tick(lambda: True), range(2))).count("completed") == 1
    assert _history() == ["start", "claimed", "completed"]


def test_private_operator_route(clock: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    app.include_router(router)
    monkeypatch.setenv("FORVEN_API_KEY", "fixture")
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "operator")
    endpoint = "/api/research/mainnet"
    with TestClient(app, headers={"x-api-key": "fixture"}) as client:
        assert client.get(endpoint).status_code == 401
        start = {"action": "start", "expected_version": 0}
        assert client.post(endpoint, json=start).status_code == 401
        client.headers["x-operator-key"] = "operator"
        assert client.get(endpoint + "?force=true").status_code == 422
        assert client.post(endpoint, json={**start, "force": True}).status_code == 422
        assert client.post(endpoint, json={**start, "expected_version": False}).status_code == 422
        assert client.post(endpoint, json=start).status_code == 409
        start["start_context"] = client.get(endpoint).json()["start_context"]
        response = client.post(endpoint, json=start)
        assert response.status_code == 200 and response.json()["active"]
        assert "no-store" in response.headers["cache-control"]
        assert client.post(endpoint, json=start).status_code == 409
        assert client.get(endpoint).json()["version"] == 1


def test_confirmation_bound_to_reconciled_wallet_and_system(clock: list[int]) -> None:
    start = mainnet.Change(action="start", expected_version=0, start_context=mainnet.status()["start_context"])
    other = "0x" + "b" * 40
    db.kv_set("forven:settings", {**_SETTINGS, "hyperliquid_wallet": other})
    _sync(other)
    assert mainnet.status()["hold"] is None
    with pytest.raises(MissionError, match="confirm"):
        mainnet.command(start)
    start = start.model_copy(update={"start_context": mainnet.status()["start_context"]})
    db.kv_set("system_state", {**_AUTO, "system_mode_at": policy.now()})
    with pytest.raises(MissionError, match="confirm"):
        mainnet.command(start)
    assert not _history()
    assert _command("start", 0)["active"]


def test_resume_cannot_restore_an_old_grant(clock: list[int]) -> None:
    from forven import system_pause

    _command("start", 0)
    system_pause.set_system_paused(True)
    assert not mainnet.status()["active"]
    system_pause.set_system_paused(False)
    assert not mainnet.status()["active"]
    assert mainnet.tick(lambda: True) == "inactive"
    assert _command("stop", 1)["start_context"]


def test_overdue_check_warns_without_preventing_recovery_or_stop(clock: list[int]) -> None:
    _command("start", 0)
    clock[0] += 121
    assert "overdue" in mainnet.status()["hold"]
    assert mainnet.tick(lambda: True) == "completed"
    assert mainnet.status()["hold"] is None
    _command("check", 1)
    clock[0] += 121
    assert "overdue" in mainnet.status()["hold"]
    assert not _command("stop", 2)["active"]


def test_owned_scheduler_reads_and_publishes_through_operator_api(
    clock: list[int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from forven import config, runtime_stack, runtime_worker
    from tests.mission_paper_helpers import seed_book

    with db.get_db_immediate() as conn:
        seed_book(conn, "2026-12-30T00:00:00.000000+00:00")
    monkeypatch.setattr(runtime_worker, "FORVEN_HOME", config.FORVEN_HOME)
    monkeypatch.setattr(runtime_worker, "_runtime_worker_lock_fd", None)
    monkeypatch.setattr(runtime_stack, "STOPPING", threading.Event())
    monkeypatch.setenv("FORVEN_API_KEY", "fixture")
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "operator")
    app = FastAPI()
    app.include_router(router)
    endpoint = "/api/research/mainnet"
    threads: list[threading.Thread] = []
    with TestClient(app, headers={"x-api-key": "fixture", "x-operator-key": "operator"}) as client:
        initial = client.get(endpoint).json()
        assert client.post(endpoint, json={
            "action": "start", "expected_version": initial["version"], "start_context": initial["start_context"],
        }).json()["pending"]
        assert runtime_worker.acquire_runtime_worker_lock()
        try:
            runtime_stack.start_mainnet_research(threads)
            assert len(threads) == 1
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and _history()[-1] not in ("completed", "failed"):
                time.sleep(0.05)
            assert _history() == ["start", "claimed", "completed"]
            status = client.get(endpoint).json()
            report = status["report"]
            assert report["paper_members"] == 3
            assert any(f["repeated"] and "overlap" in f["key"] for f in report["findings"])
            assert not client.post(endpoint, json={"action": "stop", "expected_version": status["version"]}).json()["active"]
        finally:
            runtime_stack.finish_runtime_shutdown(threads, runtime_worker.release_runtime_worker_lock,
                                                  interrupt_tasks=False)
        assert all(not t.is_alive() for t in threads)


def test_public_account_scope_matches_daemon_routes(clock: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import daemon
    from forven.exchange import hyperliquid

    monkeypatch.setattr(hyperliquid, "_configured_main_wallet", lambda: _WALLET.upper())
    settings = {**_SETTINGS, "hyperliquid_named_wallets": {"desk": "0x" + "e" * 40}}
    for books, include in ((False, False), (True, False), (True, True)):
        db.kv_set("forven:settings", {**settings, "live_books_enabled": books, "live_equity_include_master": include,
                                      "hyperliquid_short_book_address": "0x" + "d" * 40})
        with db.get_db() as conn:
            assert mainnet._public_scope(conn) == daemon.account_scope(False)


def test_mixed_portfolio_with_incomplete_mainnet_receipts(clock: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.portfolio.maker_close import netting_account_tag
    from tests import mission_paper_helpers as book

    with db.get_db_immediate() as conn:
        for i in range(15):
            for j, key in enumerate(("A", "B", "C")):
                monkeypatch.setattr(book, key, f"S{81000 + 3 * i + j}")
            book.seed_book(conn, "2026-12-30T00:00:00.000000+00:00")
        tag = netting_account_tag(_WALLET, False)
        metadata = json.dumps(dict(netting_account=tag, netting_close_account=tag,
                                   netting=True, netting_fill_price_estimated=True))
        conn.executemany("""
            INSERT INTO trades(id,strategy_id,strategy,asset,direction,size,status,execution_type,
                               signal_data,opened_at,closed_at,pnl_usd)
            VALUES(?,?,?, 'DOGE', 'short', 2, 'CLOSED', 'live', ?, '2026-10-23T23:00:00Z', ?, 0)
        """, ((f"live-{i}", f"S{10000 + i % 37}", f"S{10000 + i % 37}", metadata,
               "2026-12-27T00:00:00Z" if i < 420 else "2026-11-01T00:00:00Z") for i in range(7500)))
    _sync()
    assert _command("start", 0)["active"]
    assert mainnet.tick(lambda: True) == "completed"
    report = mainnet.status()["report"]
    assert report["live_unverified"] == 420 and report["live_verified"] == 0
    assert report["paper_members"] == 45
    assert any(item["repeated"] for item in report["findings"])
    assert not _command("stop", 1)["active"]
