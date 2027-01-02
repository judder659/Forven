"""Run Forven's background runtime in its own process.

The scheduler (live scanner, gauntlet, grid searches, robustness and other
research jobs), the agent and brain loops and the data/risk daemon used to run
on threads inside one uvicorn API worker. They are CPU-heavy Python, so they
held that worker's GIL most of the time: web pages served by it waited (the
Forge took over a minute), and scans overran their limit while research jobs
competed with them.

Now one API worker supervises a separate process, ``python -m forven.runtime_host``,
that runs the same stack (forven.runtime_stack). It works the same on Windows,
macOS and Linux and needs no change to how Forven is started:

* API workers compete for a supervisor lock; the holder starts the runtime
  process and restarts it if it exits, with a backoff. A replacement checks
  every second for the first 20 seconds, then at the normal standby interval.
* The runtime process takes the existing runtime worker lock itself, so it never
  runs twice; a new one waits for an old one to let go.
* It watches a pipe from its parent: when the API worker stops, or dies without
  cleaning up (even killed), the pipe closes and the runtime process shuts down
  (daemon first, in-flight agent tasks marked interrupted) and exits.

``FORVEN_RUNTIME_PROCESS=0`` keeps the old behaviour (runtime threads inside the
API worker). Frozen builds and test runs also keep it.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from forven.service_lock import ServiceLock

log = logging.getLogger("forven.runtime_host")

SUPERVISOR_LOCK_NAME = "api_runtime_supervisor.lock"
_LOCK_BYTE_OFFSET = 0x7FFFFFF0
LOCK_RETRY_SECONDS = 30.0
RESTART_MIN_SECONDS = 5.0
RESTART_MAX_SECONDS = 120.0
STABLE_RUN_SECONDS = 300.0
STOP_GRACE_SECONDS = 25.0
CHILD_SHUTDOWN_DAEMON_WAIT_SECONDS = 15.0
PROCESS_NAME = "forven-runtime-process"


def runtime_process_enabled() -> bool:
    """Whether the runtime runs in its own process (the default)."""
    raw = str(os.environ.get("FORVEN_RUNTIME_PROCESS", "") or "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    if getattr(sys, "frozen", False):
        return False  # a frozen build has no `python -m` to start
    if "pytest" in sys.modules:
        return False  # tests that enter the app lifespan keep the in-process stack
    return True


# --- file lock (same mechanism as forven.runtime_worker's runtime lock) ------


class _FileLock(ServiceLock):
    def __init__(self, path: Path) -> None:
        super().__init__(path, offset=_LOCK_BYTE_OFFSET)


def _forven_home() -> Path:
    from forven.config import FORVEN_HOME

    return Path(FORVEN_HOME)


# --- API side: supervise the runtime process ----------------------------------


def runtime_command() -> list[str]:
    return [sys.executable, "-m", "forven.runtime_host", "--parent-pid", str(os.getpid())]


def _popen_kwargs() -> dict[str, Any]:
    env = dict(os.environ)
    # uvicorn may import forven via --app-dir rather than an installed package:
    # make sure `python -m forven.runtime_host` finds the same checkout.
    package_root = str(Path(__file__).resolve().parent.parent)
    existing = env.get("PYTHONPATH", "")
    if package_root not in existing.split(os.pathsep):
        env["PYTHONPATH"] = package_root + (os.pathsep + existing if existing else "")
    kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE,
        # stdout/stderr are inherited: runtime logs land in the backend log.
        "cwd": os.getcwd(),
        "env": env,
        "close_fds": True,
    }
    if os.name == "nt":
        # No console window for the runtime process on Windows (CONSOLE-2).
        from forven.sandbox import NO_WINDOW_CREATION_FLAGS

        kwargs["creationflags"] = NO_WINDOW_CREATION_FLAGS
    return kwargs


class RuntimeProcessSupervisor:
    """Owns the runtime process from one API worker."""

    name = PROCESS_NAME

    def __init__(
        self,
        *,
        lock_path: Path | None = None,
        command: list[str] | None = None,
        hold_entries: Callable[[], None] | None = None,
        lock_retry_seconds: float = LOCK_RETRY_SECONDS,
        restart_min_seconds: float = RESTART_MIN_SECONDS,
        stop_grace_seconds: float = STOP_GRACE_SECONDS,
    ) -> None:
        self._lock = _FileLock(lock_path or (_forven_home() / SUPERVISOR_LOCK_NAME))
        self._command = command
        self._hold_entries = hold_entries
        self._lock_retry_seconds = float(lock_retry_seconds)
        self._restart_min_seconds = float(restart_min_seconds)
        self._stop_grace_seconds = float(stop_grace_seconds)
        self._stop = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._proc_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._tracked = False
        self.starts = 0

    # Duck-typed like a thread for forven.control_plane.runtime_diagnostics.
    def is_alive(self) -> bool:
        with self._proc_lock:
            proc = self._proc
        return proc is not None and proc.poll() is None

    @property
    def pid(self) -> int | None:
        with self._proc_lock:
            return self._proc.pid if self._proc is not None else None

    @property
    def owns_runtime(self) -> bool:
        return self._lock.held

    def start(self) -> "RuntimeProcessSupervisor":
        self._thread = threading.Thread(target=self._run, name="forven-runtime-supervisor", daemon=True)
        self._thread.start()
        return self

    def _run(self) -> None:
        announced = False
        # Bound the gap during a rolling API reload without ever taking
        # ownership away from a running supervisor or changing child backoff.
        handoff_until = time.monotonic() + 20.0
        while not self._stop.is_set():
            try:
                if self._lock.try_acquire():
                    break
            except OSError as exc:
                handoff_until = 0
                log.warning("Runtime supervisor lock unavailable: %s", exc)
            if not announced:
                log.info(
                    "Runtime supervisor lock not acquired. Waiting for handoff.",
                )
                announced = True
            delay = self._lock_retry_seconds
            if time.monotonic() < handoff_until:
                delay = min(delay, 1.0)
            self._stop.wait(delay)
        try:
            if self._stop.is_set():
                return
            self._track()
            backoff = self._restart_min_seconds
            while not self._stop.is_set():
                started = time.monotonic()
                # A standby API can take over well after its own startup.
                # Recheck before spawning and immediately on child exit,
                # including the restart backoff and a failed first launch.
                code = None
                if self._guard_entries() and not self._stop.is_set():
                    code = self._spawn_and_wait()
                    self._guard_entries()
                if self._stop.is_set():
                    break
                ran = time.monotonic() - started
                if ran >= STABLE_RUN_SECONDS:
                    backoff = self._restart_min_seconds
                log.warning(
                    "Runtime process exited (code %s) after %.0fs; restarting in %.0fs",
                    code, ran, backoff,
                )
                self._stop.wait(backoff)
                backoff = min(RESTART_MAX_SECONDS, backoff * 2)
        finally:
            self._lock.release()

    def _guard_entries(self) -> bool:
        try:
            if self._hold_entries is not None:
                self._hold_entries()
        except Exception:
            log.exception("Could not secure startup recovery. Check database access. Retrying before runtime start.")
            return False
        return True

    def _track(self) -> None:
        if self._tracked:
            return
        try:
            from forven.control_plane.runtime_diagnostics import track_runtime_thread

            track_runtime_thread(self)  # type: ignore[arg-type]
            self._tracked = True
        except Exception:  # noqa: BLE001 — diagnostics only
            log.debug("Could not register the runtime process for health checks", exc_info=True)

    def _spawn_and_wait(self) -> int | None:
        command = self._command or runtime_command()
        try:
            proc = subprocess.Popen(command, **_popen_kwargs())
        except OSError as exc:
            log.error("Could not start the runtime process (%s): %s", command[0], exc)
            return None
        with self._proc_lock:
            self._proc = proc
        self.starts += 1
        log.info("Runtime process started (pid %s): scanner, research jobs, agents and daemon run there", proc.pid)
        if self._stop.is_set():
            self._shutdown_child(proc)
        return proc.wait()

    def _shutdown_child(self, proc: subprocess.Popen) -> None:
        # Closing its stdin is the stop signal on every platform.
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=self._stop_grace_seconds)
            return
        except subprocess.TimeoutExpired:
            log.warning("Runtime process %s did not stop within %.0fs; terminating", proc.pid, self._stop_grace_seconds)
        try:
            proc.terminate()
            proc.wait(timeout=5)
            return
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            proc.kill()
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            log.error("Runtime process %s could not be stopped", proc.pid)

    def stop(self) -> None:
        """Stop supervising and stop the runtime process (blocking, bounded)."""
        self._stop.set()
        with self._proc_lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            self._shutdown_child(proc)
        if self._thread is not None:
            self._thread.join(timeout=10)


def start_runtime_process_supervisor() -> RuntimeProcessSupervisor:
    from forven.daemon import mark_boot_recovery_pending

    return RuntimeProcessSupervisor(hold_entries=mark_boot_recovery_pending).start()


# --- runtime process side -----------------------------------------------------


def _configure_logging() -> None:
    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    home_env = os.environ.get("FORVEN_HOME")
    try:
        if home_env:
            from forven.config import configured_home
            from forven.logging_config import setup_rotating_file_logger

            setup_rotating_file_logger(
                configured_home(home_env) / "logs" / "api.log", level=logging.INFO, fmt=fmt, also_stdout=True
            )
        elif not logging.getLogger().handlers:
            logging.basicConfig(level=logging.INFO, format=fmt, stream=sys.stdout)
    except Exception as exc:  # never let logging setup block the runtime
        try:
            sys.stderr.write(f"WARNING: runtime logging setup failed: {exc}\n")
        except Exception:
            pass


def _watch_parent(stop: threading.Event) -> None:
    """Stop when the parent closes our stdin or exits (EOF on the pipe)."""
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    try:
        while stream is not None and stream.read(4096):
            pass
    except Exception:  # noqa: BLE001 — a broken pipe means the parent is gone
        pass
    if not stop.is_set():
        log.info("Runtime process: API worker closed the pipe; stopping")
    stop.set()


def _shutdown(threads: list[threading.Thread], *, started: bool = True) -> None:
    from forven.runtime_stack import finish_runtime_shutdown
    from forven.runtime_worker import release_runtime_worker_lock

    finish_runtime_shutdown(
        threads, release_runtime_worker_lock, timeout_seconds=CHILD_SHUTDOWN_DAEMON_WAIT_SECONDS,
        interrupt_tasks=started,
    )


def main(argv: list[str] | None = None) -> int:
    _configure_logging()
    stop = threading.Event()

    if hasattr(signal, "SIGINT"):
        # Ctrl+C in the launcher's terminal reaches the whole process group; the
        # API worker stops us through the pipe after its own shutdown.
        try:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        except (ValueError, OSError):
            pass
    if hasattr(signal, "SIGTERM"):
        try:
            signal.signal(signal.SIGTERM, lambda *_: stop.set())
        except (ValueError, OSError):
            pass

    threading.Thread(target=_watch_parent, args=(stop,), name="forven-runtime-parent-watch", daemon=True).start()

    log.info("Runtime process %s starting", os.getpid())
    try:
        from forven.db import init_runtime_db

        init_runtime_db(worker=True)
    except Exception:  # noqa: BLE001
        log.exception("Database init failed. Check the migration log before restarting the runtime.")
        stop.set()
        return 1
    try:
        from forven.model_selection import ensure_enforcement_armed

        ensure_enforcement_armed()
    except Exception:  # noqa: BLE001
        log.exception("Cannot enforce model selection. Check local storage and restart the runtime.")
        stop.set()
        return 1

    from forven.runtime_worker import acquire_runtime_worker_lock, release_runtime_worker_lock

    waited = 0.0
    acquired = False
    while not stop.is_set():
        if acquire_runtime_worker_lock():
            acquired = True
            break
        if waited == 0.0 or int(waited) % 60 == 0:
            log.info("Runtime process waiting for the runtime lock (an earlier runtime is still stopping)")
        stop.wait(2.0)
        waited += 2.0
    if stop.is_set():
        if acquired:
            release_runtime_worker_lock()
        logging.shutdown()
        return 0

    # A dying predecessor can hold the worker lock beyond API startup.
    # Secure this ownership handoff before any slow or fallible initialization.
    try:
        from forven.daemon import mark_boot_recovery_pending

        mark_boot_recovery_pending()
    except Exception:
        log.exception("Cannot secure startup recovery. Check local storage and restart the runtime.")
        release_runtime_worker_lock()
        stop.set()
        return 1

    # Agents use MCP tools; their registry is per process.
    try:
        import asyncio

        from forven.agents.mcp_client import register_all_enabled_servers

        registered = asyncio.run(register_all_enabled_servers())
        if registered:
            log.info("Runtime process registered %d MCP tool(s)", sum(registered.values()))
    except Exception:  # noqa: BLE001
        log.exception("MCP server tool registration failed in the runtime process (continuing)")

    threads: list[threading.Thread] = []
    started = False
    try:
        from forven.runtime_stack import start_runtime_threads

        if not stop.is_set():
            threads = start_runtime_threads(where="Runtime process")
            started = True
            stop.wait()
    finally:
        log.info("Runtime process %s stopping", os.getpid())
        _shutdown(threads, started=started)
        logging.shutdown()
    return 0


if __name__ == "__main__":
    code = main(sys.argv[1:])
    # Runtime threads are daemons, but a wedged non-daemon thread must not keep
    # a stopped runtime alive (it would hold the runtime lock).
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(code)
