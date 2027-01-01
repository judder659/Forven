"""The background runtime: scheduler (scanner + research jobs), agent and brain
loops, and the data/risk daemon, each on its own thread and event loop.

Started by the runtime process (forven.runtime_host) so this work never competes
with web requests for the API worker's GIL, or in the API worker itself when the
runtime process is turned off (FORVEN_RUNTIME_PROCESS=0).
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections.abc import Awaitable, Callable

log = logging.getLogger("forven.api")

# Set when the runtime is shutting down: supervised loops that exit then are
# not restarted (a restarted daemon would re-run its boot reconcile against the
# exchange while the process is stopping).
STOPPING = threading.Event()
_THREAD_TASKS: dict[threading.Thread, asyncio.Task] = {}
_THREAD_TASKS_LOCK = threading.Lock()


def env_int(name: str, default: int, *, minimum: int = 1, maximum: int | None = None) -> int:
    raw = str(os.environ.get(name, "") or "").strip()
    try:
        value = int(raw) if raw else int(default)
    except (TypeError, ValueError):
        value = int(default)
    value = max(int(minimum), value)
    if maximum is not None:
        value = min(int(maximum), value)
    return value


def env_bool(name: str, default: bool = False) -> bool:
    raw = str(os.environ.get(name, "") or "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def env_float(name: str, default: float, *, minimum: float = 0.0, maximum: float | None = None) -> float:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value < minimum:
        return minimum
    if maximum is not None and value > maximum:
        return maximum
    return value


async def supervise_background_loop(
    name: str,
    factory: Callable[[], Awaitable[object]],
    *,
    restart_seconds: float = 5.0,
) -> None:
    """Restart critical runtime loops if one exits unexpectedly.

    A factory may decline to run for a stable, expected reason (e.g. the daemon
    singleton lock is already held by another instance) by returning a value
    whose ``stop_supervision`` attribute is truthy. That is NOT a crash: the
    supervisor stops instead of hot-restarting, which previously produced an
    endless ~5s respawn + log-spam loop.
    """
    while not STOPPING.is_set():
        try:
            result = await factory()
        except asyncio.CancelledError:
            raise
        except Exception:
            if STOPPING.is_set():
                log.info("%s stopped during shutdown", name)
                return
            log.exception("%s crashed; restarting in %.1fs", name, restart_seconds)
        else:
            if getattr(result, "stop_supervision", False):
                log.info("%s declined to start (%s); not supervising", name, result)
                return
            if STOPPING.is_set():
                log.info("%s stopped for shutdown", name)
                return
            log.warning("%s exited; restarting in %.1fs", name, restart_seconds)
        delay = max(1.0, float(restart_seconds))
        while delay > 0 and not STOPPING.is_set():
            step = min(0.5, delay)
            await asyncio.sleep(step)
            delay -= step


def spawn_supervised_runtime_thread(
    name: str,
    factory: Callable[[], Awaitable[object]],
    *,
    initial_delay_seconds: float = 0.0,
    cpu_tier: str | None = None,
    start_barrier: threading.Event | None = None,
) -> threading.Thread:
    """Run a long-lived runtime coroutine on its own thread and event loop.

    The scheduler, headless workers, and market daemon perform DB, exchange, and
    model-provider work. Even when individual jobs try to offload blocking work,
    one missed synchronous path can starve an event loop. Keeping these loops
    on their own event loops preserves HTTP and websocket liveness.
    """
    from forven.control_plane.runtime_diagnostics import (
        mark_runtime_thread_declined, track_runtime_thread,
    )

    async def _run() -> None:
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("Runtime supervision requires an event loop")
        thread = threading.current_thread()
        with _THREAD_TASKS_LOCK:
            if STOPPING.is_set():
                return
            _THREAD_TASKS[thread] = task
        try:
            await supervise_background_loop(name, factory)
        except asyncio.CancelledError:
            if not STOPPING.is_set():
                raise
        finally:
            with _THREAD_TASKS_LOCK:
                _THREAD_TASKS.pop(thread, None)

    def _runner() -> None:
        try:
            if start_barrier is not None:
                start_barrier.wait()
                if STOPPING.is_set():
                    mark_runtime_thread_declined(threading.current_thread())
                    return
            if cpu_tier:
                # forven.cpu_priority: research loops yield to the live scanner.
                from forven.cpu_priority import lower_thread_priority

                lower_thread_priority(cpu_tier)
            if not STOPPING.wait(max(0.0, initial_delay_seconds)):
                asyncio.run(_run())
            mark_runtime_thread_declined(threading.current_thread())
        except BaseException:
            log.exception("%s runtime thread crashed", name)

    thread = threading.Thread(target=_runner, name=f"forven-{name}", daemon=True)
    track_runtime_thread(thread)
    thread.start()
    return thread


def configure_scheduler() -> None:
    """Register application handlers for the API worker and Discord gateway."""
    from forven import config
    from forven.live_attribution import refresh_daily_summary
    from forven.portfolio.engine_replay import run_pass
    from forven.research_missions import commission_record
    from forven.research_missions.availability import mainnet_requested
    from forven.runtime_worker import on_mainnet_brief, on_research_missions
    from forven.scheduler import on_live_attribution, on_live_engine_replay, on_scheduled_backup
    from forven.storage_archive.jobs import after_backup

    on_scheduled_backup(after_backup)
    on_live_attribution(refresh_daily_summary)
    on_live_engine_replay(run_pass)

    def verify_mainnet_commission(conn, task, record) -> None:
        from forven.research_missions.mainnet_creation import verify_active

        verify_active(conn, task, record)

    commission_record.register_mainnet_verifier(verify_mainnet_commission)

    def comparison_ready() -> bool:
        # Keep the comparison engine off the API and gateway startup paths.
        from forven.research_missions.worker import has_work

        return not STOPPING.is_set() and has_work()

    def run_comparison() -> bool:
        from forven.research_missions.worker import process_one

        return not STOPPING.is_set() and process_one()

    def read_brief() -> str:
        if STOPPING.is_set():
            return ""
        from forven.research_missions import mainnet_brief

        return mainnet_brief.current()

    on_research_missions(comparison_ready, run_comparison)
    on_mainnet_brief(read_brief if mainnet_requested(config.FORVEN_HOME) else None)


def prepare_runtime() -> None:
    """Recover interrupted work exactly once, under the runtime worker lock."""
    from forven.daemon import mark_boot_recovery_pending
    from forven.db import kv_set_many, recover_dangling_runtime_tasks
    from forven.lifecycle import resume_interrupted_tasks_on_startup
    from forven.runtime_worker import _bot_runtime_active
    from forven.scheduler import reset_scheduler_job_locks
    from forven.system_mode_policy import reconcile_manual_mode_backlog

    # A failed stamp must prevent dispatch. A clean shutdown can otherwise
    # leave an old, permissive recovery flag in place until the daemon runs.
    mark_boot_recovery_pending()
    configure_scheduler()
    STOPPING.clear()
    if _bot_runtime_active():
        log.info("The gateway owns the task queues. Preserving its active work.")
        return
    resumed = resume_interrupted_tasks_on_startup()
    recovered = recover_dangling_runtime_tasks()
    manual = reconcile_manual_mode_backlog()
    locks = reset_scheduler_job_locks()
    kv_set_many({
        "forven:simulation:active": False,
        "simulation_state": {"active": False, "phase": "idle"},
    })
    if resumed or any(recovered.values()) or manual.get("total") or locks:
        log.info(
            "Runtime startup resumed %s interrupted tasks, recovered %s, reconciled %s manual rows "
            "and cleared %s inherited job locks.", resumed, recovered, manual.get("total"), locks,
        )


def interrupt_runtime_tasks() -> None:
    """Called after workers stop and before handing the lock to a successor."""
    from forven.lifecycle import mark_in_flight_tasks_interrupted
    from forven.runtime_worker import _bot_runtime_active

    if not _bot_runtime_active():
        mark_in_flight_tasks_interrupted()


def finish_runtime_shutdown(
    threads: list[threading.Thread], release_lock: Callable[[], None], *,
    timeout_seconds: float = 15.0, interrupt_tasks: bool = True,
) -> None:
    """Drain the owning process's loops before a replacement can claim work."""
    STOPPING.set()
    deadline = time.monotonic() + timeout_seconds
    with _THREAD_TASKS_LOCK:
        tasks = [(thread, _THREAD_TASKS.get(thread)) for thread in threads]
    for thread, task in tasks:
        if task is None:
            continue
        try:
            if thread.name == "forven-daemon-loop":
                from forven.daemon import shutdown

                task.get_loop().call_soon_threadsafe(shutdown.set)
            task.get_loop().call_soon_threadsafe(task.cancel)
        except RuntimeError:
            # Event loop closed in the interval between snapshot and wake-up.
            pass
    for thread in threads:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
    pending = [thread for thread in threads if thread.is_alive()]

    def _handoff() -> None:
        for thread in pending:
            thread.join()
        try:
            if interrupt_tasks:
                interrupt_runtime_tasks()
        except Exception:
            log.exception("Could not record interrupted tasks during runtime shutdown")
        finally:
            release_lock()

    if pending:
        # A blocking call cannot be forcibly cancelled. Preserve the lock until
        # it returns or the OS closes this process, whichever happens first.
        log.warning("Waiting for runtime threads before handoff: %s", [t.name for t in pending])
        threading.Thread(target=_handoff, name="forven-runtime-drain", daemon=True).start()
    else:
        _handoff()


