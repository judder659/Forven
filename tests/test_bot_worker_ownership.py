"""Lifecycle actions must target only the exact owned runner, even after PID reuse."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import signal
from types import SimpleNamespace
from unittest.mock import Mock

import psutil
import pytest

from forven import config, db
from forven.bot_factory import manager as mgr

PID = 991122
RUN = "test-run"


@pytest.fixture()
def worker(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, Mock, mgr.BotManager, str]:
    bot_id = db.create_bot({"name": "Recorded", "model": "example"})
    db.set_bot_run_id(bot_id, RUN)
    db.set_bot_status(bot_id, "running", pid=PID)
    token = mgr.issue_bot_token(bot_id, "example")
    process = Mock()
    process.cmdline.return_value = [
        "python", "-m", "forven.bot_factory.runner", "--bot-id", bot_id,
        "--parent-pid", str(os.getpid()), "--run-id", RUN,
    ]
    process.is_running.return_value = True
    process.status.return_value = psutil.STATUS_RUNNING

    def inspect(pid: int) -> Mock:
        assert pid == PID
        return process

    monkeypatch.setattr(mgr.psutil, "Process", inspect)
    monkeypatch.setattr(mgr, "sync_database_lock", Mock())
    manager = mgr.BotManager()
    manager._flatten_live_positions_on_stop = Mock(return_value=[])
    return bot_id, process, manager, token


@pytest.mark.parametrize("cause", ["access", "mismatch", "run", "module", "trailing", "timeout"])
def test_unknown_or_unconfirmed_stop_does_not_flatten_or_release(
    worker: tuple, cause: str,
) -> None:
    bot_id, process, manager, token = worker
    args = process.cmdline.return_value
    if cause == "access":
        process.cmdline.side_effect = psutil.AccessDenied(PID)
    elif cause == "mismatch":
        args[4] = "other"
    elif cause == "run":
        args[-1] = "another"
    elif cause == "module":
        args[2] += "_helper"
    elif cause == "trailing":
        args.extend(["--bot-id", bot_id])
    else:
        process.wait.side_effect = psutil.TimeoutExpired(3, PID)
    if cause != "timeout":
        assert not mgr.bot_process_is_live(bot_id)
    with pytest.raises(ValueError, match="Diagnostics"):
        manager.stop_bot(bot_id)
    assert process.kill.call_count == int(cause == "timeout")
    manager._flatten_live_positions_on_stop.assert_not_called()
    assert db.get_bot_status(bot_id)["status"] == "running"
    assert mgr.verify_bot_token(bot_id, token) == "example"


def test_confirmed_stop_clears_run_and_credentials_only_after_exit(worker: tuple) -> None:
    bot_id, process, manager, token = worker
    assert mgr.bot_process_is_live(bot_id)

    def verify(timeout: float) -> None:
        assert timeout == 2.5
        assert db.get_bot_status(bot_id)["status"] == "running"
        assert mgr.verify_bot_token(bot_id, token) == "example"
        manager._flatten_live_positions_on_stop.assert_not_called()

    process.wait.side_effect = verify
    assert manager.stop_bot(bot_id, timeout=2.5)["status"] == "stopped"
    assert not db.get_bot_run_id(bot_id) and not mgr.verify_bot_token(bot_id, token)
    manager._flatten_live_positions_on_stop.assert_called_once()


@pytest.mark.parametrize("platform", ["nt", "posix"])
@pytest.mark.parametrize("sibling", [False, True])
def test_shutdown_marks_only_owned_runner_for_graceful_exit(
    worker: tuple, monkeypatch: pytest.MonkeyPatch, platform: str, sibling: bool,
) -> None:
    bot_id, process, manager, token = worker
    if sibling:
        process.cmdline.return_value[6] = str(os.getpid() + 1)
    monkeypatch.setattr(mgr, "os", SimpleNamespace(name=platform, getpid=os.getpid))
    monkeypatch.setattr(signal, "CTRL_BREAK_EVENT", 1, raising=False)
    manager.shutdown_all()
    assert process.terminate.call_count == int(platform == "posix" and not sibling)
    assert process.send_signal.call_count == int(platform == "nt" and not sibling)
    assert process.wait.call_count == int(not sibling)
    process.kill.assert_not_called()
    # A server shutdown is recoverable. It is not an operator Stop.
    assert db.get_bot_status(bot_id)["status"] == "running"
    assert mgr.verify_bot_token(bot_id, token)


@pytest.mark.parametrize("change", ["owner", "heartbeat", "sibling", "stale"])
def test_monitor_rechecks_owner_and_heartbeat(worker: tuple, change: str) -> None:
    bot_id, process, manager, token = worker
    now = datetime.now(timezone.utc)
    with db.get_db() as conn:
        conn.execute("UPDATE bot_status SET last_heartbeat=? WHERE bot_id=?", ((now - timedelta(hours=1)).isoformat(), bot_id))
    [status] = db.get_running_bots()
    if change == "owner":
        db.set_bot_run_id(bot_id, "replacement")
    elif change == "heartbeat":
        db.heartbeat_bot(bot_id)
    elif change == "sibling":
        process.cmdline.return_value[6] = str(os.getpid() + 1)
    if change == "sibling":
        with pytest.raises(ValueError, match="verify"):
            manager._check_runner(status, now)
    else:
        manager._check_runner(status, now)
    assert process.kill.call_count == process.wait.call_count == int(change == "stale")
    assert (db.get_bot_status(bot_id)["status"] == "error") == (change == "stale")
    assert bool(mgr.verify_bot_token(bot_id, token)) == (change != "stale")


def test_another_workers_lifecycle_lock_cannot_be_ignored(worker: tuple) -> None:
    bot_id, process, manager, _ = worker
    with mgr.FileLock(config.FORVEN_HOME / "bot-locks" / f"{mgr._digest(bot_id)}.lock"):
        with pytest.raises(ValueError, match="Another Forven process"):
            manager.stop_bot(bot_id)
        process.kill.assert_not_called()
    with mgr.bot_transition_lock(bot_id):
        assert manager.stop_bot(bot_id)["status"] == "stopped"


def test_spawn_failure_releases_its_claim_and_token(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bot_id = db.create_bot({"name": "Grid", "bot_type": "grid",
                            "rule_params": {"pair": "BTC", "lower": 10, "upper": 11, "levels": 3}})
    manager = mgr.BotManager()
    monkeypatch.setattr(mgr, "bot_sandbox_status", lambda: None)
    from forven.api_domains import bot_factory as api

    failure = OSError("cannot spawn from private-path")
    monkeypatch.setattr(manager, "_spawn_unsandboxed", Mock(side_effect=failure))
    monkeypatch.setattr(mgr.BotManager, "get_instance", lambda: manager)
    with pytest.raises(OSError) as local_error:
        manager.start_bot(bot_id)
    assert local_error.value is failure
    assert db.get_bot_status(bot_id)["status"] == "stopped"
    assert not db.get_bot_run_id(bot_id) and not db.kv_get(mgr._kv_key(bot_id))
    with pytest.raises(ValueError, match="process permissions") as api_error:
        api.api_start_bot(bot_id)
    assert "private-path" not in str(api_error.value)
    assert db.get_bot_status(bot_id)["status"] == "stopped"
    assert not db.get_bot_run_id(bot_id) and not db.kv_get(mgr._kv_key(bot_id))
    assert bot_id not in manager._processes


def test_paused_worker_can_check_risk_and_close_but_cannot_open_or_reset_its_own_status(worker: tuple) -> None:
    from forven.api_domains import bot_factory as api

    bot_id, process, _, token = worker
    trade_id = db.execute_bot_trade(bot_id=bot_id, ticker="BTC/USDT", direction="long", qty=1, price=100)
    db.set_bot_status(bot_id, "paused", error_message="Operator")
    assert not mgr.bot_process_is_live(bot_id)
    own = {"bot_id": bot_id}
    assert api.api_bot_read(bot_id, token, "get_bot", own)["result"]["runtime_status"] == "paused"
    assert api.api_bot_write(bot_id, token, "heartbeat_bot", own) == {"result": None}
    with pytest.raises(PermissionError):
        api.api_bot_write(bot_id, token, "execute_bot_trade",
                          dict(own, ticker="ETH/USDT", direction="long", qty=1, price=10))
    with pytest.raises(PermissionError):
        api.api_bot_write(bot_id, token, "set_bot_status", dict(own, status="running"))
    with pytest.raises(PermissionError):
        api.api_bot_write(bot_id, token, "set_bot_status", dict(own, status="paused", pid=1))
    result = api.api_bot_write(bot_id, token, "close_bot_trade", {"trade_id": trade_id, "exit_price": 90})
    assert result["result"]["updated"]
    process.cmdline.return_value[-1] = "replacement"
    with pytest.raises(PermissionError):
        api.api_bot_read(bot_id, token, "get_bot", own)


@pytest.mark.parametrize("method", ["kill_all", "shutdown_all"])
def test_emergency_stop_and_shutdown_include_paused_processes(worker: tuple, method: str) -> None:
    bot_id, process, manager, _ = worker
    db.set_bot_status(bot_id, "paused", error_message="Operator")
    assert db.get_running_bots() == []
    getattr(manager, method)()
    process.wait.assert_called_once()
    assert db.get_bot_status(bot_id)["status"] == ("paused" if method == "shutdown_all" else "stopped")


def test_daily_pause_releases_only_after_utc_reset_for_same_run_and_never_clears_errors(worker: tuple) -> None:
    from forven.api_domains import bot_factory as api

    bot_id, _, _, token = worker
    db.increment_bot_errors(bot_id)
    db.increment_bot_llm_calls(bot_id)
    db.set_bot_status(bot_id, "paused", error_message="Daily LLM cap reached: 1 calls")

    def release(run_id: str = RUN) -> bool:
        result = api.api_bot_write(bot_id, token, "resume_bot_after_daily_cap", {"bot_id": bot_id, "run_id": run_id})
        return result["result"]

    assert not release()
    with db.get_db() as conn:
        conn.execute("UPDATE bot_status SET llm_calls_reset_date = '2024-01-01' WHERE bot_id = ?", (bot_id,))
    assert not release("stale")
    assert release()
    status = db.get_bot_status(bot_id)
    assert status["status"] == "running" and status["consecutive_errors"] == 1
    db.set_bot_status(bot_id, "paused", error_message="Max drawdown breached")
    assert not release()
    with pytest.raises(PermissionError):
        api.api_bot_write(bot_id, token, "set_bot_status", {
            "bot_id": bot_id, "status": "paused", "error_message": "Daily LLM cap reached: 1 calls",
        })
    assert db.get_bot_status(bot_id)["error_message"] == "Max drawdown breached"


@pytest.mark.parametrize("status", ["running", "paused"])
def test_heartbeat_updates_only_its_active_run(worker: tuple, status: str) -> None:
    bot_id, _, _, _ = worker
    db.set_bot_status(bot_id, status)
    with db.get_db() as conn:
        conn.execute("UPDATE bot_status SET last_heartbeat=NULL WHERE bot_id=?", (bot_id,))
    assert db.heartbeat_bot(bot_id, run_id="other") is False
    assert db.get_bot_status(bot_id)["last_heartbeat"] is None
    assert db.heartbeat_bot(bot_id, run_id=RUN) is True
    assert db.get_bot_status(bot_id)["last_heartbeat"]
    db.set_bot_status(bot_id, "error")
    assert db.heartbeat_bot(bot_id, run_id=RUN) is False


@pytest.mark.asyncio
async def test_api_drain_stops_runner_for_recovery_before_stale_check(
    worker: tuple, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uvicorn

    from forven import api

    bot_id, process, manager, token = worker
    server = uvicorn.Server(uvicorn.Config(api.app, log_config=None))
    monkeypatch.setattr(signal, "getsignal", lambda sig: server.handle_exit)
    assert not api._server_draining()
    server.should_exit = True
    with db.get_db() as conn:
        conn.execute("UPDATE bot_status SET last_heartbeat='2000-01-01T00:00:00Z' WHERE bot_id=?", (bot_id,))
    monkeypatch.setattr(manager, "_respawn_exited_survivors", Mock(side_effect=AssertionError("tried to respawn")))
    monkeypatch.setattr(signal, "CTRL_BREAK_EVENT", 1, raising=False)
    await manager.monitor_bots(stopping=api._server_draining)
    manager._respawn_exited_survivors.assert_not_called()
    process.wait.assert_called_once()
    process.kill.assert_not_called()
    assert db.get_bot_status(bot_id)["status"] == "running"
    assert db.get_bot_run_id(bot_id) == RUN
    assert mgr.verify_bot_token(bot_id, token)


def test_heartbeat_lock_timeout_does_not_refresh_or_retire_the_worker(
    worker: tuple, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    bot_id, _, _, _ = worker
    before = db.get_bot_status(bot_id)
    writer = Mock(side_effect=sqlite3.OperationalError("database is locked"))
    monkeypatch.setattr(db, "get_db_immediate", writer)
    assert db.heartbeat_bot(bot_id, run_id=RUN) is None
    writer.assert_called_once_with(timeout_seconds=3.0)
    assert db.get_bot_status(bot_id) == before
