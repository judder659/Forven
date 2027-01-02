"""Native scheduling with a recording tick, disposable runtime lock and no exchange."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
import json
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from forven import api, config, daemon, db, research_missions, runtime_stack as stack, runtime_worker as pool, scheduler
from forven.research_missions import mainnet_recovery
from forven.research_missions.mainnet_recovery import mainnet_recovery_ready, mainnet_recovery_scope
from tests.test_runtime_owner_lifecycle import sterile_boot as sterile_boot


def _ready() -> dict:
    now = time.time()
    return {
        "running": True, "last_tick_ts": now, "last_reconcile": now, "last_reconcile_status": "ok",
        "recovery_network": "mainnet", "recovery_active": False, "recovery_status": "ok",
        "recovery_requires_operator": False, "recovery_discrepancy_count": 0, "reconciliation_issues": 0,
        "last_reconcile_scope": "wallet",
        "exchange_account": {
            "network": "mainnet", "account_scope": "wallet", "source": "exchange", "synced_at": now,
        },
    }


@pytest.fixture
def tick(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Mock]:
    monkeypatch.setenv("FORVEN_API_CONTROL_PLANE_ONLY", "0")
    monkeypatch.setenv("FORVEN_RESEARCH_MAINNET", "1")
    monkeypatch.delenv("FORVEN_RESEARCH_RUNTIME", raising=False)
    monkeypatch.setattr("socket.socket.connect", lambda *args: pytest.fail("Unexpected network access"))
    monkeypatch.setattr(pool, "FORVEN_HOME", config.FORVEN_HOME)
    monkeypatch.setattr(pool, "_runtime_worker_lock_fd", None)
    monkeypatch.setattr(stack, "STOPPING", threading.Event())
    record = Mock(return_value="waiting")
    monkeypatch.setattr(research_missions, "mainnet", SimpleNamespace(tick=record), raising=False)
    try:
        yield record
    finally:
        pool.release_runtime_worker_lock()


def test_exact_opt_in_requires_normal_runtime_owner(tick: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    spawn = Mock()
    monkeypatch.setattr(stack, "spawn_supervised_runtime_thread", spawn)
    stack.start_mainnet_research([])  # no owner
    assert pool.acquire_runtime_worker_lock()
    for flag in (None, "0", "true", "yes"):
        if flag is None:
            monkeypatch.delenv("FORVEN_RESEARCH_MAINNET")
        else:
            monkeypatch.setenv("FORVEN_RESEARCH_MAINNET", flag)
        stack.start_mainnet_research([])
    monkeypatch.setenv("FORVEN_RESEARCH_MAINNET", "1")
    monkeypatch.setenv("FORVEN_API_CONTROL_PLANE_ONLY", "1")
    stack.start_mainnet_research([])
    spawn.assert_not_called()
    tick.assert_not_called()


def test_poll_waits_for_verified_mainnet_and_retires_old_owner(
    tick: Mock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    assert pool.acquire_runtime_worker_lock()
    ready = _ready()
    states = [
        None, {}, dict(ready, recovery_network="testnet"), dict(ready, recovery_active=True),
        dict(ready, recovery_status="skipped_no_credentials"), dict(ready, recovery_requires_operator=True),
        dict(ready, recovery_discrepancy_count=1), ready, dict(ready, recovery_status="resolved"),
    ]
    monkeypatch.setattr(mainnet_recovery, "kv", Mock(side_effect=states))
    tick.side_effect = [RuntimeError("private diagnostic"), "failed"]
    spawn = Mock()
    monkeypatch.setattr(stack, "spawn_supervised_runtime_thread", spawn)
    waits = []

    async def advance(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == len(states):
            pool.release_runtime_worker_lock()
            assert pool.acquire_runtime_worker_lock()
        assert len(waits) <= len(states)

    monkeypatch.setattr(stack, "asyncio", SimpleNamespace(sleep=advance))
    barrier = threading.Event()
    stack.start_mainnet_research([], start_barrier=barrier, delay=3)
    assert spawn.call_args.kwargs == {"cpu_tier": "agents", "start_barrier": barrier, "initial_delay_seconds": 3}
    assert asyncio.run(spawn.call_args.args[1]()).stop_supervision
    assert waits == [60] * len(states)
    assert tick.call_count == 2 and not tick.call_args.args[0]()
    assert "private diagnostic" not in caplog.text and "Agents → Overview" in caplog.text


def test_scope_uses_transaction_and_requires_current_public_account(
    tick: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready = _ready()
    account = ready["exchange_account"]
    busy = Mock(side_effect=sqlite3.OperationalError("database is locked"))
    monkeypatch.setattr(db, "get_db_best_effort", busy)
    assert not mainnet_recovery_ready()
    busy.assert_called_once_with(timeout_seconds=0.05)
    with db.get_db_immediate() as conn:
        def snapshot(state: dict) -> None:
            conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES('daemon_state',?)", (json.dumps(state),))

        snapshot(ready)
        assert mainnet_recovery_scope(conn) == "wallet"
        for changed in (
            {"recovery_account_scope": "other"}, {"last_reconcile_scope": "other"}, {"last_reconcile": 1},
            {"running": False}, {"last_tick_ts": 1}, {"reconciliation_issues": 1},
            {"exchange_account": dict(account, network="testnet")}, {"exchange_account": dict(account, degraded=True)},
            {"exchange_account": dict(account, synced_at=1)}, {"exchange_account": dict(account, account_scope="other")},
        ):
            snapshot({**ready, **changed})
            assert not mainnet_recovery_ready(conn), changed
    assert busy.call_count == 1


def test_owned_runtime_drains_research_before_handoff(tick: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    assert pool.acquire_runtime_worker_lock()
    db.kv_set("daemon_state", _ready())
    entered, resume, released = threading.Event(), threading.Event(), threading.Event()

    async def idle(**kwargs: object) -> None:
        await asyncio.Event().wait()

    def pause(owner: Callable[[], bool]) -> str:
        if owner() and threading.current_thread().name == "forven-mainnet-research":
            entered.set()
        resume.wait(10)
        return "waiting"

    def release() -> None:
        pool.release_runtime_worker_lock()
        released.set()

    tick.side_effect = pause
    monkeypatch.setattr(stack, "prepare_runtime", lambda: None)
    monkeypatch.setenv("FORVEN_API_RUNTIME_START_DELAY_SECONDS", "0")
    monkeypatch.setattr(scheduler, "run_scheduler_loop", idle)
    monkeypatch.setattr(pool, "run_headless_agent_loop", idle)
    monkeypatch.setattr(pool, "run_headless_brain_loop", idle)
    monkeypatch.setattr(daemon, "run_in_loop", idle)
    monkeypatch.setattr(daemon, "shutdown", asyncio.Event())
    threads = stack.start_runtime_threads()
    try:
        assert len(threads) == 5 and entered.wait(5)
        db.kv_set("daemon_state", dict(_ready(), recovery_requires_operator=True))
        assert not tick.call_args.args[0]()
        db.kv_set("daemon_state", _ready())
        assert tick.call_args.args[0]()
        stack.finish_runtime_shutdown(threads, release, timeout_seconds=0.1, interrupt_tasks=False)
        assert not tick.call_args.args[0]()  # shutdown revokes permission before releasing the lock
        assert pool.runtime_lock_guard(config.FORVEN_HOME)() and not released.is_set()
    finally:
        resume.set()
        if not stack.STOPPING.is_set():
            stack.finish_runtime_shutdown(threads, release, interrupt_tasks=False)
        assert released.wait(5)
    assert not any(thread.is_alive() for thread in threads)


def test_legacy_api_fallback_stamps_recovery_before_launch(
    sterile_boot: Mock, tick: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db.kv_set("daemon_state", _ready())
    read = mainnet_recovery.kv
    seen = threading.Event()

    def observe(conn: sqlite3.Connection, key: str) -> dict:
        result = read(conn, key)
        if key == "daemon_state" and threading.current_thread().name == "forven-mainnet-research":
            seen.set()
        return result

    monkeypatch.setattr(mainnet_recovery, "kv", observe)

    async def run() -> None:
        async with api.lifespan(api.app):
            assert await asyncio.to_thread(seen.wait, 5)
            assert db.kv_get("daemon_state")["recovery_active"] is True

    asyncio.run(run())
    assert not pool.runtime_lock_guard(config.FORVEN_HOME)()
    tick.assert_not_called()
