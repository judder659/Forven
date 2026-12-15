"""Singleton service ownership across startup errors, restarts and forks."""

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest

from forven import runtime_host

Lock = tuple[Callable[[], bool], Callable[[], None], Path]


@pytest.fixture(params=["daemon", "bot", "runtime", "supervisor"])
def service_lock(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Lock:
    if request.param == "supervisor":
        lock = runtime_host._FileLock(tmp_path / "supervisor.lock")
        return (lock.try_acquire, lock.release, lock.path)
    if request.param == "runtime":
        from forven import runtime_worker

        monkeypatch.setattr(runtime_worker, "FORVEN_HOME", tmp_path)
        return (
            runtime_worker.acquire_runtime_worker_lock, runtime_worker.release_runtime_worker_lock,
            tmp_path / "api_runtime_worker.lock",
        )
    if request.param == "bot":
        from forven import bot as service
    else:
        from forven import daemon as service

    monkeypatch.setattr(service, "FORVEN_HOME", tmp_path)
    monkeypatch.setattr(service, "ensure_dirs", lambda: None)
    return (
        getattr(service, f"_acquire_{request.param}_lock"), getattr(service, f"_release_{request.param}_lock"),
        tmp_path / f"{request.param}.lock",
    )


def test_existing_service_declines_duplicate_start(service_lock: Lock) -> None:
    acquire, release, path = service_lock
    try:
        assert acquire()
        assert not acquire(), "A second loop could start in the same process"
        assert path.read_text() == str(os.getpid())
    finally:
        release()


def test_release_preserves_inode_and_clears_pid_before_handoff(service_lock: Lock) -> None:
    acquire, release, path = service_lock
    try:
        assert acquire()
        original = path.stat()
    finally:
        release()
    assert path.exists(), "Unlink can separate a new owner from its locked inode"
    assert os.path.samestat(original, path.stat())
    assert path.read_bytes() == b""
    try:
        assert acquire()
    finally:
        release()


def test_pid_write_failure_does_not_leave_a_lock(service_lock: Lock, monkeypatch: pytest.MonkeyPatch) -> None:
    acquire, release, path = service_lock
    with monkeypatch.context() as broken:
        broken.setattr(os, "write", Mock(side_effect=OSError("simulated PID failure")))
        try:
            with pytest.raises(OSError, match="PID failure"):
                acquire()
        finally:
            # The acquisition itself must have released the descriptor.
            assert path.exists()
    try:
        assert acquire()
        assert path.read_text() == str(os.getpid())
    finally:
        release()


def test_service_lock_cannot_overwrite_a_linked_file(service_lock: Lock) -> None:
    acquire, release, path = service_lock
    data = path.with_suffix(".data")
    data.write_bytes(b"preserve")
    os.link(data, path)
    try:
        with pytest.raises(OSError):
            acquire()
    finally:
        release()
    assert data.read_bytes() == b"preserve"


def test_shutdown_during_supervisor_acquisition_returns_ownership(tmp_path: Path) -> None:
    supervisor = runtime_host.RuntimeProcessSupervisor(lock_path=tmp_path / "test.lock")
    acquire = supervisor._lock.try_acquire

    def acquired_while_stopping() -> bool:
        assert acquire()
        supervisor._stop.set()
        return True

    supervisor._lock.try_acquire = acquired_while_stopping
    try:
        supervisor._run()
        assert not supervisor.owns_runtime
    finally:
        supervisor._lock.release()


def test_parent_pipe_closing_as_runtime_lock_is_acquired_releases_the_lock(
    monkeypatch: pytest.MonkeyPatch, forven_db: Path,
) -> None:
    from forven import runtime_worker

    import threading

    watching = threading.Event()
    request_stop = []

    def watch(stop: threading.Event) -> None:
        request_stop.append(stop)
        watching.set()

    def acquire() -> bool:
        assert watching.wait(3)
        request_stop[0].set()
        return True

    released = Mock()
    monkeypatch.setattr(runtime_host, "_watch_parent", watch)
    monkeypatch.setattr(runtime_host, "_configure_logging", lambda: None)
    monkeypatch.setattr(runtime_host.logging, "shutdown", lambda: None)
    monkeypatch.setattr(runtime_host.signal, "signal", lambda *args: None)
    monkeypatch.setattr(runtime_worker, "acquire_runtime_worker_lock", acquire)
    monkeypatch.setattr(runtime_worker, "release_runtime_worker_lock", released)
    assert runtime_host.main([]) == 0
    released.assert_called_once_with()


def test_forked_child_cannot_release_a_parent_service_lock(tmp_path: Path) -> None:
    if not hasattr(os, "fork"):
        # A fresh interpreter must respect the same lock on Windows.
        child = """
from forven.runtime_host import _FileLock
from pathlib import Path
import sys
assert not _FileLock(Path(sys.argv[1])).try_acquire()
"""
        lock = runtime_host._FileLock(tmp_path / "runtime.lock")
        try:
            assert lock.try_acquire()
            subprocess.run([sys.executable, "-c", child, str(lock.path)], check=True, timeout=20)
        finally:
            lock.release()
        return

    # Start with a single-threaded interpreter. The child tries both direct
    # release and reacquisition. An inherited flock unlock affects its parent.
    program = """
from forven.runtime_host import _FileLock
from pathlib import Path
import os, sys
path = Path(sys.argv[1])
lock = _FileLock(path)
assert lock.try_acquire()
child = os.fork()
if not child:
    inherited = lock.held
    lock.release()
    os._exit(1 if inherited or lock.try_acquire() else 0)
_, status = os.waitpid(child, 0)
assert status == 0
assert not _FileLock(path).try_acquire()
assert path.read_text() == str(os.getpid())
lock.release()
assert _FileLock(path).try_acquire()
"""
    subprocess.run([sys.executable, "-c", program, str(tmp_path / "runtime.lock")], check=True, timeout=20)
