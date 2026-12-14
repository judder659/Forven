from __future__ import annotations

from pathlib import Path
import pytest


def test_managed_backup_uses_online_primitive_and_prunes_only_managed_files(tmp_path, monkeypatch):
    import forven.backups as backups

    timestamps = iter([
        "20260101T000001000000Z",
        "20260101T000002000000Z",
        "20260101T000003000000Z",
        "20260101T000004000000Z",
    ])
    created: list[Path] = []

    def fake_backup(destination):
        target = Path(destination)
        target.write_text("sqlite snapshot", encoding="utf-8")
        assert target.suffix == ".partial"
        return target

    monkeypatch.setattr(backups, "backup_db", fake_backup)
    monkeypatch.setattr(backups, "_backup_timestamp", lambda: next(timestamps))
    legacy = tmp_path / "forven.db.bak-legacy"
    legacy.write_text("preserve", encoding="utf-8")

    for _ in range(4):
        created.append(backups.create_managed_db_backup("reset paper", backup_root=tmp_path, retain=2))

    remaining = sorted(tmp_path.glob("forven-*.db"))
    assert len(remaining) == 2
    assert remaining == created[-2:]
    assert all(path.read_text(encoding="utf-8") == "sqlite snapshot" for path in remaining)
    assert legacy.read_text(encoding="utf-8") == "preserve"


def test_managed_backup_removes_partial_target_when_backup_fails(tmp_path, monkeypatch):
    import forven.backups as backups

    def fail_backup(destination):
        Path(destination).write_text("partial", encoding="utf-8")
        raise RuntimeError("backup failed")

    monkeypatch.setattr(backups, "backup_db", fail_backup)
    monkeypatch.setattr(backups, "_backup_timestamp", lambda: "20260101T000001000000Z")

    try:
        backups.create_managed_db_backup("failure", backup_root=tmp_path)
    except RuntimeError as exc:
        assert str(exc) == "backup failed"
    else:
        raise AssertionError("backup failure should propagate")

    assert list(tmp_path.glob("forven-*.db")) == []


def test_interrupted_backup_cannot_displace_last_good_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate a process exit during the write, then a failed retry under disk pressure."""
    import subprocess
    import sys

    import forven.backups as backups

    prior = tmp_path / "forven-scheduled-20260101T000000000000Z.db"
    prior.write_bytes(b"original")
    script = """
import os, sys
from forven import backups
def interrupt(path):
    path.write_bytes(b'incomplete')
    os._exit(17)
backups.backup_db = interrupt
backups._backup_timestamp = lambda: '20261201T000000000000Z'
backups._total_bytes_ceiling = lambda: 10**12
backups._live_db_bytes = lambda: 0
backups.create_managed_db_backup('scheduled', backup_root=sys.argv[1])
"""
    run = subprocess.run([sys.executable, "-c", script, str(tmp_path)], timeout=30,
                         cwd=Path(__file__).resolve().parents[1])
    assert run.returncode == 17
    monkeypatch.setenv("FORVEN_DB_BACKUP_MAX_TOTAL_BYTES", "0")
    monkeypatch.setattr(backups, "_live_db_bytes", lambda: 0)

    def full_disk(path: Path) -> Path:
        path.write_bytes(b"failed retry")
        raise OSError("disk full")

    monkeypatch.setattr(backups, "backup_db", full_disk)
    with pytest.raises(OSError, match="disk full"):
        backups.create_managed_db_backup("scheduled", backup_root=tmp_path)
    assert [p for p, _, _ in backups._managed_snapshots(tmp_path)] == [prior]
    assert prior.read_bytes() == b"original"
    assert not list(tmp_path.glob("*.partial*"))


def test_repeated_timestamp_never_overwrites_a_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import forven.backups as backups

    stamp = "20261001T000001000000Z"
    prior = tmp_path / f"forven-scheduled-{stamp}.db"
    prior.write_bytes(b"previous")
    monkeypatch.setattr(backups, "_backup_timestamp", lambda: stamp)
    monkeypatch.setattr(backups, "backup_db", lambda path: pytest.fail("attempted overwrite"))
    with pytest.raises(FileExistsError):
        backups.create_managed_db_backup("scheduled", backup_root=tmp_path)
    assert prior.read_bytes() == b"previous"


def test_retention_never_follows_a_link_to_an_operator_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import forven.backups as backups

    manual = tmp_path / "manual.db"
    manual.write_bytes(b"operator backup")
    alias = tmp_path / "forven-scheduled-20260101T000000000000Z.db"
    try:
        alias.symlink_to(manual)
    except OSError:
        pytest.skip("requires local symlink support")
    monkeypatch.setenv("FORVEN_DB_BACKUP_MAX_TOTAL_BYTES", "0")
    monkeypatch.setattr(backups, "backup_db", lambda path: (path.write_bytes(b"new"), path)[1])
    backups.create_managed_db_backup("scheduled", backup_root=tmp_path, retain=1)
    assert manual.read_bytes() == b"operator backup"
    assert alias.is_symlink()


def test_published_snapshot_contains_only_committed_wal_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3
    from contextlib import closing

    from forven import backups, db

    live = tmp_path / "live.db"
    root = tmp_path / "backups"
    monkeypatch.setattr(db, "FORVEN_DB", live)
    monkeypatch.setattr(backups, "FORVEN_DB", live)
    monkeypatch.setattr(backups, "_backup_setting", lambda key: None)
    with closing(sqlite3.connect(live)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("CREATE TABLE evidence (value TEXT)")
        writer.execute("INSERT INTO evidence VALUES ('saved')")
        writer.commit()
        writer.execute("INSERT INTO evidence VALUES ('pending')")
        first = backups.create_managed_db_backup("scheduled", backup_root=root, retain=2)
        writer.commit()
        second = backups.create_managed_db_backup("scheduled", backup_root=root, retain=2)

    for path, expected in [(first, [("saved",)]), (second, [("saved",), ("pending",)])]:
        assert path.is_file()
        with closing(sqlite3.connect(path.as_uri() + "?immutable=1", uri=True)) as copy:
            assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert copy.execute("SELECT value FROM evidence ORDER BY rowid").fetchall() == expected
    assert not list(root.glob("*.partial*"))


def test_retention_protects_new_copy_after_clock_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import time

    import forven.backups as backups

    prior = tmp_path / "forven-scheduled-20300101T000000000000Z.db"
    prior.write_bytes(b"earlier")
    future = time.time() + 3600
    os.utime(prior, (future, future))
    monkeypatch.setattr(backups, "backup_db", lambda path: (path.write_bytes(b"new"), path)[1])
    fresh = backups.create_managed_db_backup("scheduled", backup_root=tmp_path, retain=1)
    assert fresh.read_bytes() == b"new"
    assert not prior.exists()