def start_research_coordinator(
    threads: list[threading.Thread], *, start_barrier: threading.Event | None = None, delay: float = 0,
) -> None:
    """Optional paper research loop under the existing runtime owner and shutdown drain."""
    if os.getenv("FORVEN_RESEARCH_RUNTIME") != "1":
        return
    try:
        from forven import config, daemon, db, runtime_worker
        from forven.research_missions import policy, research_policy, research_runner

        owns_lock = runtime_worker.runtime_lock_guard(config.FORVEN_HOME)
        if not owns_lock() or not policy.runtime_requested() or not research_policy.enabled():
            log.warning("Paper research coordinator disabled. Check the profile, launch flags and runtime ownership.")
            return

        def current() -> bool:
            return owns_lock() and not STOPPING.is_set()

        async def coordinate() -> None:
            while current():
                # Startup recovery owns the first turn. Never clear a hold here.
                wait = 30
                try:
                    state = db.kv_get("daemon_state")
                    if (isinstance(state, dict) and state.get("recovery_active") is False
                            and state.get("recovery_status") in ("ok", "resolved", "skipped_no_credentials")
                            and not daemon._recovery_hold(state)):
                        # Synchronous on this dedicated thread. No executor work can
                        # outlive its join and release the lock before the final write.
                        result = research_runner.runtime_tick(current)
                        wait = research_runner.INTERVAL
                        if result == "failed":
                            log.warning("Paper research check interrupted. Inspect the saved decisions.")
                except Exception:
                    # Do not log exception text from records or providers.
                    log.warning("Paper research check unavailable. Retrying after the ownership check.")
                await asyncio.sleep(wait)

        threads.append(spawn_supervised_runtime_thread(
            "research-coordinator", coordinate, initial_delay_seconds=delay, cpu_tier="agents",
            start_barrier=start_barrier,
        ))
    except Exception:
        # Optional coordination must not stop the scanner or protection loops.
        log.warning("Could not start the paper research coordinator. Check the runtime and restart.")


