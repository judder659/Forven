"""Discord reconnects must not reset jobs owned by the current runtime."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from forven import bot, db, runtime_worker, scheduler, system_mode_policy


def test_gateway_announcement_never_owns_work_or_produces_a_false_stall(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    import os

    monkeypatch.delenv("FORVEN_BOT_OWNS_RUNTIME", raising=False)
    monkeypatch.setattr(bot, "_owner_guard_enabled", lambda: True)
    monkeypatch.setattr(bot, "seed_default_agents", Mock())
    monkeypatch.setattr(runtime_worker, "_last_bot_stale_warning_at", -1000)
    lock = {"active_pid": os.getpid(), "lock_held": True, "active_pid_running": True}
    monkeypatch.setattr(runtime_worker, "_get_bot_lock_status", lambda: lock)
    gateway = SimpleNamespace(
        user=SimpleNamespace(name="fixture", id=1), agent_id=None,
        _ready_event=asyncio.Event(), _publish_available_channels=Mock(),
    )
    asyncio.run(bot.ForvenBot.on_ready(gateway))
    status = runtime_worker.get_bot_task_worker_status()
    assert status["role"] == "gateway" and not status["fresh"]
    assert not runtime_worker._bot_runtime_active()
    assert "heartbeat is stale" not in caplog.text
    # The next process must declare its own role. A missing worker still warns.
    lock["active_pid"] = os.getpid() + 1
    assert not runtime_worker._bot_runtime_active()
    assert "heartbeat is stale" in caplog.text


def test_queue_heartbeat_must_belong_to_the_current_process(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from datetime import datetime, timezone

    pid = os.getpid()
    now = datetime.now(timezone.utc).isoformat()
    db.kv_set(bot._TASK_WORKER_HEARTBEAT_KEY, {
        "pid": pid+1, "loops": {"brain": now, "agent": now}, "updated_at": now,
    })
    lock = {"active_pid": pid, "lock_held": True, "active_pid_running": True}
    monkeypatch.setattr(runtime_worker, "_get_bot_lock_status", lambda: lock)
    assert not runtime_worker._bot_runtime_active()
    worker = SimpleNamespace(agent_id=None)
    bot.ForvenBot._record_task_worker_heartbeat(worker, "agent")
    assert not runtime_worker._bot_runtime_active()
    bot.ForvenBot._record_task_worker_heartbeat(worker, "brain")
    assert runtime_worker._bot_runtime_active()


@pytest.mark.parametrize("api_active", [False, True])
def test_gateway_reconnect_keeps_inflight_work(
    monkeypatch: pytest.MonkeyPatch, api_active: bool,
) -> None:
    monkeypatch.setattr(bot, "_owner_guard_enabled", lambda: True)
    monkeypatch.setenv("FORVEN_BOT_OWNS_RUNTIME", "1")
    monkeypatch.setattr(db, "ensure_db_initialized", Mock())
    acquire = Mock(return_value=not api_active)
    release = Mock()
    monkeypatch.setattr(runtime_worker, "acquire_runtime_worker_lock", acquire)
    monkeypatch.setattr(runtime_worker, "release_runtime_worker_lock", release)
    order: list[str] = []
    recovery = [
        (db, "resume_interrupted_tasks_on_startup", Mock(side_effect=lambda: order.append("resume") or 0)),
        (db, "recover_dangling_runtime_tasks", Mock(side_effect=lambda: order.append("recover") or {})),
        (db, "recover_stale_running_tasks", Mock(return_value={})),
        (system_mode_policy, "reconcile_manual_mode_backlog", Mock(return_value={})),
        (scheduler, "reset_scheduler_job_locks", Mock(return_value=0)),
    ]
    for module, attr, operation in recovery:
        monkeypatch.setattr(module, attr, operation)

    gateway = SimpleNamespace(
        user=SimpleNamespace(name="fixture", id=1), agent_id=None,
        _ready_event=asyncio.Event(), _publish_available_channels=Mock(), _bootstrap=AsyncMock(),
    )

    async def run() -> None:
        await bot.ForvenBot.on_ready(gateway)
        assert gateway._ready_event.is_set()
        await bot.ForvenBot.on_ready(gateway)

    asyncio.run(run())
    assert gateway._publish_available_channels.call_count == 2
    gateway._bootstrap.assert_awaited_once()
    for _, _, operation in recovery:
        assert operation.call_count == int(not api_active)
    assert order == ([] if api_active else ["resume", "recover"])
    acquire.assert_called_once()
    assert release.call_count == int(not api_active)


@pytest.mark.parametrize("method", ["before_scheduler", "before_task_processor", "before_agent_runner", "before_ops_queue_recovery"])
def test_gateway_loops_wait_for_runtime_recovery(method: str) -> None:
    async def run() -> None:
        gateway = SimpleNamespace(wait_until_ready=AsyncMock(), _ready_event=asyncio.Event())
        task = asyncio.create_task(getattr(bot.ForvenBot, method)(gateway))
        await asyncio.sleep(0)
        assert not task.done()
        gateway._ready_event.set()
        await asyncio.wait_for(task, timeout=1)

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["schema", "resume", "recovery"])
def test_gateway_does_not_dispatch_when_initialization_fails(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    monkeypatch.setattr(bot, "_owner_guard_enabled", lambda: True)
    monkeypatch.setenv("FORVEN_BOT_OWNS_RUNTIME", "1")
    acquire = Mock(return_value=True)
    release = Mock()
    monkeypatch.setattr(runtime_worker, "acquire_runtime_worker_lock", acquire)
    monkeypatch.setattr(runtime_worker, "release_runtime_worker_lock", release)
    monkeypatch.setattr(db, "ensure_db_initialized", Mock(side_effect=RuntimeError("schema") if failure == "schema" else None))
    monkeypatch.setattr(db, "resume_interrupted_tasks_on_startup",
                        Mock(side_effect=RuntimeError("resume") if failure == "resume" else None, return_value=0))
    monkeypatch.setattr(db, "recover_dangling_runtime_tasks", Mock(side_effect=RuntimeError("recovery")))
    gateway = SimpleNamespace(
        user=SimpleNamespace(name="fixture", id=1), agent_id=None,
        _ready_event=asyncio.Event(), _publish_available_channels=Mock(), _bootstrap=AsyncMock(),
    )
    with pytest.raises(RuntimeError, match=failure):
        asyncio.run(bot.ForvenBot.on_ready(gateway))
    assert not gateway._ready_event.is_set()
    assert acquire.call_count == release.call_count == int(failure != "schema")
    gateway._bootstrap.assert_not_awaited()
