"""Process-pool workers must not outlive the process that owns their work."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

_POOL_OWNER = """
import multiprocessing
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from forven.strategies.backtest import _init_strategy_worker

pool = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"),
                           initializer=_init_strategy_worker, initargs=(None,))
pid = pool.submit(os.getpid).result(timeout=60)
assert pool.submit(os.getpid).result(timeout=10) == pid
if sys.argv[2] == 'busy':
    pool.submit(time.sleep, 60)
Path(sys.argv[1]).write_text(str(pid), encoding="ascii")
sys.stdin.buffer.read(1)
# The runtime uses a bounded shutdown followed by os._exit, not an executor join.
os._exit(0)
"""


def _alive(worker: psutil.Process) -> bool:
    try:
        return worker.is_running() and worker.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


@pytest.mark.parametrize("state", ["idle", "busy"])
def test_research_worker_exits_with_owner(tmp_path: Path, state: str) -> None:
    ready = tmp_path / "worker.pid"
    with subprocess.Popen(
        [sys.executable, "-c", _POOL_OWNER, str(ready), state],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
    ) as owner:
        worker = None
        try:
            deadline = time.monotonic() + 80
            while not ready.exists() or not ready.stat().st_size:
                assert owner.poll() is None, "pool failed to start"
                assert time.monotonic() < deadline, "pool startup timed out"
                time.sleep(0.05)
            child = psutil.Process(int(ready.read_text(encoding="ascii")))
            assert child.ppid() == owner.pid
            worker = child
            assert owner.stdin is not None
            owner.stdin.close()
            assert owner.wait(timeout=10) == 0
            deadline = time.monotonic() + 5
            while _alive(worker) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not _alive(worker), f"{state} worker outlived its pool owner"
        finally:
            if owner.poll() is None:
                owner.kill()
            if worker is not None and _alive(worker):
                worker.kill()