def start_mainnet_research(
    threads: list[threading.Thread], *, start_barrier: threading.Event | None = None, delay: float = 0,
) -> None:
    """Poll the opt-in mainnet service on a low-priority thread owned by this runtime."""
    from forven import config
    from forven.research_missions.availability import mainnet_requested

    def requested() -> bool:
        return (mainnet_requested(config.FORVEN_HOME)
                and os.getenv("FORVEN_API_CONTROL_PLANE_ONLY", "0") == "0")

    if not requested():
        return
    try:
        from forven import daemon, runtime_worker
        from forven.research_missions.mainnet_recovery import mainnet_recovery_ready

        owns_lock = runtime_worker.runtime_lock_guard(config.FORVEN_HOME)

        def owns_runtime() -> bool:
            return not STOPPING.is_set() and owns_lock() and requested()

        def current() -> bool:
            return owns_runtime() and mainnet_recovery_ready() and owns_runtime()

        if not owns_runtime():
            return

        async def coordinate() -> daemon.DaemonLoopDeclined:
            while owns_runtime():
                try:
                    if current():
                        from forven.research_missions import mainnet

                        # Keep the tick on this thread so handoff waits for its last write.
                        result = mainnet.tick(current)
                        if result == "failed":
                            log.warning("Mainnet research check failed. See Agents → Overview.")
                        elif result in ("completed", "waiting") and current():
                            from forven.research_missions import mainnet_discovery

                            await mainnet_discovery.tick(current)
                except Exception:
                    log.warning("Mainnet research check unavailable. Retrying after the ownership check.")
                await asyncio.sleep(60)
            return daemon.DaemonLoopDeclined("mainnet research ownership or launch settings changed")

        threads.append(spawn_supervised_runtime_thread(
            "mainnet-research", coordinate, initial_delay_seconds=delay, cpu_tier="agents",
            start_barrier=start_barrier,
        ))
    except Exception:
        log.warning("Could not start mainnet research. Check the runtime and restart.")


