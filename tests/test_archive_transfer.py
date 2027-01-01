"""Real SQLite, encrypted byte round trips and opt-in archive failure paths."""
from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from forven import config, scheduler
from forven.db import get_db
from forven.storage_archive import codec, jobs, sources, state, store, transfer, usage

PHRASE = "local recovery passphrase for fixtures"
URL = "/api/system/storage"


@pytest.fixture
def drive(tmp_path: Path, forven_db: Path) -> Path:
    drive = tmp_path / "mounted"
    drive.mkdir()
    config.repo_results_dir().mkdir()
    (config.FORVEN_HOME / "backups/database").mkdir(parents=True)
    with get_db() as db:
        for stage in ("archived", "rejected", "paper", "probation"):
            db.execute("INSERT INTO strategies(id,name,type,status,stage) VALUES(?,?,'custom',?,?)", (stage,) * 4)
    yield drive
    worker = usage._scan
    if worker:
        worker.join(5)


def _result(rid: str, stage: str = "archived", date: str = "2020-01-01", status: str = "completed") -> Path:
    with get_db() as db:
        db.execute("""INSERT INTO backtest_results
                      (result_id,strategy_id,result_type,config_json,metrics_json,created_at)
                      VALUES(?,?,'backtest',?,'{}',?)""", (rid, stage, json.dumps({"status": status}), date))
    path = config.repo_results_dir() / f"{rid}_trades.json"
    path.write_bytes(b'[{"trade":1}]')
    stamp = time.time() - 150 * 86400
    os.utime(path, (stamp, stamp))
    return path


def _backup(day: int = 1, kind: str = "scheduled") -> Path:
    path = config.FORVEN_HOME / f"backups/database/forven-{kind}-202601{day:02d}T020106000001Z.db"
    with get_db() as db, closing(sqlite3.connect(path)) as target:
        db.backup(target)
    return path


def _connect(folder: Path, monkeypatch: pytest.MonkeyPatch, *, remove: bool = True, auto: bool = False) -> dict:
    if remove:
        monkeypatch.setattr(store.ArchiveStore, "same_volume", lambda *_: False)
    probe = state.probe(str(folder))
    settings = dict(directory=str(folder), results=True, backups=True, remove_local=remove,
                    minimum_days=90, automatic=auto)
    state.configure("new", settings, ticket=probe["ticket"], passphrase=PHRASE)
    return state.current()


def _wait(revision: str) -> dict:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        report = jobs.status(revision)
        if report and report["state"] != "running":
            with jobs._lock().acquire(timeout=4):
                terminal = jobs.status(revision)
                assert terminal and terminal["id"] == report["id"] and terminal["state"] != "running"
                return terminal
        time.sleep(.01)
    pytest.fail("Archive job did not finish")


def _run(saved: dict) -> dict:
    revision = saved["revision"]
    initial = jobs.start(revision)
    assert _wait(revision)["state"] == "complete"
    jobs.start(revision, preview_id=initial["id"])
    return _wait(revision)


def test_file_version_matches_readback_after_rename_and_detects_later_changes(tmp_path: Path) -> None:
    pending = tmp_path / ".pending"
    pending.write_bytes(b"archive")
    published = pending.rename(tmp_path / "result.fva")
    # Give the file a write time distinct from its creation time on Windows.
    os.utime(published, (1_700_000_000, 1_700_000_000))
    baseline = store.readback_version(published)
    assert store.file_version(published) == baseline
    os.utime(published, (1_700_000_000, 1_700_000_005))
    assert store.file_version(published) != baseline


