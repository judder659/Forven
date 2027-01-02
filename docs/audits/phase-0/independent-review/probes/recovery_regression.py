"""Reproduce transient archive status loss separately from snapshot retention."""

from __future__ import annotations

import os
from pathlib import Path
from typing import NoReturn

import pytest
from fastapi import HTTPException

from forven.control_plane import storage
from forven.storage_archive import jobs, state
from tests import test_archive_transfer as fixtures

archive_drive = fixtures.drive


@pytest.fixture(autouse=True)
def deny_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("Network access during archive test")

    for name in ("socket.connect", "socket.connect_ex", "socket.sendto", "create_connection", "getaddrinfo"):
        monkeypatch.setattr("socket." + name, deny)


@pytest.mark.parametrize("transient_reads", [0, 2, 3])
def test_archive_status_after_damaged_snapshot(
    archive_drive: Path, monkeypatch: pytest.MonkeyPatch, transient_reads: int,
) -> None:
    saved = fixtures._connect(archive_drive, monkeypatch)
    revision = saved["revision"]
    snapshot = fixtures._backup()
    snapshot.write_bytes(b"invalid snapshot")
    preview = jobs.start(revision)
    with jobs._lock().acquire(timeout=5):
        assert jobs.status(revision)["state"] == "complete"
    record = state.local() / "job.json"
    # Use the metadata of a real unlinked file on POSIX. Windows can block
    # publication while the reader holds the old file, so simulate that tuple.
    if os.name == "posix":
        with record.open("rb") as prior:
            transfer = jobs.start(revision, preview_id=preview["id"])
            with jobs._lock().acquire(timeout=5):
                detached = os.fstat(prior.fileno())
    else:
        transfer = jobs.start(revision, preview_id=preview["id"])
        with jobs._lock().acquire(timeout=5):
            values = list(record.lstat())
            values[3] = 0
            detached = os.stat_result(values)
    assert detached.st_nlink == 0
    lookup = Path.lstat
    calls = 0

    def stale_metadata(path: Path) -> os.stat_result:
        nonlocal calls
        if path == record:
            calls += 1
            if calls <= transient_reads:
                return detached
        return lookup(path)

    monkeypatch.setattr(Path, "lstat", stale_metadata)
    if transient_reads == 3:
        with pytest.raises(HTTPException) as rejected:
            storage.handle("status")
        assert rejected.value.status_code == 400 and "unreadable" in rejected.value.detail
        assert calls == 3
    report = storage.handle("status")["job"]
    assert calls == transient_reads + 1
    assert report["id"] == transfer["id"] and report["state"] == "error"
    assert "SQLite" in report["message"]
    assert report["verified_files"] == report["freed_bytes"] == 0
    assert snapshot.read_bytes() == b"invalid snapshot"
    assert not list(state.target(saved).glob("*.fva"))