def start_runtime_threads(*, where: str = "API") -> list[threading.Thread]:
    """Start scheduler, agent loop, brain loop and data/risk daemon on threads.

    The caller must already hold the runtime worker lock
    (forven.runtime_worker.acquire_runtime_worker_lock)."""
    from forven.runtime_worker import run_headless_agent_loop, run_headless_brain_loop
    from forven.scheduler import run_scheduler_loop

    prepare_runtime()
    agent_concurrency = env_int("FORVEN_HEADLESS_AGENT_CONCURRENCY", 3, minimum=1, maximum=8)
    brain_limit = env_int("FORVEN_HEADLESS_BRAIN_LIMIT", 2, minimum=1, maximum=8)
    start_delay = env_float("FORVEN_API_RUNTIME_START_DELAY_SECONDS", 5.0, minimum=0.0, maximum=60.0)

    # Thread creation can fail under memory or resource pressure. No loop
    # may claim work until the caller can account for every started thread.
    ready = threading.Event()
    threads: list[threading.Thread] = []

    def start(name: str, factory: Callable[[], Awaitable[object]], *, cpu_tier: str | None = None) -> None:
        threads.append(spawn_supervised_runtime_thread(
            name, factory, initial_delay_seconds=start_delay, cpu_tier=cpu_tier, start_barrier=ready,
        ))

    try:
        start("scheduler-loop", lambda: run_scheduler_loop(interval_seconds=30))
        start(
            "headless-agent-loop",
            lambda: run_headless_agent_loop(poll_seconds=5.0, concurrency=agent_concurrency),
            cpu_tier="agents",
        )
        start("headless-brain-loop", lambda: run_headless_brain_loop(poll_seconds=20.0, limit=brain_limit))

        # An external daemon may own the data and risk lock. If the local
        # thread cannot start, only a simple paper checking stamp can clear.
        try:
            from forven.daemon import run_in_loop as run_daemon_in_loop

            start("daemon-loop", run_daemon_in_loop)
        except Exception:
            log.exception("Failed to start in-process daemon loop.")
            try:
                from forven.daemon import clear_boot_recovery_pending

                clear_boot_recovery_pending("daemon_unavailable")
            except Exception:
                log.warning("Could not release boot recovery gate after daemon-start failure", exc_info=True)
        start_research_coordinator(threads, start_barrier=ready, delay=start_delay)
        start_mainnet_research(threads, start_barrier=ready, delay=start_delay)
    except BaseException:
        STOPPING.set()
        ready.set()
        for thread in threads:
            thread.join()
        raise

    ready.set()
    log.info(
        "%s runtime worker started %d threads (agent concurrency=%d, brain limit=%d, start delay=%.1fs)",
        where, len(threads), agent_concurrency, brain_limit, start_delay,
    )
    return threads
