"""The background runtime runs in its own process, supervised by one API worker."""

from __future__ import annotations

import io
import os
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from forven import runtime_host


def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _fake_runtime(tmp_path: Path, *, exit_code: int | None = None) -> list[str]:
    """A stand-in runtime: writes 'started', waits for its stdin to close,
    writes 'stopped' (or exits at once with ``exit_code``)."""
    script = tmp_path / "fake_runtime.py"
    marker = tmp_path / "events.txt"
    body = f"""
        import sys
        with open({str(marker)!r}, "a") as fh:
            fh.write("started\\n")
        if {exit_code!r} is not None:
            sys.exit({exit_code!r})
        sys.stdin.buffer.read()
        with open({str(marker)!r}, "a") as fh:
            fh.write("stopped\\n")
    """
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    return [sys.executable, str(script)]


def _events(tmp_path: Path) -> list[str]:
    path = tmp_path / "events.txt"
    return path.read_text(encoding="utf-8").split() if path.exists() else []


def test_enabled_by_default_but_not_under_pytest(monkeypatch):
    monkeypatch.delenv("FORVEN_RUNTIME_PROCESS", raising=False)
    assert runtime_host.runtime_process_enabled() is False  # pytest is loaded
    monkeypatch.setenv("FORVEN_RUNTIME_PROCESS", "1")
    assert runtime_host.runtime_process_enabled() is True
    monkeypatch.setenv("FORVEN_RUNTIME_PROCESS", "0")
    assert runtime_host.runtime_process_enabled() is False


def test_frozen_build_keeps_the_in_process_runtime(monkeypatch):
    monkeypatch.delenv("FORVEN_RUNTIME_PROCESS", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert runtime_host.runtime_process_enabled() is False


def test_runtime_command_runs_the_module_with_this_python():
    cmd = runtime_host.runtime_command()
    assert cmd[0] == sys.executable
    assert cmd[1:3] == ["-m", "forven.runtime_host"]


def test_child_can_import_forven_from_any_working_directory(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    kwargs = runtime_host._popen_kwargs()
    package_root = str(Path(runtime_host.__file__).resolve().parent.parent)
    assert package_root in kwargs["env"]["PYTHONPATH"].split(os.pathsep)
    assert kwargs["stdin"] is not None


def test_one_supervisor_runs_the_process_and_stops_it_cleanly(tmp_path):
    lock = tmp_path / "supervisor.lock"
    cmd = _fake_runtime(tmp_path)
    first = runtime_host.RuntimeProcessSupervisor(
        lock_path=lock, command=cmd, lock_retry_seconds=0.1, restart_min_seconds=0.1, stop_grace_seconds=10,
    ).start()
    second = runtime_host.RuntimeProcessSupervisor(
        lock_path=lock, command=cmd, lock_retry_seconds=0.1, restart_min_seconds=0.1, stop_grace_seconds=10,
    )
    try:
        assert _wait_for(lambda: first.is_alive())
        assert first.owns_runtime
        second.start()
        time.sleep(0.5)
        assert second.starts == 0  # the other API worker only waits
        assert _events(tmp_path) == ["started"]

        first.stop()
        assert not first.is_alive()
        assert _events(tmp_path)[:2] == ["started", "stopped"]  # stopped through the pipe

        # The waiting worker takes over once the first one lets go.
        assert _wait_for(lambda: second.is_alive())
        assert second.starts == 1
    finally:
        first.stop()
        second.stop()


def test_a_crashed_runtime_is_restarted(tmp_path):
    sup = runtime_host.RuntimeProcessSupervisor(
        lock_path=tmp_path / "supervisor.lock",
        command=_fake_runtime(tmp_path, exit_code=3),
        lock_retry_seconds=0.1,
        restart_min_seconds=0.1,
    ).start()
    try:
        assert _wait_for(lambda: sup.starts >= 2)
    finally:
        sup.stop()


def test_a_runtime_that_ignores_the_pipe_is_terminated(tmp_path):
    script = tmp_path / "stubborn.py"
    script.write_text("import time\nwhile True:\n    time.sleep(0.1)\n", encoding="utf-8")
    sup = runtime_host.RuntimeProcessSupervisor(
        lock_path=tmp_path / "supervisor.lock",
        command=[sys.executable, str(script)],
        lock_retry_seconds=0.1,
        stop_grace_seconds=0.5,
    ).start()
    try:
        assert _wait_for(lambda: sup.is_alive())
        started = time.monotonic()
        sup.stop()
        assert not sup.is_alive()
        assert time.monotonic() - started < 15
    finally:
        sup.stop()


def test_parent_pipe_closing_stops_the_runtime(monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"")))
    stop = threading.Event()
    runtime_host._watch_parent(stop)
    assert stop.is_set()


