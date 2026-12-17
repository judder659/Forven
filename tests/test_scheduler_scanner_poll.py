"""A foreground drain must not stall the two scanner jobs or reorder other work."""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import pytest

from forven import scheduler
from forven.db import get_db

_EXEC = "forven-scanner-hourly"
_SIGNAL = "forven-scanner-signal"


def _insert(job_id: str, kind: str, age: int) -> None:
    due = datetime.now(timezone.utc) - timedelta(minutes=age)
    with get_db() as conn:
        conn.execute(
            """INSERT INTO scheduler_jobs
            (id, name, enabled, schedule_type, schedule_expr, timezone, command, payload, next_run_at)
            VALUES (?, ?, 1, 'interval', '300000', 'UTC', ?, ?, ?)""",
            (job_id, job_id, job_id, json.dumps({"kind": kind}), due.isoformat()),
        )


def _row(job_id: str) -> dict:
    with get_db() as conn:
        return dict(conn.execute("SELECT * FROM scheduler_jobs WHERE id = ?", (job_id,)).fetchone())


@pytest.fixture(autouse=True)
def _jobs(forven_db, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scheduler, "_apply_runtime_scheduler_overrides", lambda: None)
    monkeypatch.setattr(scheduler, "_sync_data_collector_cadence", lambda: None)
    monkeypatch.setattr(scheduler, "is_autonomy_paused", lambda: False)
    monkeypatch.setattr(scheduler, "is_user_active", lambda: False)
    monkeypatch.setattr(scheduler, "_SCHEDULER_BACKGROUND_TASKS", set())
    monkeypatch.setattr(scheduler, "_SCHEDULER_BACKGROUND_JOB_IDS", set())
    monkeypatch.setattr(scheduler, "_ZOMBIE_JOB_THREADS", {})
    _insert("watchdog", "exec_quality_watchdog", 12)  # serial job, unlike probation


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(3):
        while not condition():  # noqa: ASYNC110 - wait for the committed SQLite row
            await asyncio.sleep(0.01)


async def _drain_tasks() -> None:
    await asyncio.gather(*list(scheduler._SCHEDULER_BACKGROUND_TASKS), return_exceptions=True)


@pytest.mark.asyncio
async def test_scanners_run_during_serial_watchdog_and_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    # The old due snapshot includes execution. Signal becomes due mid-drain.
    _insert(_EXEC, "scanner_run", 10)
    payload = json.dumps({"kind": "scanner_run", "execute_positions": False, "timeout_seconds": 105})
    with get_db() as conn:
        conn.execute("UPDATE scheduler_jobs SET payload=? WHERE id=?", (payload, _EXEC))
    _insert("pool", "paper_pool_tick", 9)
    _insert("graduation", "live_graduation_scan", 8)
    _insert("mirror", "propr_mirror_tick", 7)
    release, finish = asyncio.Event(), asyncio.Event()
    calls: list[str] = []
    received: list[tuple[str, str]] = []

    async def run(job: dict) -> tuple[str, None]:
        calls.append(job["id"])
        if job["id"] == "watchdog":
            await release.wait()
        if job["id"] == "pool":
            await finish.wait()
        if job["id"] == _EXEC:
            received.append((job["schedule_expr"], job["payload"]))
        return "ok", None

    monkeypatch.setattr(scheduler, "run_job", run)
    task = asyncio.create_task(scheduler.tick(scanner_poll_seconds=0.02))
    try:
        await _until(lambda: _row(_EXEC)["last_status"] == "ok")
        assert calls == ["watchdog", _EXEC]
        assert _row("watchdog")["running_since"]
        release.set()
        await _until(lambda: "pool" in calls)
        _insert(_SIGNAL, "scanner_signal_run", 1)
        await _until(lambda: _row(_SIGNAL)["last_status"] == "ok")
        assert calls == ["watchdog", _EXEC, "pool", _SIGNAL]
        assert _row("pool")["running_since"]
    finally:
        release.set()
        finish.set()
        await task
        await _drain_tasks()
    assert calls == ["watchdog", _EXEC, "pool", _SIGNAL, "graduation", "mirror"]
    assert not _row("watchdog")["running_since"]
    assert received == [("300000", payload)]


