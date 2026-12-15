"""API workers must never reclaim or interrupt a sibling runtime's work."""

import asyncio
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from forven import api, api_core, daemon, db, model_selection, runtime_host, runtime_stack, runtime_worker


@pytest.fixture
def sterile_boot(forven_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    from forven import bot, config, health_monitor, preflight, warning_throttle, workspace
    from forven.agents import mcp_client
    from forven.api_domains import data_ops
    from forven.bot_factory import manager, templates

    monkeypatch.setenv("FORVEN_RUNTIME_PROCESS", "0")
    monkeypatch.setenv("FORVEN_API_RUNTIME_THREAD_MODE", "0")
    monkeypatch.setenv("FORVEN_API_CONTROL_PLANE_ONLY", "0")
    monkeypatch.setattr(api, "_configure_runtime_logging", lambda: None)
    monkeypatch.setattr(api, "_spawn_zombie_reaper", lambda: None)
    monkeypatch.setattr(warning_throttle, "install", lambda: None)
    monkeypatch.setattr(preflight, "check_dependencies", lambda: [])
    monkeypatch.setattr(config, "ensure_seed_data_bootstrapped", lambda: 0)
    monkeypatch.setattr(workspace, "init_workspace", lambda: None)
    monkeypatch.setattr(bot, "seed_default_agents", lambda: {})
    monkeypatch.setattr(api_core, "_API_EVENT_LOOP", api_core._API_EVENT_LOOP)
    monkeypatch.setattr(api_core, "_bootstrap_scheduler_jobs", lambda: None)
    monkeypatch.setattr(api_core, "seed_default_research_settings", lambda: None)
    monkeypatch.setattr(data_ops, "run_startup_maintenance", lambda: {})
    monkeypatch.setattr(api, "quiesce_regime_lab", lambda: {})
    monkeypatch.setattr(mcp_client, "register_all_enabled_servers", AsyncMock(return_value={}))
    monkeypatch.setattr(model_selection, "migrate_connected_from_profiles", lambda: None)
    monkeypatch.setattr(templates, "seed_builtin_templates", lambda: 0)
    monkeypatch.setattr(health_monitor.HealthMonitor, "start", AsyncMock())
    monkeypatch.setattr(health_monitor.HealthMonitor, "stop", AsyncMock())
    monkeypatch.setattr(health_monitor, "set_health_monitor", lambda monitor: None)
    monkeypatch.setattr(runtime_worker, "FORVEN_HOME", tmp_path)
    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_stack, "STOPPING", threading.Event())
    monkeypatch.setattr(daemon, "shutdown", asyncio.Event())
    monkeypatch.setattr(api, "_spawn_supervised_loop", lambda *args, **kwargs: None)
    monkeypatch.setattr(daemon, "run_in_loop", AsyncMock())
    bots = Mock()
    bots.monitor_bots = AsyncMock()
    bots.recover_bots.return_value = {}
    monkeypatch.setattr(manager.BotManager, "get_instance", lambda: bots)
    monkeypatch.setattr(manager, "warm_bot_sandbox", lambda: None)
    with db.get_db() as conn:
        for state in ("running", "interrupted"):
            conn.execute(
                "INSERT INTO agent_tasks (agent_id, display_id, title, type, status, source) VALUES (?,?,?,?,?,?)",
                ("test", "T-"+state, "in flight", "research", state, "user"),
            )
    db.kv_set("forven:simulation:active", True)
    db.kv_set("simulation_state", {"active": True, "phase": "running"})
    return bots


def _statuses() -> list[str]:
    with db.get_db() as conn:
        return [row[0] for row in conn.execute("SELECT status FROM agent_tasks ORDER BY id")]


