"""Drive daemon supervision with inert workers and a controlled clock."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from forven import daemon, loop_stall_watchdog


async def _wait() -> None:
    await asyncio.Event().wait()


@pytest.fixture
def inert_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_ENABLE_LIQUIDATIONS", "0")
    monkeypatch.setattr(daemon, "shutdown", asyncio.Event())
    monkeypatch.setattr(daemon, "signal", SimpleNamespace())
    monkeypatch.setattr(daemon, "time", SimpleNamespace(time=lambda: 3600.0))
    monkeypatch.setattr(daemon, "_LOOP_STALL_WATCHDOG", None)
    monkeypatch.setattr(loop_stall_watchdog, "LoopStallWatchdog", lambda _: SimpleNamespace(run=_wait, stop=Mock()))
    monkeypatch.setattr(daemon, "_refresh_active_coins", lambda: [])
    monkeypatch.setattr(daemon, "_active_coins_refresher", _wait)
    monkeypatch.setattr(daemon, "_persist_daemon_state", Mock())
    monkeypatch.setattr(daemon, "resolve_market_data_source", lambda: "binance")
    monkeypatch.setattr(daemon, "_runtime_candle_refresh_interval", lambda: 600)
    monkeypatch.setattr(daemon, "_refresh_candle_cache", AsyncMock())
    monkeypatch.setattr(daemon, "_trigger_bar_close_live_scan", AsyncMock())
    monkeypatch.setattr(daemon, "_to_thread_with_timeout", AsyncMock(return_value=None))
    monkeypatch.setattr(daemon, "autonomous_runtime_allowed", lambda: True)


@pytest.mark.parametrize("exit_kind", ["consumer", "feed", "shutdown"])
def test_daemon_replaces_only_the_exited_worker_while_running(
    inert_daemon: None, monkeypatch: pytest.MonkeyPatch, exit_kind: str,
) -> None:
    starts = {"feed": 0, "consumer": 0}
    ticks = 0

    async def work(kind: str) -> None:
        starts[kind] += 1
        if kind == exit_kind and starts[kind] == 1:
            return
        await _wait()

    class ClockedAsyncio:
        def __getattr__(self, name: str) -> Any:
            return getattr(asyncio, name)

        async def sleep(self, _: float) -> None:
            nonlocal ticks
            ticks += 1
            await asyncio.sleep(0)
            if ticks >= 5 or exit_kind == "shutdown":
                daemon.shutdown.set()

    monkeypatch.setattr(daemon, "asyncio", ClockedAsyncio())
    monkeypatch.setattr(daemon, "BinancePriceFeed", lambda **_: SimpleNamespace(start=lambda: work("feed")))
    monkeypatch.setattr(daemon, "_price_consumer", lambda *_: work("consumer"))
    state = {"last_tick_ts": 3600.0, "last_heartbeat": 3600.0}
    asyncio.run(asyncio.wait_for(daemon.async_market_loop(state), timeout=5))
    if exit_kind == "shutdown":
        assert starts == {"feed": 0, "consumer": 0}
    else:
        assert starts == {kind: (2 if exit_kind == kind else 1) for kind in starts}


def test_failed_initial_refresh_leaves_no_previous_daemon_tasks(
    inert_daemon: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon, "_refresh_active_coins", Mock(side_effect=RuntimeError("interrupted refresh")))

    async def exercise() -> None:
        with pytest.raises(RuntimeError, match="interrupted refresh"):
            await daemon.async_market_loop({})
        await asyncio.sleep(0)
        assert not [task for task in asyncio.all_tasks() if task.get_name().startswith("daemon-")]

    asyncio.run(exercise())