def test_only_cold_completed_owned_results_and_closed_scheduled_snapshots(
    drive: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = _connect(drive, monkeypatch)
    first = _result("bt_1")
    second = _result("bt_2", "rejected")
    warm = _result("bt_warm")
    warm.touch()
    _result("bt_soon", date="2050-01-01")
    _result("bt_unknown", date="bad")
    _result("bt_failed", status="failed")
    _result("bt_active", stage="paper")
    _result("bt_live", stage="probation")
    _result("bt_pin")
    _result("bt_task")
    with get_db() as db:
        db.execute("UPDATE strategies SET pinned_backtest_id='bt_pin' WHERE id='paper'")
        db.execute("""INSERT INTO tasks(type,payload,status) VALUES ('task','{"result_id":"bt_task"}','pending')""")
    _backup(1, "pre-migration")
    _backup(1, "scheduled-full")
    busy = _backup(1)
    Path(str(busy) + "-wal").touch()
    alias = _backup(2)
    os.link(alias, alias.with_suffix(".link"))
    full = _backup(3)
    assert {s.path for s in sources.select(saved)} == {first, second, full}


def test_removal_requires_full_verification_and_retains_newest_offline_snapshot(
    drive: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    saved = _connect(drive, monkeypatch)
    older, latest = _backup(1), _backup(2)
    manual = _backup(3, "pre-migration")
    cold, pinned = _result("bt_cold"), _result("bt_here", "paper")
    expected = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (cold, older, latest)}
    original_bytes = sum(p.stat().st_size for p in (cold, older, latest))
    job = _run(saved)
    assert job["state"] == "complete" and job["verified_files"] == 3 and job["skipped_files"] == 0
    assert not any(p.exists() for p in (cold, older, latest))
    assert manual.exists() and pinned.exists() and config.FORVEN_DB.exists()
    assert len(list(state.target(saved).glob("*.fva"))) == 3
    downloaded = {}
    for i, path in enumerate(state.target(saved).glob("*.fva")):
        receipt = codec.restore(path, tmp_path / f"recover-{i}", PHRASE)
        downloaded[receipt.name] = receipt.sha256
    assert downloaded == expected
    drive.rename(drive.with_name("offline"))
    cached, = (config.FORVEN_HOME / "backups/archive-cache").glob("*.fva")
    assert job["freed_bytes"] == original_bytes - cached.stat().st_size
    assert codec.verify(cached, phrase=PHRASE).sha256 == expected[latest.name]
    assert PHRASE not in (state.local() / "catalog.jsonl").read_text()


def test_preview_never_includes_new_or_replaced_files_and_cannot_be_replayed(
    drive: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = _connect(drive, monkeypatch)
    revision = saved["revision"]
    item = _result("bt_seen")
    jobs.start(revision)
    plan = _wait(revision)
    assert plan["total_files"] == 1
    assert item.name not in (state.local() / "preview.json").read_text()
    item.write_text("replaced")
    newcomer = _result("bt_new")
    jobs.start(revision, preview_id=plan["id"])
    end = _wait(revision)
    assert end["skipped_files"] == 1 and not end["verified_files"]
    assert newcomer.exists() and item.read_text() == "replaced"
    with pytest.raises(codec.ArchiveError, match="preview"):
        jobs.start(revision, preview_id=plan["id"])


@pytest.mark.parametrize("fault", ["pin", "corrupt", "same_device", "disconnect", "missing", "changed"])
def test_loss_of_permission_or_identity_keeps_the_local_copy(
    drive: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    saved = _connect(drive, monkeypatch)
    path = _result("bt_safe")
    source, = sources.select(saved)
    copy = transfer.send(source, saved, state.archive_key(saved))
    if fault == "pin":
        with get_db() as db:
            db.execute("UPDATE strategies SET pinned_backtest_id='bt_safe' WHERE id='paper'")
    elif fault == "corrupt":
        copy.path.write_bytes(b"partial")
    elif fault == "same_device":
        monkeypatch.setattr(store.ArchiveStore, "same_volume", lambda *_: True)
    elif fault == "disconnect":
        state.disconnect(saved["revision"])
    elif fault == "missing":
        drive.rename(drive.with_name("dismounted"))
    elif fault == "changed":
        path.write_bytes(b"new local file")
    if fault in {"pin", "changed"}:
        assert transfer.retire_results([copy], saved) == (0, 1)
    else:
        with pytest.raises(codec.ArchiveError):
            transfer.retire_results([copy], saved)
    assert path.exists()
    if fault == "missing":
        assert not drive.exists()


def test_a_corrupt_existing_copy_never_authorizes_removal(
    drive: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = _connect(drive, monkeypatch)
    source = _result("bt_local")
    item, = sources.select(saved)
    existing = state.target(saved) / item.archive_name
    existing.write_bytes(b"broken")
    result = _run(saved)
    assert result["state"] == "error" and result["verified_files"] == 0
    assert existing.read_bytes() == b"broken" and source.exists()


def test_damaged_snapshot_stays_local(drive: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = _connect(drive, monkeypatch)
    path = _backup()
    path.write_text("invalid snapshot")
    terminal = _run(saved)
    assert terminal["state"] == "error" and "SQLite" in terminal["message"]
    assert terminal["verified_files"] == terminal["freed_bytes"] == 0
    job = state.local() / "job.json"
    lookup = Path.lstat
    misses = 0

    def replaced(record: Path) -> os.stat_result:
        nonlocal misses
        info = lookup(record)
        if record == job and misses < 3:
            misses += 1
            fields = list(info)
            fields[3] = 0  # original file was unlinked by a replacement
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(Path, "lstat", replaced)
    assert jobs.status(saved["revision"]) == terminal and misses == 3
    assert path.read_text() == "invalid snapshot"
    assert not list(state.target(saved).glob("*.fva"))


def test_copy_only_is_idempotent_and_a_job_lock_prevents_overlap(drive: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = _connect(drive, monkeypatch, remove=False)
    original = _result("bt_local")
    with jobs._lock(), pytest.raises(codec.ArchiveError, match="running"):
        jobs.start(saved["revision"])
    assert _run(saved)["verified_files"] == 1
    assert _run(saved)["verified_files"] == 1
    assert original.exists() and len(list(state.target(saved).glob("*.fva"))) == 1
    state.save_json("job.json", {"state": "running", "revision": saved["revision"]})
    assert jobs.status(saved["revision"])["state"] == "error"


@pytest.mark.parametrize("revision", ["current", "reconfigured"])
def test_archive_status_returns_the_current_receipt_after_lock_acquisition(
    drive: Path, monkeypatch: pytest.MonkeyPatch, revision: str,
) -> None:
    state.save_json("job.json", {"revision": "current", "state": "running", "verified_files": 0})
    terminal = {"state": "complete", "verified_files": 2}
    original_lock = jobs._lock

    def finish_before_lock():
        state.save_json("job.json", {"revision": revision, **terminal})
        return original_lock()

    monkeypatch.setattr(jobs, "_lock", finish_before_lock)
    assert jobs.status("current") == (terminal if revision == "current" else None)
    assert state.read_json("job.json") == {"revision": revision, **terminal}


def test_api_does_not_echo_passphrases_or_touch_remote_on_get(
    drive: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.api import app

    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 10335))
    check = client.post(URL + "/archive/test", json={"directory": str(drive)})
    assert check.status_code == 200
    body = dict(directory=str(drive), backups=True, results=True, minimum_days=90, automatic=False,
                remove_local=False, revision="new", ticket=check.json()["ticket"], passphrase=PHRASE)
    invalid = client.put(URL + "/archive", json={**body, "automatic": "true"})
    assert invalid.status_code == 422 and PHRASE not in invalid.text
    rejected = TestClient(app, base_url="http://localhost", client=("192.0.2.1", 8833))
    assert rejected.put(URL + "/archive", json=body).status_code == 403
    saved = client.put(URL + "/archive", json=body)
    assert saved.status_code == 200 and saved.json()["archive"]["directory"] == str(drive)
    assert "wrapped_key" not in saved.text and PHRASE not in saved.text and body["ticket"] not in saved.text
    assert client.put(URL + "/archive", json=body).status_code == 409
    monkeypatch.setattr(state, "target", lambda _: pytest.fail("GET must stay local"))
    assert client.get(URL).json()["archive"] == saved.json()["archive"]
    client.headers["x-operator-key"] = "incorrect"
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "temporary-local-operator")
    assert client.get(URL).status_code in (401, 403)
    assert client.post(URL + "/archive/disconnect", json={"revision": saved.json()["revision"]}).status_code in (401, 403)


@pytest.mark.parametrize("action", ["save", "test"])
def test_stalled_drive_does_not_commit_a_late_configuration(
    drive: Path, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    from types import SimpleNamespace

    from fastapi import HTTPException

    from forven.control_plane import storage

    saved = _connect(drive, monkeypatch, remove=False)
    ticket = state.read_json("test.json")
    body = storage.FolderRequest(directory=str(drive))
    if action == "save":
        changes = dict(state.public(saved), automatic=True)
        body = storage.ArchiveRequest(revision=saved["revision"], **changes)
    release = threading.Event()
    checked = threading.Event()
    target = state.target

    def delayed(settings: dict) -> Path:
        assert release.wait(5)
        folder = target(settings)
        checked.set()
        return folder

    # Simulate a timed wait expiring before the next monotonic clock tick.
    # Keep the actual thread wait and both calls through the API handler.
    clock = SimpleNamespace(monotonic=lambda: 100.0, time=time.time)
    monkeypatch.setattr(state, "time", clock)
    monkeypatch.setattr(storage, "time", clock)
    monkeypatch.setattr(storage, "_DRIVE_SECONDS", .05)
    monkeypatch.setattr(state, "target", delayed)
    try:
        with pytest.raises(HTTPException) as first:
            storage.handle(action, body)
        with pytest.raises(HTTPException) as second:
            storage.handle(action, body)
        assert first.value.status_code == second.value.status_code == 503
        assert first.value.detail == state.OFFLINE
        assert "still in progress" in second.value.detail
    finally:
        release.set()
        # Wait until the worker has finished, including any late writes.
        assert storage._DRIVE.acquire(timeout=5)
        storage._DRIVE.release()
    assert checked.is_set()
    assert state.current() == saved
    assert state.read_json("test.json") == ticket


def test_disconnect_while_drive_is_checked_prevents_reconnect(
    drive: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from forven.control_plane import storage

    saved = _connect(drive, monkeypatch, remove=False)
    changes = dict(state.public(saved), automatic=True)
    body = storage.ArchiveRequest(revision=saved["revision"], **changes)
    target = state.target

    def disconnect_after_check(settings: dict) -> Path:
        folder = target(settings)
        state.disconnect(saved["revision"])
        return folder

    monkeypatch.setattr(state, "target", disconnect_after_check)
    with pytest.raises(HTTPException) as stale:
        storage.handle("save", body)
    assert stale.value.status_code == 409
    assert stale.value.detail == state.CHANGED
    assert state.public(state.current()) is None


def test_scheduled_archive_starts_only_after_a_successful_snapshot(
    drive: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import backups

    saved = _connect(drive, monkeypatch, remove=False, auto=True)
    monkeypatch.setattr(scheduler, "_after_backup", jobs.after_backup)
    monkeypatch.setattr(backups, "create_managed_db_backup", lambda reason: _backup())
    job = dict(id="backup", command="db_backup", name="Scheduled backup", payload=json.dumps({"kind": "db_backup"}))
    outcome = asyncio.run(scheduler.run_job(job))
    assert outcome == ("ok", None)
    assert _wait(saved["revision"])["verified_files"] == 1

    def fail(reason: str) -> None:
        raise backups.InsufficientBackupSpace("test reserve")

    monkeypatch.setattr(backups, "create_managed_db_backup", fail)
    monkeypatch.setattr(scheduler, "_after_backup", lambda: pytest.fail("failed backup dispatched archive"))
    assert asyncio.run(scheduler.run_job(job)) == ("error", "test reserve")


def test_result_selection_rechecks_incomplete_directory_metadata(
    drive: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows directory entries lack the link count and file identity."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    saved = _connect(drive, monkeypatch, remove=False)
    single = _result("bt_single")
    linked = _result("bt_linked")
    alias = linked.with_name("alias_trades.json")
    os.link(linked, alias)
    vanished = _result("bt_vanished")

    def entry(path: Path) -> SimpleNamespace:
        values = list(path.lstat())
        values[1:4] = [0, 0, 0]  # st_ino, st_dev, st_nlink
        return SimpleNamespace(name=path.name, path=str(path), stat=lambda **kw: os.stat_result(values))

    entries = [entry(path) for path in (single, linked, alias, vanished)]
    vanished.unlink()
    original = os.scandir

    def scan(path: Path) -> object:
        if path == single.parent:
            return nullcontext(iter(entries))
        return original(path)

    with monkeypatch.context() as mock:
        mock.setattr(os, "scandir", scan)
        selected = sources.select(saved)
        size = usage._tree_size(single.parent)
    assert [item.path for item in selected] == [single]
    assert selected[0].unchanged()
    assert size == single.stat().st_size + linked.stat().st_size


def test_snapshot_error_survives_a_concurrent_status_reader(drive: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = _connect(drive, monkeypatch)
    path = _backup()
    path.write_bytes(b"invalid snapshot")
    original = os.replace
    blocked = False

    def replace(source: Path, destination: Path) -> None:
        nonlocal blocked
        if not blocked and Path(destination).name == "job.json" and json.loads(Path(source).read_bytes())["state"] == "error":
            blocked = True
            error = PermissionError("status reader still holds the previous file")
            error.winerror = 32
            raise error
        original(source, destination)

    monkeypatch.setattr(os, "replace", replace)
    result = _run(saved)
    assert blocked and result["state"] == "error" and "SQLite" in result["message"]
    assert path.read_bytes() == b"invalid snapshot"


@pytest.mark.parametrize("denials", [1, 2, 3])
def test_archive_status_windows_open_conflict(
    drive: Path, monkeypatch: pytest.MonkeyPatch, denials: int,
) -> None:
    from types import SimpleNamespace

    job = state.local() / "job.json"
    state.save_json(job.name, {"revision": "current", "state": "running"})
    original = os.open
    attempts = 0
    waits: list[float] = []

    def open_record(path: str, flags: int, *args: object, **kwargs: object) -> int:
        nonlocal attempts
        if Path(path) == job:
            attempts += 1
            if attempts <= denials:
                if attempts == 1:
                    state.save_json(job.name, {"revision": "current", "state": "complete"})
                raise PermissionError(errno.EACCES, "Permission denied", path)
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(store, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(store, "time", SimpleNamespace(sleep=waits.append))
    monkeypatch.setattr(os, "open", open_record)
    if denials < 3:
        assert jobs.status("current") == {"state": "complete"}
    else:
        with pytest.raises(codec.ArchiveError, match="unreadable"):
            jobs.status("current")
    assert attempts == min(denials + 1, 3)
    assert waits == [0.01, 0.02][:denials]


@pytest.mark.parametrize("updates", [1, 2, 3, 5, 6])
def test_status_reopens_a_replaced_job_record(
    drive: Path, monkeypatch: pytest.MonkeyPatch, updates: int,
) -> None:
    """Publish between the path lookup and open, as a concurrent worker can."""
    job = state.local() / "job.json"
    state.save_json(job.name, {"revision": "current", "state": "complete", "verified_files": 0})
    lookup = Path.lstat
    lookups = 0

    def publish(path: Path) -> os.stat_result:
        nonlocal lookups
        info = lookup(path)
        if path == job:
            lookups += 1
            if lookups <= updates:
                state.save_json(job.name, {"revision": "current", "state": "complete", "verified_files": lookups})
        return info

    monkeypatch.setattr(Path, "lstat", publish)
    if updates < 6:
        assert jobs.status("current") == {"state": "complete", "verified_files": updates}
        assert lookups == updates + 1
    else:
        with pytest.raises(codec.ArchiveError, match="unreadable"):
            jobs.status("current")
        assert lookups == 6


def test_status_never_reads_a_linked_replacement(drive: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = state.local() / "job.json"
    state.save_json(job.name, {"revision": "current", "state": "complete"})
    outside = drive / "unrelated.json"
    outside.write_text('{"revision":"current","state":"running"}')
    lookup = Path.lstat
    switched = False

    def swap(path: Path) -> os.stat_result:
        nonlocal switched
        info = lookup(path)
        if path == job and not switched:
            switched = True
            job.unlink()
            os.link(outside, job)
        return info

    monkeypatch.setattr(Path, "lstat", swap)
    with pytest.raises(codec.ArchiveError, match="unreadable"):
        jobs.status("current")
    assert switched and json.loads(outside.read_bytes())["state"] == "running"


def test_status_rejects_a_record_that_disappears_during_retry(drive: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert jobs.status("current") is None
    job = state.local() / "job.json"
    state.save_json(job.name, {"revision": "current", "state": "complete"})
    lookup = Path.lstat
    lookups = 0

    def remove(path: Path) -> os.stat_result:
        nonlocal lookups
        if path == job:
            lookups += 1
            if lookups == 2:
                job.unlink()
            info = lookup(path)
            state.save_json(job.name, {"revision": "current", "state": "error"})
            return info
        return lookup(path)

    monkeypatch.setattr(Path, "lstat", remove)
    with pytest.raises(codec.ArchiveError, match="unreadable"):
        jobs.status("current")
    assert lookups == 2


def test_direct_schedule_moves_only_results_and_manual_review_can_move_old_backups(
    drive: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = _backup()
    cold = _result("cold")
    saved = _connect(drive, monkeypatch, auto=True)
    monkeypatch.setattr(scheduler, "_after_backup", jobs.after_backup)
    monkeypatch.setattr(transfer, "_cache_snapshot", lambda *_: pytest.fail("unexpected cache"))
    job = dict(id="backup", command="db_backup", name="Scheduled backup", payload=json.dumps({"kind": "db_backup"}))
    assert asyncio.run(scheduler.run_job(job)) == ("ok", None)
    report = _wait(saved["revision"])
    assert report["state"] == "complete" and report["verified_files"] == 1
    assert old.exists() and not cold.exists()
    root = state.target(saved)
    assert len(list(root.glob("*.fva"))) == 2
    size = old.stat().st_size
    digest = hashlib.sha256(old.read_bytes()).hexdigest()
    manual = _run(saved)
    assert manual["state"] == "complete" and manual["freed_bytes"] == size
    assert not old.exists() and not (config.FORVEN_HOME / "backups/archive-cache").exists()
    receipts = [codec.verify(path, phrase=PHRASE) for path in root.glob("*.fva")]
    assert len(receipts) == 3
    assert {item.name: item.sha256 for item in receipts}[old.name] == digest


def test_unrelated_db_write_during_retire_does_not_starve_local_removal(
    drive: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = _connect(drive, monkeypatch)
    path = _result("bt_busy_db")
    size = path.stat().st_size
    source, = sources.select(saved)
    copy = transfer.send(source, saved, state.archive_key(saved))
    orig_eligible = sources.eligible

    def eligible_with_concurrent_activity(conn, items, days):
        selected = orig_eligible(conn, items, days)
        with get_db() as writer:
            writer.execute(
                "INSERT INTO activity_log(level, source, message, created_at) "
                "VALUES ('info', 'test', 'heartbeat', datetime('now'))"
            )
        return selected

    monkeypatch.setattr(sources, "eligible", eligible_with_concurrent_activity)
    assert transfer.retire_results([copy], saved) == (size, 0)
    assert not path.exists()
