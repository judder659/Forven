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
from collections.abc import Awaitable, Callable

log = logging.getLogger("forven.api")

# Set when the runtime is shutting down: supervised loops that exit then are
# not restarted (a restarted daemon would re-run its boot reconcile against the
# exchange while the process is stopping).
STOPPING = threading.Event()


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

    def _runner() -> None:
        try:
            if cpu_tier:
                # forven.cpu_priority: research loops yield to the live scanner.
                from forven.cpu_priority import lower_thread_priority

                lower_thread_priority(cpu_tier)
            if initial_delay_seconds > 0:
                threading.Event().wait(initial_delay_seconds)
            asyncio.run(supervise_background_loop(name, factory))
            mark_runtime_thread_declined(threading.current_thread())
        except BaseException:
            log.exception("%s runtime thread crashed", name)

    thread = threading.Thread(target=_runner, name=f"forven-{name}", daemon=True)
    track_runtime_thread(thread)
    thread.start()
    return thread


def start_runtime_threads(*, where: str = "API") -> list[threading.Thread]:
    """Start scheduler, agent loop, brain loop and data/risk daemon on threads.

    The caller must already hold the runtime worker lock
    (forven.runtime_worker.acquire_runtime_worker_lock)."""
    from forven.runtime_worker import run_headless_agent_loop, run_headless_brain_loop
    from forven.scheduler import reset_scheduler_job_locks, run_scheduler_loop

    recovered_job_locks = reset_scheduler_job_locks()
    if recovered_job_locks:
        log.info("%s runtime worker cleared %d inherited scheduler job lock(s) at startup", where, recovered_job_locks)

    agent_concurrency = env_int("FORVEN_HEADLESS_AGENT_CONCURRENCY", 3, minimum=1, maximum=8)
    brain_limit = env_int("FORVEN_HEADLESS_BRAIN_LIMIT", 2, minimum=1, maximum=8)
    start_delay = env_float("FORVEN_API_RUNTIME_START_DELAY_SECONDS", 5.0, minimum=0.0, maximum=60.0)
    # BOOT-1: close the startup-recovery gate BEFORE the scheduler/scanner thread
    # can run a live execution scan, so a stale recovery_active=False persisted by
    # a cleanly-exited prior run can't let a live entry through during the boot
    # window before the daemon's boot reconcile re-verifies the exchange.
    try:
        from forven.daemon import mark_boot_recovery_pending

        mark_boot_recovery_pending()
    except Exception:
        log.warning("Could not stamp boot recovery gate", exc_info=True)

    threads = [
        spawn_supervised_runtime_thread(
            "scheduler-loop",
            lambda: run_scheduler_loop(interval_seconds=30),
            initial_delay_seconds=start_delay,
        ),
        spawn_supervised_runtime_thread(
            "headless-agent-loop",
            lambda: run_headless_agent_loop(poll_seconds=5.0, concurrency=agent_concurrency),
            initial_delay_seconds=start_delay,
            cpu_tier="agents",
        ),
        spawn_supervised_runtime_thread(
            "headless-brain-loop",
            lambda: run_headless_brain_loop(poll_seconds=20.0, limit=brain_limit),
            initial_delay_seconds=start_delay,
        ),
    ]

    # The data/risk daemon drives the market feed, price ticks and the
    # daemon_state heartbeat. It holds its own file lock so an external
    # `forven daemon start` wins if it's already running.
    try:
        from forven.daemon import run_in_loop as run_daemon_in_loop

        threads.append(
            spawn_supervised_runtime_thread(
                "daemon-loop",
                run_daemon_in_loop,
                initial_delay_seconds=start_delay,
            )
        )
        log.info(
            "%s runtime worker started: scheduler + headless agent loop (concurrency=%d) + "
            "headless brain loop (limit=%d) + data/risk daemon (thread_mode=True, start_delay=%.1fs)",
            where, agent_concurrency, brain_limit, start_delay,
        )
    except Exception:
        log.exception("Failed to start in-process daemon loop.")
        # BOOT-1: no daemon will run its boot reconcile in this process, so
        # release the startup-recovery gate we stamped above (else paper trading
        # is wedged forever). Live still fails closed on missing real equity.
        try:
            from forven.daemon import clear_boot_recovery_pending

            clear_boot_recovery_pending("daemon_unavailable")
        except Exception:
            log.warning("Could not release boot recovery gate after daemon-start failure", exc_info=True)
        log.info(
            "%s runtime worker started: scheduler + headless agent loop (concurrency=%d) + "
            "headless brain loop (limit=%d) (daemon unavailable, thread_mode=True, start_delay=%.1fs)",
            where, agent_concurrency, brain_limit, start_delay,
        )
    return threads