@pytest.mark.asyncio
async def test_scanner_poll_preserves_busy_lock_pause_and_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    _insert(_EXEC, "scanner_run", 1)
    paused = False
    hold, stop = asyncio.Event(), asyncio.Event()
    calls: list[str] = []

    async def run(job: dict) -> tuple[str, None]:
        calls.append(job["id"])
        if job["id"] == "watchdog":
            await stop.wait()
        elif job["id"] == _EXEC:
            await hold.wait()
        return "ok", None

    monkeypatch.setattr(scheduler, "run_job", run)
    monkeypatch.setattr(scheduler, "is_autonomy_paused", lambda: paused)
    task = asyncio.create_task(scheduler.tick(scanner_poll_seconds=0.02))
    try:
        await _until(lambda: _EXEC in calls)
        claimed = _row(_EXEC)["running_since"]
        assert claimed
        paused = True
        _insert(_SIGNAL, "scanner_signal_run", 1)
        await _until(lambda: _row(_SIGNAL)["last_status"] == "paused")
        assert _row(_EXEC)["running_since"] == claimed
        assert calls == ["watchdog", _EXEC]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        hold.set()
        await _drain_tasks()
    assert not any(t.get_name() == "forven-scheduler-scan-poll" for t in asyncio.all_tasks())
    assert _row(_EXEC)["last_status"] == "ok"


@pytest.mark.asyncio
async def test_scanner_poll_retries_reads_and_respects_zombie_and_disable(monkeypatch: pytest.MonkeyPatch) -> None:
    _insert(_EXEC, "scanner_run", 3)
    _insert(_SIGNAL, "scanner_signal_run", 2)
    zombie: concurrent.futures.Future = concurrent.futures.Future()
    scheduler._ZOMBIE_JOB_THREADS[_EXEC] = [zombie]
    release = asyncio.Event()
    calls: list[str] = []
    visits = 0
    enabled = scheduler.get_enabled_jobs

    def read() -> list[dict]:
        nonlocal visits
        visits += 1
        if visits == 2:
            raise RuntimeError("temporary scheduler read failure")
        return enabled()

    async def run(job: dict) -> tuple[str, None]:
        calls.append(job["id"])
        if job["id"] == "watchdog":
            scheduler.enable_job(_SIGNAL, False)
            await release.wait()
        return "ok", None

    monkeypatch.setattr(scheduler, "get_enabled_jobs", read)
    monkeypatch.setattr(scheduler, "run_job", run)
    task = asyncio.create_task(scheduler.tick(scanner_poll_seconds=0.02))
    try:
        await _until(lambda: visits >= 4)
        assert calls == ["watchdog"]
        zombie.set_result(None)
        await _until(lambda: _row(_EXEC)["last_status"] == "ok")
    finally:
        release.set()
        await task
        await _drain_tasks()
    assert calls == ["watchdog", _EXEC]
    assert not _row(_SIGNAL)["running_since"]


@pytest.mark.asyncio
async def test_poll_requires_matching_scanner_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    release = asyncio.Event()
    calls: list[str] = []
    reads = 0
    enabled = scheduler.get_enabled_jobs

    def read() -> list[dict]:
        nonlocal reads
        reads += 1
        return enabled()

    async def run(job: dict) -> tuple[str, None]:
        calls.append(job["id"])
        if job["id"] == "watchdog":
            _insert(_SIGNAL, "scanner_run", 3)
            _insert(_EXEC, "scanner_signal_run", 2)
            _insert("other", "scanner_run", 1)
            await release.wait()
        return "ok", None

    monkeypatch.setattr(scheduler, "get_enabled_jobs", read)
    monkeypatch.setattr(scheduler, "run_job", run)
    task = asyncio.create_task(scheduler.tick(scanner_poll_seconds=0.02))
    try:
        await _until(lambda: reads >= 4)
    finally:
        release.set()
        await task
        await _drain_tasks()
    assert calls == ["watchdog"]


