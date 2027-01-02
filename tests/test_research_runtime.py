"""Ordinary paper runtime with recording loop stand-ins. No providers or venues."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
import os
from pathlib import Path
import subprocess
import sys
import threading
from unittest.mock import Mock

import pytest

from forven import api, config, daemon, db, runtime_stack as stack, runtime_worker as pool, scheduler, system_pause
from forven.research_missions import policy, portfolio, research_pilot as pilot, research_policy as grants, research_runner as runner
from tests.mission_helpers import scalar
from tests.socketpair_support import allow_socketpair_connect
from tests.test_research_policy import FLAGS
from tests.test_runtime_owner_lifecycle import sterile_boot as sterile_boot


@pytest.fixture
def runtime(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for flag in FLAGS:
        monkeypatch.setenv(flag, "1")
    monkeypatch.setenv("FORVEN_API_CONTROL_PLANE_ONLY", "0")
    monkeypatch.setenv("FORVEN_RESEARCH_RUNTIME", "1")
    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "paper")
    monkeypatch.setenv("FORVEN_SUPERVISED_PAPER", "1")
    monkeypatch.setenv("FORVEN_ALLOW_MAINNET", "0")
    monkeypatch.setenv("FORVEN_ALLOW_PROPR_LIVE", "0")
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
    monkeypatch.setenv("FORVEN_API_RUNTIME_START_DELAY_SECONDS", "0")
    for key in ("FORVEN_RESEARCH_RUNNER", "FORVEN_RESEARCH_SHADOW_CLOCK"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("socket.socket.connect", lambda *args: pytest.fail("Unexpected network access"))
    monkeypatch.setattr(stack, "STOPPING", threading.Event())
    monkeypatch.setattr(pool, "FORVEN_HOME", config.FORVEN_HOME)
    monkeypatch.setattr(pool, "_runtime_worker_lock_fd", None)
    monkeypatch.setattr(pool, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(pool, "_mission_handlers", None)
    monkeypatch.setattr(pool, "_mission_turn", True)
    monkeypatch.setattr(pool, "_active_agent_tasks", set())
    monkeypatch.setattr(pool, "_agent_claim_lock", None)
    for name in ("on_live_attribution", "on_live_engine_replay", "on_scheduled_backup"):
        monkeypatch.setattr(scheduler, name, lambda callback: None)
    with db.get_db_immediate() as conn:
        conn.execute("INSERT INTO agents(id,name,role,enabled) VALUES ('simulation-agent','Sim','simulation-agent',1)")
    system_pause.set_system_mode("auto")
    try:
        yield
    finally:
        pool.release_runtime_worker_lock()


def _grant(version: int = 0, mode: str = "autonomous") -> dict:
    return pilot.change(grants.Change(expected_version=version, mode=mode, grant={
        "scopes": ["synthetic"], "max_experiments": 1, "concurrency": 1,
        "expires_at": (datetime.fromisoformat(policy.now()) + timedelta(days=3)).isoformat(),
        "daily_tokens": 16, "weekly_tokens": 16,
    }))


def _owner() -> Callable[[], bool]:
    assert pool.acquire_runtime_worker_lock()
    assert not pool.acquire_runtime_worker_lock()
    return pool.runtime_lock_guard(config.FORVEN_HOME)


def test_runtime_requires_explicit_isolation_and_exclusive_switches(
    runtime: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    assert grants.enabled() and pilot.status()["effective_mode"] == "directed"
    assert runner.tick() == "off"  # foreground ownership never inferred
    assert runner.runtime_tick(lambda: False) == "off"
    assert not scalar("SELECT count(*) FROM research_runner_slots")
    for key, wrong in (
        *((key, "0") for key in FLAGS if key != "FORVEN_API_CONTROL_PLANE_ONLY"),
        ("FORVEN_API_CONTROL_PLANE_ONLY", "1"), ("FORVEN_RESEARCH_RUNTIME", "0"),
        ("FORVEN_SUPERVISED_PAPER", "0"), ("FORVEN_EXECUTION_MODE", "live"),
        ("FORVEN_ALLOW_MAINNET", "1"), ("FORVEN_ALLOW_PROPR_LIVE", "1"),
        ("FORVEN_RESEARCH_RUNNER", "1"), ("FORVEN_RESEARCH_SHADOW_CLOCK", "1"),
        ("FORVEN_HOME", str(tmp_path / "missing")), ("FORVEN_HOME", "relative"),
    ):
        with monkeypatch.context() as off:
            off.setenv(key, wrong)
            assert not grants.enabled() and not portfolio.proposals_enabled(), key
            assert runner.runtime_tick(lambda: True) == "off"
    assert not (tmp_path / "missing").exists()
    with monkeypatch.context() as default:
        default.setattr(Path, "home", lambda: config.FORVEN_HOME.parent)
        assert not grants.enabled()
    with monkeypatch.context() as wrong_db:
        wrong_db.setattr(db, "FORVEN_DB", tmp_path / "elsewhere.db")
        assert not grants.enabled()
    threads: list[threading.Thread] = []
    stack.start_research_coordinator(threads)
    assert not threads  # no runtime lock
    assert not scalar("SELECT count(*) FROM research_policy_versions")


def test_foreground_and_runtime_grants_cannot_cross(
    runtime: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def foreground(env: pytest.MonkeyPatch) -> None:
        env.delenv("FORVEN_RESEARCH_RUNTIME")
        env.setenv("FORVEN_API_CONTROL_PLANE_ONLY", "1")

    with monkeypatch.context() as other:
        foreground(other)
        grant = _grant()
        assert grant["effective_mode"] == "autonomous" and grant["coordinator"] == "foreground"
    assert pilot.status()["effective_mode"] == "stopped"
    assert pilot.status()["coordinator"] == "runtime"
    owner = _owner()
    assert runner.runtime_tick(owner) == "inactive"
    assert not scalar("SELECT count(*) FROM research_decisions")
    assert _grant(1)["effective_mode"] == "autonomous"
    assert runner.runtime_tick(owner) == "completed"
    with monkeypatch.context() as other:
        foreground(other)
        other.setenv("FORVEN_RESEARCH_RUNNER", "1")
        assert pilot.status()["effective_mode"] == "stopped"
        assert runner.tick() == "inactive"
        assert not pilot.cycle(pilot.Cycle(expected_version=2))["id"]
        assert scalar("SELECT status FROM research_attempts") == "queued"


def test_new_runtime_owner_rejects_predecessor_and_uses_only_existing_worker(
    runtime: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _grant()
    guard = _owner()
    original = pilot.cycle

    def takeover(request: pilot.Cycle, *, runner_token: str) -> dict:
        pool.release_runtime_worker_lock()
        assert _owner()()
        return original(request, runner_token=runner_token)

    with monkeypatch.context() as changed:
        changed.setattr(pilot, "cycle", takeover)
        assert runner.runtime_tick(guard) == "failed"
    assert not guard()
    assert not scalar("SELECT count(*) FROM research_decisions")
    owner = pool.runtime_lock_guard(config.FORVEN_HOME)
    assert runner.runtime_tick(owner) == "waiting"
    later = datetime.fromisoformat(policy.now()) + timedelta(minutes=6)
    monkeypatch.setattr(policy, "now", lambda: later.isoformat())
    assert runner.runtime_tick(owner) == "completed"
    assert scalar("SELECT status FROM research_attempts") == "queued"
    assert not scalar("SELECT count(*) FROM research_reservations")
    db.init_db()
    assert runner.runtime_tick(owner) == "waiting"
    stack.configure_scheduler()

    async def process() -> None:
        assert await pool.process_agent_tasks_once(concurrency=1) == 1
        await asyncio.gather(*pool._active_agent_tasks)
        assert await pool.process_agent_tasks_once(concurrency=1) == 0

    asyncio.run(process())
    assert scalar("SELECT state FROM research_missions") == "completed"
    assert scalar("SELECT count(*) FROM research_reservations") == 1
    assert scalar("SELECT count(*) FROM research_grant_usage") == 1
    assert scalar("SELECT count(*) FROM agent_tasks") == 1
    assert not scalar("SELECT count(*) FROM gauntlet_workflows")


def test_pause_and_stop_revoke_without_reclaiming_legacy_work(runtime: None) -> None:
    owner = _owner()
    _grant()
    assert runner.runtime_tick(owner) == "completed"
    system_pause.set_system_paused(True)
    assert runner.runtime_tick(owner) == "inactive"
    assert scalar("SELECT state FROM research_missions") == "cancelled"
    system_pause.set_system_paused(False)
    assert pilot.status()["effective_mode"] == "stopped"
    _grant(1, "assisted")
    assert runner.runtime_tick(owner) == "completed"
    assert scalar("SELECT count(*) FROM research_missions") == 1
    pilot.change(grants.Change(expected_version=2, mode="stopped"))
    assert runner.runtime_tick(owner) == "inactive"
    assert not scalar("SELECT count(*) FROM research_reservations")
    assert pilot.status()["legacy"]["owner"] == "legacy"


def test_owned_threads_coexist_and_drain_before_handoff(
    runtime: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = _owner()
    _grant()
    observations = {name: threading.Event() for name in ("scheduler", "agent", "brain", "daemon")}
    entered, resume, released = threading.Event(), threading.Event(), threading.Event()

    def observe(name: str) -> Callable:
        async def loop(**_kwargs: object) -> None:
            observations[name].set()
            await asyncio.Event().wait()
        return loop

    # Real startup barrier and cancellation. The four ordinary loops record
    # presence without contacting any services. Recovery already finished.
    monkeypatch.setattr(stack, "prepare_runtime", stack.configure_scheduler)
    monkeypatch.setattr(scheduler, "run_scheduler_loop", observe("scheduler"))
    monkeypatch.setattr(pool, "run_headless_agent_loop", observe("agent"))
    monkeypatch.setattr(pool, "run_headless_brain_loop", observe("brain"))
    monkeypatch.setattr(daemon, "run_in_loop", observe("daemon"))
    monkeypatch.setattr(daemon, "shutdown", asyncio.Event())
    db.kv_set("daemon_state", {"recovery_active": False, "recovery_status": "ok"})
    original = pilot.cycle

    def pause(request: pilot.Cycle, *, runner_token: str) -> dict:
        entered.set()
        assert resume.wait(20)
        return original(request, runner_token=runner_token)

    def unlock() -> None:
        pool.release_runtime_worker_lock()
        released.set()

    monkeypatch.setattr(pilot, "cycle", pause)
    threads = stack.start_runtime_threads()
    try:
        assert len(threads) == 5
        assert all(event.wait(10) for event in observations.values())
        assert entered.wait(10)
        stack.finish_runtime_shutdown(threads, unlock, timeout_seconds=0.1, interrupt_tasks=False)
        assert owner() and not released.is_set()
    finally:
        resume.set()
        if not stack.STOPPING.is_set():
            stack.finish_runtime_shutdown(threads, unlock, interrupt_tasks=False)
        assert released.wait(10)
    assert not owner()
    assert not any(t.is_alive() for t in threads)
    assert not scalar("SELECT count(*) FROM research_decisions")
    assert scalar("SELECT result FROM research_runner_slots") == "failed"


def test_api_fallback_waits_for_recovery_and_releases_owner(
    sterile_boot: Mock, runtime: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _grant()
    seen = threading.Event()
    read = db.kv_get

    def observe(key: str, default: object = None) -> object:
        state = read(key, default)
        if key == "daemon_state" and threading.current_thread().name == "forven-research-coordinator":
            seen.set()
        return state

    monkeypatch.setattr(db, "kv_get", observe)

    async def run() -> None:
        async with api.lifespan(api.app):
            assert await asyncio.to_thread(seen.wait, 10)
            assert pool.runtime_lock_guard(config.FORVEN_HOME)()
            assert read("daemon_state")["recovery_active"] is True
        assert not pool.runtime_lock_guard(config.FORVEN_HOME)()

    asyncio.run(run())
    assert not scalar("SELECT count(*) FROM research_runner_slots")


@allow_socketpair_connect()
def _interrupt_after_dispatch() -> None:
    """Subprocess only. The decision and task commit before the runner can report success."""
    import socket

    def offline(*args: object) -> None:
        raise AssertionError("Unexpected network access")

    socket.socket.connect = offline
    original = pilot.cycle

    def interrupt(request: pilot.Cycle, *, runner_token: str) -> dict:
        assert original(request, runner_token=runner_token)["id"]
        os._exit(74)

    pilot.cycle = interrupt
    _owner()
    threads: list[threading.Thread] = []
    stack.start_research_coordinator(threads)
    assert len(threads) == 1
    threads[0].join(timeout=20)
    raise AssertionError("Coordinator did not dispatch a decision")


def test_process_crash_after_commit_preserves_one_task_and_one_debit(
    runtime: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _grant()
    db.kv_set("daemon_state", {"recovery_active": False, "recovery_status": "ok"})
    home = tmp_path / "child-home"
    home.mkdir()
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "LANG", *FLAGS) if key in os.environ}
    env.update(
        HOME=str(home), USERPROFILE=str(home), TMP=str(home), TEMP=str(home), TMPDIR=str(home),
        FORVEN_HOME=str(config.FORVEN_HOME), FORVEN_EXECUTION_MODE="paper", FORVEN_RESEARCH_RUNTIME="1",
        FORVEN_SUPERVISED_PAPER="1", FORVEN_ALLOW_MAINNET="0", FORVEN_ALLOW_PROPR_LIVE="0",
        FORVEN_DATA_DIR=str(home / "market"), FORVEN_REPO_RESULTS_DIR=str(home / "results"),
        OPENBLAS_NUM_THREADS="1", FORVEN_BACKTEST_PROCESS_ISOLATION="0", FORVEN_DEFAULT_SEED_DATA="",
    )
    process = subprocess.run(
        [sys.executable, "-c", "from tests.test_research_runtime import _interrupt_after_dispatch as run; run()"],
        cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True, timeout=60,
    )
    assert process.returncode == 74, process.stderr[-2000:]
    owner = _owner()
    assert runner.runtime_tick(owner) == "waiting"
    assert scalar("SELECT result FROM research_runner_slots") == "running"
    assert scalar("SELECT status FROM research_attempts") == "queued"
    assert scalar("SELECT count(*) FROM research_grant_usage") == 1
    assert scalar("SELECT count(*) FROM research_decisions") == 1
    assert scalar("SELECT count(*) FROM agent_tasks") == 1
    assert not scalar("SELECT count(*) FROM research_reservations")

    # Restart the real scheduler, Brain and agent loops with no due jobs.
    # Stand in for the market daemon. No live account or feed is opened.
    started, scheduled, brain, measured = (threading.Event() for _ in range(4))
    heartbeat = pool._write_api_task_worker_heartbeat
    success = scheduler._record_scheduler_tick_success
    run_comparison = pool.run_research_step

    def record(loop_name: str, **details: object) -> None:
        heartbeat(loop_name, **details)
        if loop_name == "brain" and "processed" in details and not details.get("error"):
            brain.set()

    async def comparison(process_one: Callable[[], bool]) -> bool:
        # The agent heartbeat counts scheduled tasks. Wait for the underlying
        # comparison to finish before checking its receipts.
        result = await run_comparison(process_one)
        if result:
            measured.set()
        return result

    def successful_tick() -> None:
        success()
        scheduled.set()

    async def paper_daemon() -> None:
        db.kv_set("daemon_state", {"recovery_active": False, "recovery_status": "skipped_no_credentials"})
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(pool, "_write_api_task_worker_heartbeat", record)
    monkeypatch.setattr(pool, "run_research_step", comparison)
    monkeypatch.setattr(scheduler, "_record_scheduler_tick_success", successful_tick)
    monkeypatch.setattr(scheduler, "get_enabled_jobs", lambda: [])
    monkeypatch.setattr(daemon, "run_in_loop", paper_daemon)
    monkeypatch.setattr(daemon, "shutdown", asyncio.Event())
    threads = stack.start_runtime_threads()
    try:
        assert len(threads) == 5 and started.wait(10)
        assert scheduled.wait(20) and brain.wait(20) and measured.wait(30)
        assert owner()
        assert scalar("SELECT state FROM research_missions") == "completed"
        assert scalar("SELECT count(*) FROM research_reservations") == 1
        assert scalar("SELECT count(*) FROM agent_model_calls") == 1
        assert not scalar("SELECT count(*) FROM tasks WHERE type='brain_invoke'")
        assert not scalar("SELECT count(*) FROM gauntlet_workflows")
    finally:
        stack.finish_runtime_shutdown(threads, pool.release_runtime_worker_lock)
    assert not owner() and not any(t.is_alive() for t in threads)