def test_runtime_process_main_starts_the_stack_and_shuts_down(monkeypatch):
    import forven.runtime_stack as stack
    import forven.runtime_worker as rw
    import forven.lifecycle as lifecycle

    calls: list[str] = []
    monkeypatch.setattr(stack, "STOPPING", threading.Event())
    read_end, write_end = os.pipe()
    monkeypatch.setattr(sys, "stdin", open(read_end, "rb", closefd=True))

    def _start(**_k):
        calls.append("start")
        os.close(write_end)  # the API worker stops: the pipe closes
        return []

    monkeypatch.setattr(runtime_host, "_configure_logging", lambda: None)
    monkeypatch.setattr(rw, "acquire_runtime_worker_lock", lambda *a, **k: calls.append("lock") or True)
    monkeypatch.setattr(rw, "release_runtime_worker_lock", lambda *a, **k: calls.append("release"))
    monkeypatch.setattr(stack, "start_runtime_threads", _start)
    monkeypatch.setattr(lifecycle, "mark_in_flight_tasks_interrupted", lambda: calls.append("interrupted"))

    import forven.agents.mcp_client as mcp

    async def _no_servers():
        return {}

    monkeypatch.setattr(mcp, "register_all_enabled_servers", _no_servers)
    monkeypatch.setattr(runtime_host.logging, "shutdown", lambda: None)

    assert runtime_host.main([]) == 0
    assert calls[:2] == ["lock", "start"]
    assert "interrupted" in calls and calls[-1] == "release"


@pytest.mark.usefixtures("forven_db")
def test_health_counts_the_runtime_process(monkeypatch):
    from forven.control_plane import runtime_diagnostics as diagnostics

    monkeypatch.setattr(diagnostics, "_runtime_threads", {})

    class _Down:
        name = runtime_host.PROCESS_NAME

        def is_alive(self) -> bool:
            return False

    diagnostics.track_runtime_thread(_Down())  # type: ignore[arg-type]
    rows = diagnostics.runtime_thread_health()
    assert rows == [{"name": runtime_host.PROCESS_NAME, "alive": False, "expected_stop": False}]


def test_loops_are_not_restarted_once_the_runtime_is_stopping(monkeypatch):
    import asyncio

    import forven.runtime_stack as stack

    stopping = threading.Event()
    monkeypatch.setattr(stack, "STOPPING", stopping)
    calls = {"n": 0}

    async def daemon_like():
        calls["n"] += 1
        stopping.set()  # shutdown begins while the loop runs; it then exits
        return None

    asyncio.run(asyncio.wait_for(stack.supervise_background_loop("daemon-loop", daemon_like, restart_seconds=0.01), 5))
    assert calls["n"] == 1


def test_default_standby_uses_fast_handoff_then_normal_interval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    supervisor = runtime_host.RuntimeProcessSupervisor(lock_path=tmp_path / "lock")
    now = [500.0]
    waits = []

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        now[0] += seconds
        if len(waits) >= 21:
            supervisor._stop.set()
        return supervisor._stop.is_set()

    monkeypatch.setattr(runtime_host.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(supervisor._lock, "try_acquire", lambda: False)
    monkeypatch.setattr(supervisor._stop, "wait", wait)
    supervisor._run()
    assert waits == [1.0] * 20 + [runtime_host.LOCK_RETRY_SECONDS]
    assert supervisor.starts == 0
