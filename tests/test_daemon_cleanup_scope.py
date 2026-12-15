"""An orphan from a different application or profile is never ours to stop."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import psutil
import pytest

from forven import config, daemon


def test_only_confirmed_dead_parent_workers_holding_this_database_are_reaped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    database = tmp_path / "profile" / "forven.db"
    checkout = Path(daemon.__file__).resolve().parent.parent
    monkeypatch.setattr(config, "FORVEN_DB", database)
    monkeypatch.setattr(daemon, "_is_pid_running", lambda pid: pid == 9)
    monkeypatch.setattr(psutil, "pid_exists", lambda pid: pid == 9)

    def worker(pid: int, cwd: Path, held: Path, parent: int | None = 101) -> Mock:
        args = ["python", "-c", "from multiprocessing.spawn import spawn_main; spawn_main()", "--multiprocessing-fork"]
        proc = Mock()
        proc.info = {"pid": pid, "name": "python.exe", "cmdline": args, "ppid": parent}
        proc.cmdline.return_value = args
        proc.cwd.return_value = str(cwd)
        proc.open_files.return_value = [SimpleNamespace(path=str(held))]
        proc.ppid.return_value = parent
        return proc

    owned = worker(201, checkout, database)
    owned_wal = worker(202, checkout, Path(str(database) + "-wal"))
    unreadable = worker(209, checkout, database)
    unreadable.open_files.side_effect = psutil.AccessDenied(209)
    moved = worker(210, checkout, database)
    moved.ppid.return_value = 12
    others = [
        worker(203, tmp_path / "unrelated", database),
        worker(204, checkout, tmp_path / "other profile" / "forven.db"),
        worker(205, checkout, database, parent=9),
        worker(206, checkout, database, parent=None),
        worker(207, checkout, database, parent=0),
        worker(208, checkout, database, parent=1),
        unreadable, moved,
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda fields: [owned, owned_wal, *others])
    assert daemon._sweep_orphan_multiprocessing_workers() == 2
    owned.kill.assert_called_once_with()
    owned_wal.kill.assert_called_once_with()
    for process in others:
        process.kill.assert_not_called()


def test_failed_parent_probe_never_authorizes_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(pid: int) -> bool:
        raise psutil.AccessDenied(pid)

    proc = Mock()
    proc.info = {
        "name": "python", "pid": 203, "ppid": 200,
        "cmdline": ["python", "-c", "from multiprocessing.spawn import spawn_main", "--multiprocessing-fork"],
    }
    proc.cmdline.return_value = proc.info["cmdline"]
    monkeypatch.setattr(daemon, "pid_exists", denied)
    monkeypatch.setattr(psutil, "pid_exists", denied)
    monkeypatch.setattr(psutil, "process_iter", lambda fields: [proc])
    assert daemon._sweep_orphan_multiprocessing_workers() == 0
    proc.kill.assert_not_called()