@pytest.mark.asyncio
async def test_collector_keeps_running_during_foreground_drain(monkeypatch: pytest.MonkeyPatch) -> None:
    collector = "forven-data-sla-collector"
    _insert(collector, "data_sla_collect", 2)
    release = asyncio.Event()
    calls: list[str] = []

    async def run(job: dict) -> tuple[str, None]:
        calls.append(job["id"])
        if job["id"] == "watchdog":
            await release.wait()
        return "ok", None

    monkeypatch.setattr(scheduler, "run_job", run)
    task = asyncio.create_task(scheduler.tick(scanner_poll_seconds=0.02))
    try:
        await _until(lambda: _row(collector)["last_status"] == "ok")
        assert _row("watchdog")["running_since"]
    finally:
        release.set()
        await task
        await _drain_tasks()
    assert calls == ["watchdog", collector]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["same", "different_bar", "faster_signals", "busy", "failure", "disabled"])
async def test_only_matching_successful_scans_share_signal_work(
    monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from unittest.mock import Mock

    from forven import scanner

    _insert(_SIGNAL, "scanner_signal_run", 1)
    _insert(_EXEC, "scanner_run", 1)
    with get_db() as conn:
        if case != "different_bar":
            conn.execute("UPDATE scheduler_jobs SET next_run_at=(SELECT next_run_at FROM scheduler_jobs WHERE id=?) "
                         "WHERE id=?", (_EXEC, _SIGNAL))
        if case == "faster_signals":
            conn.execute("UPDATE scheduler_jobs SET schedule_expr='60000' WHERE id=?", (_SIGNAL,))
        if case == "busy":
            conn.execute("UPDATE scheduler_jobs SET running_since=? WHERE id=?",
                         (datetime.now(timezone.utc).isoformat(), _EXEC))
    if case == "disabled":
        scheduler.enable_job(_EXEC, False)
    execution = Mock(side_effect=RuntimeError("scan failed") if case == "failure" else None)
    signal = Mock()
    monkeypatch.setattr(scanner, "run_scan", execution)
    monkeypatch.setattr(scanner, "run_signal_scan", signal)
    jobs = [j for j in scheduler.get_enabled_jobs() if j["id"] in {_EXEC, _SIGNAL}]
    await scheduler._dispatch_due_jobs(sorted(jobs, key=lambda j: j["id"] != _SIGNAL), datetime.now(timezone.utc))
    await _drain_tasks()
    assert execution.call_count == int(case not in ("busy", "disabled"))
    assert signal.call_count == int(case != "same")
    assert _row(_SIGNAL)["last_status"] == "ok"
    assert _row(_SIGNAL)["running_since"] is None
    if case not in ("busy", "disabled"):
        assert _row(_EXEC)["last_status"] == ("error" if case == "failure" else "ok")


@pytest.mark.asyncio
async def test_cancel_signal_wait_preserves_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    _insert(_SIGNAL, "scanner_signal_run", 1)
    release = asyncio.Event()
    execution = asyncio.create_task(release.wait())
    signal = asyncio.create_task(scheduler.run_job({**_row(_SIGNAL), "_same_bar_execution": execution}))
    try:
        await asyncio.sleep(0)
        signal.cancel()
        with pytest.raises(asyncio.CancelledError):
            await signal
        assert not execution.done()
    finally:
        release.set()
        await execution


@pytest.mark.asyncio
async def test_probation_paper_review_does_not_delay_serial_work(monkeypatch: pytest.MonkeyPatch) -> None:
    _insert("forven-probation-watchdog", "probation_tick", 15)
    started, finish = asyncio.Event(), asyncio.Event()

    async def run(job: dict) -> tuple[str, None]:
        if job["id"] == "forven-probation-watchdog":
            started.set()
            await finish.wait()
        return "ok", None

    monkeypatch.setattr(scheduler, "run_job", run)
    task = asyncio.create_task(scheduler.tick(scanner_poll_seconds=0.02))
    try:
        await asyncio.wait_for(started.wait(), 3)
        await _until(lambda: _row("watchdog")["last_status"] == "ok")
        assert _row("forven-probation-watchdog")["running_since"]
    finally:
        finish.set()
        await task
        await _drain_tasks()
    assert _row("forven-probation-watchdog")["last_status"] == "ok"
