"""Discord reconnects must not reset jobs owned by the current runtime."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from forven import bot, db, runtime_worker, scheduler, system_mode_policy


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
    recovery = [
        (db, "recover_dangling_runtime_tasks", Mock(return_value={})),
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


@pytest.mark.parametrize("failure", ["schema", "recovery"])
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
    monkeypatch.setattr(db, "recover_dangling_runtime_tasks", Mock(side_effect=RuntimeError("recovery")))
    gateway = SimpleNamespace(
        user=SimpleNamespace(name="fixture", id=1), agent_id=None,
        _ready_event=asyncio.Event(), _publish_available_channels=Mock(), _bootstrap=AsyncMock(),
    )
    with pytest.raises(RuntimeError, match=failure):
        asyncio.run(bot.ForvenBot.on_ready(gateway))
    assert not gateway._ready_event.is_set()
    assert acquire.call_count == release.call_count == int(failure == "recovery")
    gateway._bootstrap.assert_not_awaited()
