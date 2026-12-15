"""On-demand storage accounting follows the same snapshot guard as the scheduler."""
import os
import threading
from pathlib import Path

import pytest

from forven import backups, config
from forven.storage_archive import usage


def test_measure_local_files_excludes_links_but_counts_cold_local_copies(tmp_path: Path) -> None:
    home = config.FORVEN_HOME
    for name, size in (("forven.db", 100), ("forven.db-wal", 7), ("forven_lab.db", 60),
                       ("bot-memory.sqlite3", 40), ("forven.db-shm", 88)):
        (home / name).write_bytes(bytes(size))
    results = config.repo_results_dir()
    results.mkdir()
    (results / "chart.json").write_bytes(bytes(200))
    (results / ".forven-quarantine").mkdir()
    (results / ".forven-quarantine/legacy.json.gz").write_bytes(bytes(22))
    offsite = tmp_path / "not-local"
    offsite.mkdir()
    (offsite / "exclude").write_bytes(bytes(800))
    (results / "alias").symlink_to(offsite, target_is_directory=True)
    (results / "link").symlink_to(offsite / "exclude")
    os.link(results / "chart.json", results / "alias.json")
    backups_dir = home / "backups/archive-cache"
    backups_dir.mkdir(parents=True)
    (backups_dir / "newest.fva").write_bytes(bytes(91))

    measured = usage._measure(home)
    assert measured["database_bytes"] == 207
    assert measured["required_bytes"] == 107
    assert measured["backup_bytes"] == 91
    assert measured["results_bytes"] == 222
    assert measured["free_bytes"] > 0 and measured["error"] is None


def test_reserve_and_admission_agree(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    size = 9 * 1024**3 + 1345
    required = backups.required_snapshot_bytes(size)
    assert required == size * 2
    assert backups.required_snapshot_bytes(1024**3) == 6 * 1024**3
    monkeypatch.setattr(backups, "_live_db_bytes", lambda: size)
    available = required
    monkeypatch.setattr(backups.shutil, "disk_usage", lambda _: type("Space", (), {"free": available}))
    backups._require_free_space(tmp_path, "scheduled")
    available -= 1
    with pytest.raises(backups.InsufficientBackupSpace):
        backups._require_free_space(tmp_path, "scheduled")


def test_refresh_and_poll_share_one_scan_and_recover_after_a_manual_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []
    started = threading.Event()
    finish = threading.Event()

    def measure(home: Path) -> dict:
        calls.append(home)
        started.set()
        finish.wait(5)
        return dict(usage._EMPTY, database_bytes=42)

    monkeypatch.setattr(usage, "_measure", measure)
    assert usage.status()["scanning"]
    try:
        assert started.wait(3)
        worker = usage._scan
        for _ in range(40):
            assert usage.status(refresh=True)["scanning"] is True
    finally:
        finish.set()
    assert worker is not None
    worker.join(5)
    assert not usage.status()["scanning"] and usage.status()["database_bytes"] == 42
    assert calls == [config.FORVEN_HOME]
    assert usage.status(refresh=True)["scanning"]
    worker = usage._scan
    if worker:
        worker.join(5)
    assert len(calls) == 2


def test_linked_results_root_never_follows_an_unknown_volume(tmp_path: Path) -> None:
    config.repo_results_dir().symlink_to(tmp_path, target_is_directory=True)
    measured = usage._measure(config.FORVEN_HOME)
    assert measured["results_bytes"] is None and measured["error"]
    assert str(tmp_path) not in measured["error"]
