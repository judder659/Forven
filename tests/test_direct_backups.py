"""All destinations here are disposable folders, including the simulated drive."""

from __future__ import annotations

import asyncio
import io
import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from forven import backups, config, db, scheduler
from forven.storage_archive import codec, direct, jobs, snapshot, state, store, transfer

PHRASE = "fixture passphrase for direct archive tests"
JOB = {
    "id": "backup",
    "name": "Backup",
    "command": "db_backup",
    "payload": '{"kind":"db_backup"}',
}


@pytest.fixture
def drive(forven_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = tmp_path / "test mount"
    base.mkdir()
    monkeypatch.setattr(store.ArchiveStore, "same_volume", lambda *_: False)
    probe = state.probe(str(base))
    state.configure(
        "new",
        dict(
            directory=str(base),
            results=False,
            backups=True,
            minimum_days=90,
            automatic=True,
            remove_local=True,
        ),
        ticket=probe["ticket"],
        passphrase=PHRASE,
    )
    return state.target(state.current())


def _no_local() -> None:
    assert not list((config.FORVEN_HOME / "backups").rglob("*.db"))
    assert not list((config.FORVEN_HOME / "backups").rglob("*.fva"))
    assert not list((config.FORVEN_HOME / "backups").rglob("*.partial"))


def _restore(archive: Path, destination: Path) -> Path:
    receipt = codec.restore(archive, destination, PHRASE)
    path = destination / receipt.name
    with closing(sqlite3.connect(path.as_uri() + "?immutable=1", uri=True)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    return path


def test_scheduler_direct_wal_roundtrip_while_another_writer_commits(
    drive: Path,
    forven_db: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scheduler, "_after_backup", jobs.after_backup)
    monkeypatch.setattr(backups, "backup_db", lambda *_: pytest.fail("local snapshot"))
    monkeypatch.setattr(
        transfer, "_cache_snapshot", lambda *_: pytest.fail("local cache")
    )
    monkeypatch.setattr(
        backups, "_enforce_total_size_ceiling", lambda *_a, **_kw: pytest.fail("prune")
    )
    with closing(sqlite3.connect(forven_db)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE stream_test(data BLOB)")
        writer.execute("CREATE VIRTUAL TABLE stream_fts USING fts5(body)")
        writer.execute("INSERT INTO stream_fts VALUES ('secret text for recovery')")
        blob = os.urandom(1100000)
        writer.execute("INSERT INTO stream_test VALUES (?)", (blob,))
        writer.commit()
        assert Path(str(forven_db) + "-wal").stat().st_size > len(blob)
        original = codec.seal_blocks

        def concurrent(*args: Any, **kwargs: Any) -> codec.Receipt:
            with closing(sqlite3.connect(forven_db, timeout=1)) as other:
                other.execute("INSERT INTO stream_test VALUES ('later')")
                other.commit()
            assert not list(drive.glob("*.fva"))
            _no_local()
            return original(*args, **kwargs)

        monkeypatch.setattr(codec, "seal_blocks", concurrent)
        assert asyncio.run(scheduler.run_job(JOB)) == ("ok", None)
        assert writer.execute("SELECT count(*) FROM stream_test").fetchone() == (2,)
    _no_local()
    (archive,) = drive.glob("forven-scheduled-*.fva")
    assert not list(drive.glob(".pending-*"))
    raw = archive.read_bytes()
    assert raw.startswith(codec._MAGIC)
    assert b"SQLite format 3" not in raw and b"secret text for recovery" not in raw
    restored = _restore(archive, tmp_path / "recovery")
    with closing(sqlite3.connect(restored)) as recovered:
        assert recovered.execute("SELECT * FROM stream_test").fetchall() == [(blob,)]
        assert recovered.execute(
            "SELECT count(*) FROM stream_fts WHERE stream_fts MATCH 'secret'"
        ).fetchone() == (1,)
    saved = direct.status(state.profile(), state.current())
    assert saved["state"] == "verified" and saved["file"] == archive.name
    assert saved["bytes"] == restored.stat().st_size and saved["stored_bytes"] == len(
        raw
    )
    catalog = json.loads((state.local() / "catalog.jsonl").read_text())
    assert catalog["original"] == restored.name and catalog["file"] == archive.name
    assert PHRASE not in json.dumps(saved) and str(drive) not in json.dumps(saved)


def test_upgrade_requires_remote_restore_point_and_never_falls_back(
    drive: Path,
    tmp_path: Path,
) -> None:
    with db.get_db() as conn:
        conn.execute("DROP TABLE portfolio_strict_intents")
        conn.execute(
            "DELETE FROM schema_migrations WHERE name='2026_12_portfolio_evidence_v2'"
        )
    marker = drive / ".forven-archive"
    marker.rename(drive / "offline")
    with pytest.raises(RuntimeError, match="Upgrade paused before migration"):
        db.init_db()
    with db.get_db() as conn:
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='portfolio_strict_intents'"
        ).fetchone()
    _no_local()
    (drive / "offline").rename(marker)
    db.init_db()
    db.init_db()
    (archive,) = drive.glob("forven-pre-migration-*.fva")
    _no_local()
    recovered = _restore(archive, tmp_path / "pre-upgrade")
    with closing(sqlite3.connect(recovered)) as prior, db.get_db() as current:
        query = "SELECT 1 FROM sqlite_master WHERE name='portfolio_strict_intents'"
        assert not prior.execute(query).fetchone() and current.execute(query).fetchone()


@pytest.mark.parametrize(
    "failure",
    ["offline", "same_drive", "key", "disconnect", "tamper", "space", "timeout"],
)
def test_failed_copy_never_replaces_good_backup_or_dispatches_cleanup(
    drive: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    prior = backups.create_managed_db_backup("scheduled")
    before = prior.read_bytes()
    verified = direct.status(state.profile(), state.current())["verified_at"]
    monkeypatch.setattr(
        scheduler, "_after_backup", lambda: pytest.fail("unexpected cleanup")
    )
    if failure == "offline":
        (drive / ".forven-archive").unlink()
    if failure == "same_drive":
        monkeypatch.setattr(store.ArchiveStore, "same_volume", lambda *_: True)
    if failure == "key":
        state.save_json("settings.json", dict(state.current(), wrapped_key="broken"))
    if failure == "timeout":
        monkeypatch.setattr(direct, "_TIMEOUT", 0)
    if failure == "space":
        monkeypatch.setattr(backups, "required_stream_bytes", lambda *_: 10**25)
    if failure in ("tamper", "disconnect"):
        verify = codec.verify

        def interrupt(path: Path, **kwargs: Any) -> codec.Receipt:
            assert path.name.startswith(".pending-")
            if failure == "tamper":
                with path.open("r+b") as file:
                    file.truncate(42)
            else:
                state.disconnect(state.current()["revision"])
            return verify(path, **kwargs)

        monkeypatch.setattr(codec, "verify", interrupt)
    result, message = asyncio.run(scheduler.run_job(JOB))
    assert (
        result == "error"
        and message
        and str(drive) not in message
        and PHRASE not in message
    )
    assert list(drive.glob("*.fva")) == [prior] and not list(drive.glob(".pending-*"))
    assert prior.read_bytes() == before
    _no_local()
    if failure != "disconnect":
        report = direct.status(state.profile(), state.current())
        assert report["state"] == "error" and report["verified_at"] == verified


def test_stream_requires_successful_check_after_last_page() -> None:
    page = b"SQLite format 3\0\x02\x00".ljust(512, b"x")
    encoded = page.hex().encode()
    valid = b"1|" + encoded + b"\n"
    assert list(snapshot._blocks(io.BytesIO(valid + b"ok\n"), 512, 1)) == [page]
    for corrupt in (
        b"2|" + encoded + b"\nok\n",
        b"1|" + encoded[:-1] + b"\nok\n",
        b"1|" + b"0" * 1024 + b"\nok\n",
        valid,
        valid + b"CHECK constraint failed\n",
        valid + b"ok\nextra",
    ):
        with pytest.raises(codec.ArchiveError):
            list(snapshot._blocks(io.BytesIO(corrupt), 512, 1))


def test_failed_final_check_blocks_upgrade_and_discards_pending_archive(
    drive: Path, forven_db: Path,
) -> None:
    with closing(sqlite3.connect(forven_db)) as conn:
        conn.execute("CREATE TABLE invalid_data (n INTEGER)")
        page = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='invalid_data'").fetchone()[0]
        width = conn.execute("PRAGMA page_size").fetchone()[0]
        conn.execute("DELETE FROM schema_migrations WHERE name='2026_12_portfolio_evidence_v2'")
        conn.commit()
        assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    # Damage only the unused test table's page. The schema and all pages
    # can still be streamed, but the final SQLite check must reject it.
    with forven_db.open("r+b") as file:
        file.seek((page - 1) * width)
        file.write(b"\x00")
    with pytest.raises(RuntimeError, match="failed its SQLite checks"):
        db.init_db()
    with closing(sqlite3.connect(forven_db)) as conn:
        assert not conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name='2026_12_portfolio_evidence_v2'"
        ).fetchone()
    assert not list(drive.glob("*.fva"))
    assert not list(drive.glob(".pending-*"))
    _no_local()


def test_wal_reader_released_if_network_writer_stalls(
    forven_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with closing(sqlite3.connect(forven_db)) as writer:
        writer.execute("CREATE TABLE slow_test(x)")
        writer.execute("INSERT INTO slow_test VALUES(zeroblob(2500000))")
        writer.commit()
        with pytest.raises(codec.ArchiveError, match="timed out"):
            with snapshot.stream(forven_db, 0, time.monotonic() + 1) as (_, blocks):
                next(blocks)
                writer.execute("INSERT INTO slow_test VALUES('second')")
                writer.commit()
                writer.execute("PRAGMA busy_timeout=3000")
                assert (
                    writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
                )


def test_malformed_settings_are_not_permission_to_write_locally(drive: Path) -> None:
    state.save_json(
        "settings.json",
        {"revision": "same", "backups": True, "automatic": True, "remove_local": True},
    )
    with pytest.raises(codec.ArchiveError):
        backups.create_managed_db_backup("scheduled")
    _no_local()


def test_manual_requests_and_selected_destinations_stay_local(
    drive: Path,
    tmp_path: Path,
) -> None:
    manual = backups.create_managed_db_backup("manual")
    alternate = backups.create_managed_db_backup(
        "scheduled", backup_root=tmp_path / "explicit"
    )
    assert (
        manual.exists()
        and alternate.exists()
        and manual.suffix == alternate.suffix == ".db"
    )
    assert not list(drive.glob("*.fva"))


def test_only_large_pre_migration_archives_get_a_longer_bounded_deadline() -> None:
    source = Mock(spec=Path)
    for gib, timeout in [(1, 540), (3, 540), (9, 1620), (20, 1800)]:
        source.lstat.return_value.st_size = gib * 1024**3
        assert direct._backup_timeout("pre-migration", source) == timeout
        assert direct._backup_timeout("scheduled", source) == 540


def test_stalled_mount_releases_caller_but_blocks_overlapping_work(
    drive: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, release = threading.Event(), threading.Event()
    original = store.ArchiveStore.target

    def stall(self: store.ArchiveStore, settings: dict) -> Path:
        entered.set()
        assert release.wait(5)
        return original(self, settings)

    monkeypatch.setattr(direct, "_TIMEOUT", 0.4)
    monkeypatch.setattr(store.ArchiveStore, "target", stall)
    before = time.monotonic()
    try:
        with pytest.raises(codec.ArchiveError, match="timed out"):
            backups.create_managed_db_backup("pre-migration")
        assert entered.is_set() and time.monotonic() - before < 3
        with pytest.raises(codec.ArchiveError) as overlap:
            backups.create_managed_db_backup("scheduled")
        assert str(overlap.value) == jobs.BUSY
    finally:
        release.set()
        with jobs._lock().acquire(timeout=5):
            pass
    assert direct.status(state.profile(), state.current())["state"] == "error"
    assert not list(drive.glob("*.fva")) and not list(drive.glob(".pending-*"))
    _no_local()


def test_missing_profile_key_is_not_regenerated_for_encrypted_archive(
    drive: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import secret_storage

    missing = tmp_path / "lost.key"
    monkeypatch.delenv("FORVEN_ENCRYPTION_KEY", raising=False)
    monkeypatch.setattr(secret_storage, "_preferred_key_path", lambda: missing)
    monkeypatch.setattr(
        secret_storage, "_legacy_key_path", lambda: tmp_path / "legacy.key"
    )
    with pytest.raises(codec.ArchiveError, match="Cannot unlock"):
        backups.create_managed_db_backup("scheduled")
    assert not missing.exists()
    assert not list(drive.glob("*.fva"))
    _no_local()


def test_status_is_local_and_reports_actual_route_and_reserve(
    drive: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.control_plane import storage
    from forven.storage_archive import usage

    backup = backups.create_managed_db_backup("scheduled")
    monkeypatch.setattr(
        store.ArchiveStore, "target", lambda *_: pytest.fail("drive touched")
    )
    storage.handle("refresh")
    if worker := usage._scan:
        worker.join(5)
    status = storage.handle("status")
    assert status["backup_route"] == "direct"
    assert status["database_backup"]["file"] == backup.name
    assert status["database_backup"]["state"] == "verified"
    assert status["usage"]["required_bytes"] == backups.required_stream_bytes(
        backups._live_db_bytes()
    )
    assert PHRASE not in json.dumps(status)
    assert not any(
        name in json.dumps(status) for name in ("salt", "wrapped_key", "marker")
    )


def test_archive_setting_drift_during_verification_aborts_publish(
    drive: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verify = codec.verify

    def change(path: Path, **kwargs: Any) -> codec.Receipt:
        state.save_json("settings.json", dict(state.current(), automatic=False))
        return verify(path, **kwargs)

    monkeypatch.setattr(codec, "verify", change)
    with pytest.raises(codec.ArchiveError) as failure:
        backups.create_managed_db_backup("scheduled")
    assert str(failure.value) == state.CHANGED
    assert not list(drive.glob("*.fva")) and not list(drive.glob(".pending-*"))
    _no_local()


def test_lost_policy_cannot_silently_change_a_direct_route_to_local(
    drive: Path,
) -> None:
    previous = backups.create_managed_db_backup("scheduled")
    settings = state.current()
    (state.local() / "settings.json").unlink()
    with pytest.raises(codec.ArchiveError, match="settings are missing"):
        backups.create_managed_db_backup("scheduled")
    _no_local()
    state.save_json("settings.json", settings)
    state.disconnect(settings["revision"])
    local = backups.create_managed_db_backup("scheduled")
    assert local.parent == config.FORVEN_HOME / "backups/database"
    assert previous.exists() and local.is_file()


@pytest.mark.parametrize("route", ["scheduled", "pre-migration", "transfer"])
def test_smb_refreshes_metadata_on_first_read_open(
    drive: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """SMB can return provisional write times until the first read handle."""
    from forven.storage_archive import sources

    original = store.open_result_file
    refreshed: set[Path] = set()

    def reopen(filename: str, flags: int) -> int:
        path = Path(filename)
        fd = original(filename, flags)
        if (
            path.parent == drive
            and (path.name.startswith(".pending-") or path.suffix == ".fva")
            and not refreshed
        ):
            info = os.fstat(fd)
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns - 3_000_000_000))
            refreshed.add(path)
        return fd

    monkeypatch.setattr(store, "open_result_file", reopen)
    monkeypatch.setattr(codec, "open_result_file", reopen)
    if route == "transfer":
        target = (
            config.FORVEN_HOME
            / "backups/database/forven-scheduled-20261001T020000000001Z.db"
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        db.backup_db(target)
        (source,) = sources.scheduled()
        settings = state.current()
        copy = transfer.send(source, settings, state.archive_key(settings))
        copy.recheck(drive)
        archive = copy.path
    else:
        archive = backups.create_managed_db_backup(route)
        _no_local()
    assert refreshed and archive.is_file()
    assert codec.verify(archive, phrase=PHRASE).size > 0
    assert not list(drive.glob(".pending-*"))


def test_actual_metadata_change_during_readback_blocks_publication(
    drive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    verify = codec.verify

    def change(path: Path, **kwargs: Any) -> codec.Receipt:
        receipt = verify(path, **kwargs)
        info = path.stat()
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 3_000_000_000))
        return receipt

    monkeypatch.setattr(codec, "verify", change)
    with pytest.raises(codec.ArchiveError, match="changed during verification"):
        backups.create_managed_db_backup("scheduled")
    assert not list(drive.glob("*.fva")) and not list(drive.glob(".pending-*"))
    assert not (state.profile().local() / "catalog.jsonl").exists()
    _no_local()


def test_readback_cache_advice_is_optional(
    drive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked: list[Path] = []
    original = codec.verify

    def unavailable(*args: Any) -> None:
        raise OSError("filesystem has no cache advice")

    def verify(path: Path, **kwargs: Any) -> codec.Receipt:
        checked.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(os, "posix_fadvise", unavailable, raising=False)
    monkeypatch.setattr(os, "POSIX_FADV_DONTNEED", 4, raising=False)
    monkeypatch.setattr(codec, "verify", verify)
    archive = backups.create_managed_db_backup("scheduled")
    assert archive.is_file() and archive.parent == drive
    assert len(checked) == 1 and checked[0].name.startswith(".pending-")
    _no_local()