@pytest.mark.parametrize("mode", ["control", "standby", "process"])
def test_non_owner_cannot_reset_or_interrupt_another_worker(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    supervisor = Mock()
    if mode == "control":
        monkeypatch.setenv("FORVEN_API_CONTROL_PLANE_ONLY", "1")
    elif mode == "process":
        monkeypatch.setattr(api, "runtime_process_enabled", lambda: True)
        monkeypatch.setattr(api, "start_runtime_process_supervisor", lambda: supervisor)
    monkeypatch.setattr(api, "acquire_runtime_worker_lock", lambda: False)

    async def run() -> None:
        async with api.lifespan(api.app):
            assert _statuses() == ["running", "interrupted"]
            assert db.kv_get("forven:simulation:active") is True
            if mode == "control":
                sterile_boot.recover_bots.assert_not_called()
                sterile_boot.monitor_bots.assert_not_called()
        assert not runtime_stack.STOPPING.is_set()
        assert not daemon.shutdown.is_set()
        assert _statuses() == ["running", "interrupted"]
        assert not [task for task in asyncio.all_tasks() if task.get_name() == "loop-lag-watchdog"]

    asyncio.run(run())
    if mode == "process":
        supervisor.stop.assert_called_once_with()


def test_in_process_owner_recovers_once_then_interrupts_before_unlock(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    released = []

    def release() -> None:
        released.append(_statuses())
        runtime_worker.release_runtime_worker_lock()

    monkeypatch.setattr(api, "release_runtime_worker_lock", release)

    async def run() -> None:
        try:
            async with api.lifespan(api.app):
                assert _statuses() == ["pending", "pending"]
                assert db.kv_get("forven:simulation:active") is False
                assert db.kv_get("daemon_state")["recovery_active"] is True
                with db.get_db() as conn:
                    assert conn.execute(
                        "UPDATE agent_tasks SET status = 'running' WHERE id = (SELECT MIN(id) FROM agent_tasks)"
                    ).rowcount == 1
            assert released == [["interrupted", "pending"]]
            async with api.lifespan(api.app):
                assert not runtime_stack.STOPPING.is_set()
                assert _statuses() == ["pending", "pending"]
        finally:
            runtime_worker.release_runtime_worker_lock()

    asyncio.run(run())


def test_runtime_boot_must_persist_the_gate_before_dispatch(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import scheduler

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(daemon, "kv_set_best_effort", lambda *args: False)
    monkeypatch.setattr(db, "kv_set", fail)
    monkeypatch.setattr(scheduler, "reset_scheduler_job_locks", lambda: 0)
    attempted = Mock()
    monkeypatch.setattr(runtime_stack, "spawn_supervised_runtime_thread", attempted)
    with pytest.raises((RuntimeError, OSError), match="recovery|disk full"):
        runtime_stack.start_runtime_threads()
    attempted.assert_not_called()


def test_no_daemon_fallback_may_clear_live_recovery(sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(daemon, "get_execution_mode", lambda: "live")
    daemon.mark_boot_recovery_pending()
    daemon.clear_boot_recovery_pending()
    assert db.kv_get("daemon_state")["recovery_active"] is True


def test_api_stops_before_workers_if_model_enforcement_cannot_arm(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(model_selection, "enable_enforcement", Mock(side_effect=OSError("disk full")))

    async def run() -> None:
        with pytest.raises(RuntimeError, match="model selection"):
            async with api.lifespan(api.app):
                pytest.fail("API accepted requests without model enforcement")

    try:
        asyncio.run(run())
        sterile_boot.recover_bots.assert_not_called()
    finally:
        runtime_worker.release_runtime_worker_lock()


def test_runtime_host_stops_before_lock_if_enforcement_cannot_arm(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime_host, "_configure_logging", lambda: None)
    monkeypatch.setattr(runtime_host, "_watch_parent", lambda stop: None)
    monkeypatch.setattr(runtime_host.signal, "signal", lambda *args: None)
    monkeypatch.setattr(runtime_host.logging, "shutdown", lambda: None)
    monkeypatch.setattr(runtime_worker, "acquire_runtime_worker_lock", lambda: pytest.fail("Runtime continued"))
    monkeypatch.setattr(model_selection, "ensure_enforcement_armed", Mock(side_effect=OSError("disk full")))
    assert runtime_host.main([]) != 0


@pytest.mark.parametrize("start_delay", [0, 30])
def test_runtime_threads_stop_before_unlock_even_during_warmup(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch, start_delay: int,
) -> None:
    from forven import scheduler
    from forven.control_plane import runtime_diagnostics

    monkeypatch.setenv("FORVEN_API_RUNTIME_THREAD_MODE", "1")
    monkeypatch.setenv("FORVEN_API_RUNTIME_START_DELAY_SECONDS", str(start_delay))
    monkeypatch.setattr(runtime_diagnostics, "_runtime_threads", {})
    started: set[str] = set()
    stopped: set[str] = set()
    ready = threading.Event()
    seen = []

    async def inert(**kwargs: object) -> None:
        name = threading.current_thread().name
        started.add(name)
        if len(started) == 4:
            ready.set()
        try:
            await asyncio.wait_for(asyncio.Event().wait(), timeout=20)
        finally:
            stopped.add(name)

    def release() -> None:
        seen.append((set(stopped), [t.name for t, _ in runtime_diagnostics._runtime_threads.values() if t.is_alive()]))
        runtime_worker.release_runtime_worker_lock()

    monkeypatch.setattr(scheduler, "run_scheduler_loop", inert)
    monkeypatch.setattr(runtime_worker, "run_headless_agent_loop", inert)
    monkeypatch.setattr(runtime_worker, "run_headless_brain_loop", inert)
    monkeypatch.setattr(daemon, "run_in_loop", inert)
    monkeypatch.setattr(api, "release_runtime_worker_lock", release)

    async def run() -> None:
        try:
            async with api.lifespan(api.app):
                if not start_delay:
                    assert await asyncio.to_thread(ready.wait, 5)
            assert seen == [(started, [])]
            assert len(started) == (0 if start_delay else 4)
        finally:
            runtime_worker.release_runtime_worker_lock()

    asyncio.run(run())


def test_fresh_gateway_owns_its_own_tasks(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: True)
    runtime_stack.prepare_runtime()
    assert _statuses() == ["running", "interrupted"]
    runtime_stack.interrupt_runtime_tasks()
    assert _statuses() == ["running", "interrupted"]


def test_blocked_thread_retains_ownership_until_its_final_write(monkeypatch: pytest.MonkeyPatch) -> None:
    stopping = threading.Event()
    finishing = threading.Event()
    released = threading.Event()
    order = []
    monkeypatch.setattr(runtime_stack, "STOPPING", stopping)
    monkeypatch.setattr(runtime_stack, "interrupt_runtime_tasks", lambda: order.append("interrupt"))

    def wedged() -> None:
        assert finishing.wait(5)
        order.append("write")

    def release() -> None:
        order.append("release")
        released.set()

    thread = threading.Thread(target=wedged)
    thread.start()
    try:
        runtime_stack.finish_runtime_shutdown([thread], release, timeout_seconds=0.01)
        assert stopping.is_set()
        assert not released.is_set()
        assert order == []
    finally:
        finishing.set()
        thread.join(5)
    assert released.wait(5)
    assert order == ["write", "interrupt", "release"]


def test_partial_thread_start_cannot_dispatch_before_aborting(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import scheduler
    from forven.control_plane import runtime_diagnostics

    monkeypatch.setenv("FORVEN_API_RUNTIME_START_DELAY_SECONDS", "0")
    monkeypatch.setattr(runtime_diagnostics, "_runtime_threads", {})
    called = threading.Event()
    threads: list[threading.Thread] = []
    original = runtime_stack.spawn_supervised_runtime_thread

    async def scheduler_loop(*, interval_seconds: float) -> object:
        called.set()
        return Mock(stop_supervision=True)

    def start(name: str, *args: object, **kwargs: object) -> threading.Thread:
        if name == "headless-agent-loop":
            # Allow an unguarded zero-delay scheduler to run before failing.
            called.wait(timeout=0.1)
            raise RuntimeError("Thread quota reached")
        thread = original(name, *args, **kwargs)
        threads.append(thread)
        return thread

    monkeypatch.setattr(scheduler, "run_scheduler_loop", scheduler_loop)
    monkeypatch.setattr(runtime_stack, "spawn_supervised_runtime_thread", start)
    try:
        with pytest.raises(RuntimeError, match="Thread quota"):
            runtime_stack.start_runtime_threads()
        assert len(threads) == 1 and not threads[0].is_alive()
        assert not called.is_set()
        assert db.kv_get("daemon_state")["recovery_active"] is True
    finally:
        runtime_stack.finish_runtime_shutdown(threads, lambda: None, interrupt_tasks=False)


def test_async_standby_acquires_after_prior_owner_stops(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api, "_RUNTIME_LOCK_RETRY_SECONDS", 0.01)
    started = asyncio.Event()
    acquisitions = 0

    def acquire() -> bool:
        nonlocal acquisitions
        acquisitions += 1
        if acquisitions == 1:
            return False
        return runtime_worker.acquire_runtime_worker_lock()

    def record_start(name: str, factory: object) -> None:
        if name == "scheduler-loop":
            started.set()

    monkeypatch.setattr(api, "acquire_runtime_worker_lock", acquire)
    monkeypatch.setattr(api, "_spawn_supervised_loop", record_start)

    async def run() -> None:
        async with api.lifespan(api.app):
            await asyncio.wait_for(started.wait(), timeout=2)
            assert acquisitions == 2
            assert _statuses() == ["pending", "pending"]
            assert not runtime_worker.acquire_runtime_worker_lock()
        assert runtime_worker.acquire_runtime_worker_lock()
        assert not [task for task in asyncio.all_tasks() if task.get_name() == "runtime-lock-retry"]

    try:
        asyncio.run(run())
    finally:
        runtime_worker.release_runtime_worker_lock()


def test_async_failed_start_cancels_partial_tasks_before_releasing_owner(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[str] = []
    tasks: list[asyncio.Task] = []
    released: list[bool] = []

    async def early_scheduler() -> None:
        started.append("scheduler")

    def partial(name: str, factory: object) -> asyncio.Task:
        if name == "headless-agent-loop":
            raise RuntimeError("Task quota")
        task = asyncio.create_task(early_scheduler(), name=name)
        tasks.append(task)
        return task

    def release() -> None:
        released.append(all(task.cancelled() or task.cancelling() for task in tasks))
        runtime_worker.release_runtime_worker_lock()

    monkeypatch.setattr(api, "_spawn_supervised_loop", partial)
    monkeypatch.setattr(api, "release_runtime_worker_lock", release)

    async def run() -> None:
        try:
            with pytest.raises(RuntimeError, match="Task quota"):
                async with api.lifespan(api.app):
                    pytest.fail("Boot was reported as successful despite task creation failure")
            await asyncio.sleep(0)
            assert released == [True]
            assert started == []
            assert len(tasks) == 1 and tasks[0].cancelled()
        finally:
            runtime_worker.release_runtime_worker_lock()

    asyncio.run(run())


def _prior_exchange_state() -> dict[str, object]:
    import os
    import time

    return {
        "pid": os.getpid(),
        "start_ts": time.time(),
        "running": False,
        "recovery_active": False,
        "recovery_status": "ok",
        "recovery_network": "mainnet",
        "recovery_batch_id": "startup-prior",
        "recovery_position_count": 3,
        "recovery_open_order_count": 6,
    }


@pytest.mark.parametrize("mode", ["process", "in_process", "standby"])
def test_api_closes_entry_gate_before_recovering_bots_and_accepting_requests(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    from forven.exchange.risk import is_trading_allowed

    state = _prior_exchange_state()
    db.kv_set("daemon_state", state)
    monkeypatch.setattr(daemon, "get_execution_mode", lambda: "live")
    observed = []

    def recovered() -> dict:
        observed.append(is_trading_allowed())
        return {}

    sterile_boot.recover_bots.side_effect = recovered
    if mode == "process":
        monkeypatch.setattr(api, "runtime_process_enabled", lambda: True)
        monkeypatch.setattr(api, "start_runtime_process_supervisor", Mock(return_value=Mock()))
    elif mode == "standby":
        monkeypatch.setattr(api, "acquire_runtime_worker_lock", lambda: False)

    async def run() -> None:
        async with api.lifespan(api.app):
            observed.append(is_trading_allowed())

    asyncio.run(run())
    assert len(observed) == 2
    assert all(not allowed and "recovery" in reason.lower() for allowed, reason in observed), observed
    current = db.kv_get("daemon_state")
    assert current["recovery_status"] == "checking"
    assert current["recovery_position_count"] == 3
    assert current["recovery_open_order_count"] == 6


def test_api_refuses_to_dispatch_or_serve_if_initial_hold_cannot_be_persisted(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db.kv_set("daemon_state", _prior_exchange_state())
    write = db.kv_set

    def fail_recovery_write(key: str, value: object) -> None:
        if key == "daemon_state":
            raise OSError("disk full")
        write(key, value)

    monkeypatch.setattr(db, "kv_set", fail_recovery_write)
    monkeypatch.setattr(api, "runtime_process_enabled", lambda: True)
    supervisor = Mock()
    monkeypatch.setattr(api, "start_runtime_process_supervisor", supervisor)

    async def run() -> None:
        with pytest.raises(RuntimeError, match="recovery"):
            async with api.lifespan(api.app):
                pytest.fail("Worker accepted requests without installing its startup hold")

    asyncio.run(run())
    supervisor.assert_not_called()
    sterile_boot.recover_bots.assert_not_called()
    sterile_boot.monitor_bots.assert_not_called()


def test_control_only_api_does_not_own_the_daemon_gate_or_stop_another_workers_bots(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _prior_exchange_state()
    db.kv_set("daemon_state", state)
    monkeypatch.setenv("FORVEN_API_CONTROL_PLANE_ONLY", "1")
    from forven.bot_factory import manager

    other = Mock()
    other.cmdline.return_value = ["python", "-m", "forven.bot_factory.runner", "--bot-id", "other", "--parent-pid", "1"]
    monkeypatch.setattr(manager, "get_running_bots", lambda **opts: [{"bot_id": "other", "pid": 2147483647}])
    monkeypatch.setattr(manager, "_is_pid_alive", lambda pid: True)
    monkeypatch.setattr(manager.psutil, "Process", lambda pid: other)
    sterile_boot.shutdown_all.side_effect = manager.BotManager().shutdown_all

    async def run() -> None:
        async with api.lifespan(api.app):
            assert db.kv_get("daemon_state") == state

    asyncio.run(run())
    assert db.kv_get("daemon_state") == state
    sterile_boot.recover_bots.assert_not_called()
    other.cmdline.assert_called_once()
    other.terminate.assert_not_called()
    other.send_signal.assert_not_called()
    other.kill.assert_not_called()


@pytest.mark.parametrize("mode", ["in_process", "standby", "process"])
def test_duplicate_api_does_not_cut_off_a_verified_running_daemon(
    sterile_boot: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    from forven.service_lock import ServiceLock

    monkeypatch.setattr(daemon, "FORVEN_HOME", tmp_path)
    state = {**_prior_exchange_state(), "running": True}
    db.kv_set("daemon_state", state)
    owner = ServiceLock(tmp_path / "daemon.lock", offset=daemon._DAEMON_LOCK_BYTE_OFFSET)
    assert owner.try_acquire()
    if mode == "process":
        monkeypatch.setattr(api, "runtime_process_enabled", lambda: True)
        monkeypatch.setattr(api, "start_runtime_process_supervisor", Mock(return_value=Mock()))
    elif mode == "standby":
        monkeypatch.setattr(api, "acquire_runtime_worker_lock", lambda: False)

    async def run() -> None:
        async with api.lifespan(api.app):
            assert db.kv_get("daemon_state") == state

    try:
        asyncio.run(run())
        assert owner.held
        assert db.kv_get("daemon_state") == state
    finally:
        owner.release()


def test_stale_pid_file_and_matching_live_pid_without_the_daemon_lock_are_not_an_owner(
    sterile_boot: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon, "FORVEN_HOME", tmp_path)
    state = {**_prior_exchange_state(), "running": True}
    (tmp_path / "daemon.lock").write_text(str(state["pid"]), encoding="ascii")
    db.kv_set("daemon_state", state)
    monkeypatch.setattr(api, "runtime_process_enabled", lambda: True)
    monkeypatch.setattr(api, "start_runtime_process_supervisor", Mock(return_value=Mock()))

    async def run() -> None:
        async with api.lifespan(api.app):
            assert db.kv_get("daemon_state")["recovery_active"] is True

    asyncio.run(run())


def test_real_supervisor_reinstalls_hold_on_late_takeover_and_before_crash_backoff(
    sterile_boot: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime_host, "_forven_home", lambda: tmp_path)
    monkeypatch.setattr(runtime_host.RuntimeProcessSupervisor, "_track", lambda self: None)
    monkeypatch.setattr(daemon, "FORVEN_HOME", tmp_path)
    db.kv_set("daemon_state", _prior_exchange_state())
    seen: list[bool] = []
    crashed = threading.Event()

    def run_and_crash(self: runtime_host.RuntimeProcessSupervisor) -> int:
        seen.append(db.kv_get("daemon_state")["recovery_active"])
        # The child verified the exchange, then exited without any cleanup.
        db.kv_set("daemon_state", {**_prior_exchange_state(), "running": True})
        crashed.set()
        return 1

    monkeypatch.setattr(runtime_host.RuntimeProcessSupervisor, "_spawn_and_wait", run_and_crash)
    supervisor = runtime_host.start_runtime_process_supervisor()
    try:
        assert crashed.wait(2)
        assert seen == [True]
        for _ in range(100):
            if db.kv_get("daemon_state")["recovery_active"]:
                break
            threading.Event().wait(0.01)
        assert db.kv_get("daemon_state")["recovery_active"] is True
    finally:
        supervisor.stop()


def test_duplicate_api_workers_do_not_keep_resetting_the_wait_for_reconciliation(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    times = iter(["2026-11-02T10:00:00+00:00", "2026-11-02T11:00:00+00:00"])
    monkeypatch.setattr(daemon, "_iso_now", lambda: next(times))
    db.kv_set("daemon_state", _prior_exchange_state())
    daemon.mark_boot_recovery_pending()
    first = db.kv_get("daemon_state")
    daemon.mark_boot_recovery_pending()
    assert first["recovery_active"] is True
    assert db.kv_get("daemon_state") == first


def test_running_but_reused_daemon_pid_must_not_reopen_old_recovery(
    sterile_boot: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.service_lock import ServiceLock

    monkeypatch.setattr(daemon, "FORVEN_HOME", tmp_path)
    owner = ServiceLock(tmp_path / "daemon.lock", offset=daemon._DAEMON_LOCK_BYTE_OFFSET)
    assert owner.try_acquire()
    try:
        db.kv_set("daemon_state", {**_prior_exchange_state(), "running": True, "start_ts": 1.0})
        daemon.mark_boot_recovery_pending()
        assert db.kv_get("daemon_state")["recovery_active"] is True
    finally:
        owner.release()


def test_shutdown_preserves_operator_hold_or_blocks_the_gap_until_recovery(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon, "_release_daemon_lock", lambda: None)
    for hold in (True, False):
        state = {**_prior_exchange_state(), "running": True}
        if hold:
            state.update(recovery_active=True, recovery_status="blocked", recovery_requires_operator=True)
        db.kv_set("daemon_state", state)
        daemon._daemon_shutdown_bookkeeping(state)
        stored = db.kv_get("daemon_state")
        assert stored["running"] is False
        assert stored["recovery_active"] is True
        assert stored["recovery_status"] == ("blocked" if hold else "checking")
        assert stored["recovery_open_order_count"] == 6


@pytest.mark.parametrize("use_testnet", [True, False])
def test_global_paper_label_cannot_release_the_gate_for_an_exchange_account(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch, use_testnet: bool,
) -> None:
    monkeypatch.setattr(daemon, "get_execution_mode", lambda: "paper")
    monkeypatch.setattr(daemon, "_get_creds", lambda: {"USE_TESTNET": use_testnet})
    daemon.mark_boot_recovery_pending()
    daemon.clear_boot_recovery_pending()
    assert db.kv_get("daemon_state")["recovery_active"] is True


def test_paper_fallback_cannot_release_an_external_daemons_running_preflight(
    sterile_boot: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.service_lock import ServiceLock

    monkeypatch.setattr(daemon, "FORVEN_HOME", tmp_path)
    monkeypatch.setattr(daemon, "get_execution_mode", lambda: "paper")
    monkeypatch.setattr(daemon, "_get_creds", Mock(side_effect=FileNotFoundError()))
    owner = ServiceLock(tmp_path / "daemon.lock", offset=daemon._DAEMON_LOCK_BYTE_OFFSET)
    assert owner.try_acquire()
    try:
        state = {
            **_prior_exchange_state(), "running": True, "recovery_status": "checking", "recovery_active": True,
            "recovery_position_count": 0, "recovery_open_order_count": 0,
        }
        db.kv_set("daemon_state", state)
        daemon.clear_boot_recovery_pending()
        assert db.kv_get("daemon_state") == state
    finally:
        owner.release()


def test_runtime_host_guards_new_owner_before_mcp_and_keeps_hold_on_early_crash(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.agents import mcp_client

    db.kv_set("daemon_state", _prior_exchange_state())
    observed = []

    async def register() -> dict:
        observed.append(db.kv_get("daemon_state")["recovery_active"])
        return {}

    monkeypatch.setattr(mcp_client, "register_all_enabled_servers", register)
    monkeypatch.setattr(runtime_host, "_configure_logging", lambda: None)
    monkeypatch.setattr(runtime_host, "_watch_parent", lambda stop: None)
    monkeypatch.setattr(runtime_host.signal, "signal", lambda *args: None)
    monkeypatch.setattr(runtime_host.logging, "shutdown", lambda: None)
    monkeypatch.setattr(runtime_stack, "start_runtime_threads", Mock(side_effect=RuntimeError("Thread quota")))
    with pytest.raises(RuntimeError, match="Thread quota"):
        runtime_host.main([])
    assert observed == [True]
    assert db.kv_get("daemon_state")["recovery_active"] is True
    assert runtime_worker.acquire_runtime_worker_lock()
    runtime_worker.release_runtime_worker_lock()


def test_unreadable_credentials_do_not_prove_the_daemon_can_fall_back_to_paper(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon, "get_execution_mode", lambda: "paper")
    monkeypatch.setattr(daemon, "_get_creds", Mock(side_effect=PermissionError("Access denied")))
    daemon.mark_boot_recovery_pending()
    daemon.clear_boot_recovery_pending()
    assert db.kv_get("daemon_state")["recovery_active"] is True


def test_shutdown_does_not_replace_newer_stored_discrepancies_with_a_local_snapshot(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon, "_release_daemon_lock", lambda: None)
    local = {**_prior_exchange_state(), "running": True}
    held = {
        **local, "recovery_requires_operator": True, "recovery_status": "blocked",
        "recovery_active": True, "recovery_discrepancy_count": 1, "recovery_summary": "Missing position",
    }
    db.kv_set("daemon_state", held)
    daemon._daemon_shutdown_bookkeeping(local)
    stored = db.kv_get("daemon_state")
    assert stored.pop("running") is False
    assert stored.pop("stopped_at")
    assert stored == {key: value for key, value in held.items() if key != "running"}


def test_locked_shutdown_warns_and_preserves_a_hold_before_the_worker_drain_deadline(
    sterile_boot: Mock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    released = threading.Event()
    monkeypatch.setattr(daemon, "_release_daemon_lock", released.set)
    stored = {**_prior_exchange_state(), "recovery_status": "blocked", "recovery_active": True}
    db.kv_set("daemon_state", stored)
    local = {**_prior_exchange_state(), "running": True}
    worker = threading.Thread(target=daemon._daemon_shutdown_bookkeeping, args=(local,))
    try:
        with db.get_db_immediate():
            worker.start()
            assert released.wait(4), "Shutdown exceeded the allowance for a busy SQLite writer"
    finally:
        worker.join(5)
    assert not worker.is_alive()
    assert "Could not persist daemon shutdown" in caplog.text
    assert db.kv_get("daemon_state") == stored
