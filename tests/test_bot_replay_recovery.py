"""Bot replay tasks, owned rows, and shutdown must agree across restarts."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import socket
from unittest.mock import AsyncMock, Mock

import psutil
import pytest

from forven import db
from forven.bot_factory import replay_service as replay


@pytest.fixture()
def store(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(replay, "_research_cutoff", lambda: None)
    return forven_db


def _begin(config: dict | None = None) -> str:
    return db.create_bot_replay(
        bot_id="B1", config=config or {}, window_start="2026-01-01", window_end="2026-01-08",
    )


def test_late_completion_cannot_overwrite_a_final_replay(store: Path) -> None:
    replay_id = _begin()
    db.finish_bot_replay(replay_id, result={"summary": {"pnl_usd": 7.0}})
    db.finish_bot_replay(replay_id, error="late failure")
    finished = db.get_bot_replay(replay_id)
    assert finished["status"] == "done"
    assert finished["summary"] == {"pnl_usd": 7.0}


def test_closed_event_loop_leaves_no_running_placeholder(store: Path) -> None:
    with pytest.raises(RuntimeError, match="running event loop"):
        replay.start_replay({}, bot_id="B1")
    assert db.list_bot_replays(bot_id="B1") == []


def test_stop_releases_owned_rows_including_tasks_that_have_not_started(
    store: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = asyncio.Event()
    unrelated = _begin()

    async def blocked(*args: object, **kwargs: object) -> dict:
        entered.set()
        await asyncio.Event().wait()
        pytest.fail("cancelled replay continued")

    async def run() -> list[str]:
        monkeypatch.setattr(replay, "execute_replay", blocked)
        started = replay.start_replay({"name": "BTC"}, bot_id="B1")
        await entered.wait()
        waiting = replay.start_replay({"name": "ETH"}, bot_id="B2")
        with db.get_db() as conn:
            cfg = json.loads(conn.execute(
                "SELECT config FROM bot_replays WHERE id = ?", (started["id"],),
            ).fetchone()[0])
        assert cfg["_replay_owner"]["pid"] == os.getpid()
        assert cfg["_replay_owner"]["created_at"] == psutil.Process().create_time()
        assert cfg["_replay_owner"]["host"] == socket.gethostname()
        assert replay.api_get_replay(started["id"])["config"] == {"name": "BTC"}
        assert replay.recover_interrupted_replays() == 0
        await replay.shutdown_replays()
        return [started["id"], waiting["id"]]

    ids = asyncio.run(run())
    assert not replay._TASKS
    assert db.get_bot_replay(unrelated)["status"] == "running"
    for replay_id in ids:
        row = db.get_bot_replay(replay_id)
        assert row["status"] == "failed"
        assert row["finished_at"]
        assert "run" in row["error"].lower()


def test_recovery_only_changes_rows_with_a_confirmed_dead_local_owner(
    store: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def create(pid: int, **changes: object) -> str:
        owner = {"pid": pid, "created_at": 1234.5, "host": socket.gethostname(), **changes}
        return _begin({"_replay_owner": owner})

    missing, reused, zombie = create(101), create(102), create(103)
    untouched = [
        _begin(), create(104), create(105), create(101, host="another-machine"),
        create(101, created_at=None), create(-3), create(101, created_at="bad"),
    ]
    finished = create(101)
    db.finish_bot_replay(finished, result={"summary": {"pnl_usd": 9.0}})

    def process(pid: int) -> Mock:
        if pid == 101:
            raise psutil.NoSuchProcess(pid)
        if pid == 105:
            raise psutil.AccessDenied(pid)
        proc = Mock()
        proc.create_time.return_value = 2345.0 if pid == 102 else 1234.5
        proc.status.return_value = psutil.STATUS_ZOMBIE if pid == 103 else psutil.STATUS_RUNNING
        return proc

    monkeypatch.setattr(psutil, "Process", process)
    assert replay.recover_interrupted_replays() == 3
    assert replay.recover_interrupted_replays() == 0
    for replay_id in (missing, reused, zombie):
        assert db.get_bot_replay(replay_id)["status"] == "failed"
    for replay_id in untouched:
        assert db.get_bot_replay(replay_id)["status"] == "running"
    assert db.get_bot_replay(finished)["status"] == "done"


def test_bad_result_is_a_visible_failure_instead_of_an_orphan(
    store: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> str:
        monkeypatch.setattr(replay, "execute_replay", AsyncMock(return_value={"summary": {"n": object()}}))
        row = replay.start_replay({}, bot_id="B1")
        await asyncio.gather(*tuple(replay._TASKS))
        return row["id"]

    row = db.get_bot_replay(asyncio.run(run()))
    assert row["status"] == "failed"
    assert row["error"] and row["finished_at"]


@pytest.mark.parametrize("end", ["not-a-date", "NaT"])
def test_invalid_end_is_not_silently_replaced_with_today(end: str) -> None:
    with pytest.raises(ValueError, match="end date"):
        replay.replay_window(7, end)


def test_rule_replay_gives_the_api_loop_a_chance_to_cancel() -> None:
    from forven.bot_factory import replay as core
    from tests.test_bot_factory_replay import _config, _frame

    frame = _frame([100.0] * 128)
    decisions = 0

    async def run() -> None:
        async def decide(*args: object) -> core.ReplayStep:
            nonlocal decisions
            decisions += 1
            return core.ReplayStep()

        task = asyncio.create_task(core.run_replay(
            _config(), {"BTC/USDT": frame}, decide, start=frame.index[0],
        ))
        await asyncio.sleep(0)
        assert 0 < decisions < len(frame)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
