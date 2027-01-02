"""Connecting storage must not select or recreate a missing share silently."""
import json
from pathlib import Path

import pytest

from forven import config
from forven.storage_archive import state, store
from forven.storage_archive.codec import ArchiveError

PHRASE = "a private test recovery phrase"


def _settings(folder: Path) -> dict:
    return dict(directory=str(folder), backups=True, results=True, automatic=False, remove_local=False, minimum_days=90)


def _connect(folder: Path) -> dict:
    ticket = state.probe(str(folder))
    state.configure("new", _settings(folder), ticket=ticket["ticket"], passphrase=PHRASE)
    return state.current()


@pytest.fixture
def drive(tmp_path: Path, forven_db: Path) -> Path:
    folder = tmp_path / "private drive"
    folder.mkdir()
    return folder


def test_test_only_creates_a_probe_and_no_persistent_connection(drive: Path) -> None:
    probe = state.probe(str(drive))
    assert probe["directory"] == str(drive)
    assert probe["free_bytes"] > 0 and probe["same_volume"] is True
    assert list(drive.iterdir()) == []
    assert state.public(state.current()) is None
    assert probe["ticket"] not in (state.local() / "test.json").read_text()


@pytest.mark.parametrize("name", ["", "relative", "../away", "//server/share", r"\\host\share", "smb://server/a"])
def test_rejects_ambiguous_or_unmounted_locations_before_probe(drive: Path, name: str) -> None:
    with pytest.raises(ArchiveError):
        state.probe(name)
    assert list(drive.iterdir()) == []


def test_operating_trees_links_and_missing_folders_are_never_made_into_targets(drive: Path) -> None:
    alias = drive.parent / "linked"
    alias.symlink_to(drive, target_is_directory=True)
    for folder in (drive / "new", config.FORVEN_HOME, config.FORVEN_HOME / "workspace", alias):
        with pytest.raises(ArchiveError):
            state.probe(str(folder))
    assert list(drive.iterdir()) == []


def test_ticket_cannot_choose_another_drive_or_survive_an_expired_test(
    drive: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = drive.parent / "other"
    other.mkdir()
    ticket = state.probe(str(drive))["ticket"]
    with pytest.raises(ArchiveError, match="Test"):
        state.configure("new", _settings(other), ticket=ticket, passphrase=PHRASE)
    future = state.time.time() + 601
    monkeypatch.setattr(state.time, "time", lambda: future)
    with pytest.raises(ArchiveError, match="Test"):
        state.configure("new", _settings(drive), ticket=ticket, passphrase=PHRASE)
    assert not list(other.iterdir()) and not list(drive.iterdir())


def test_drive_path_replacement_cannot_replay_test_or_create_shadow_directories(drive: Path) -> None:
    ticket = state.probe(str(drive))["ticket"]
    drive.rename(drive.with_name("original"))
    drive.mkdir()
    with pytest.raises(ArchiveError, match="Test"):
        state.configure("new", _settings(drive), ticket=ticket, passphrase=PHRASE)
    assert not list(drive.iterdir())


def test_archiving_same_disk_is_copy_only(drive: Path) -> None:
    ticket = state.probe(str(drive))["ticket"]
    with pytest.raises(ArchiveError, match="separate"):
        state.configure("new", {**_settings(drive), "remove_local": True}, ticket=ticket, passphrase=PHRASE)
    assert not list(drive.iterdir())


def test_local_key_cannot_authorize_a_copy_with_an_unrecoverable_salt(drive: Path) -> None:
    saved = _connect(drive)
    with pytest.raises(ArchiveError, match="unlock"):
        state.archive_key({**saved, "salt": "00" * 16})
    with pytest.raises(ArchiveError, match="unlock"):
        state.archive_key({**saved, "wrapped_key": state.decrypt_secret(saved["wrapped_key"])})


def test_public_read_has_no_unlock_material_and_offline_disconnect_preserves_files(drive: Path) -> None:
    saved = _connect(drive)
    public = state.public(saved)
    assert public == _settings(drive)
    assert PHRASE not in (state.local() / "settings.json").read_text()
    assert "wrapped_key" not in json.dumps(public) and "salt" not in json.dumps(public)
    assert len(state.archive_key(saved)) == 32
    root = state.target(saved)
    sentinel = root / "keep"
    sentinel.write_text("unchanged")
    offline = drive.with_name("unmounted")
    drive.rename(offline)
    drive.mkdir()
    with pytest.raises(ArchiveError):
        state.target(saved)
    with pytest.raises(ArchiveError):
        state.probe(str(drive))
    state.disconnect(saved["revision"])
    assert not list(drive.iterdir()) and (offline / root.name / sentinel.name).read_text() == "unchanged"
    assert state.public(state.current()) is None
    assert saved["wrapped_key"] not in (state.local() / "settings.json").read_text()


def test_revision_and_expanded_removal_require_a_fresh_test(
    drive: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store.ArchiveStore, "same_volume", lambda *_: False)
    original = _connect(drive)
    changes = dict(_settings(drive), minimum_days=70)
    state.configure(original["revision"], changes, ticket=None, passphrase=None)
    updated = state.current()
    assert state.target(updated) == state.target(original)
    assert updated["revision"] != original["revision"] and state.archive_key(updated) == state.archive_key(original)
    with pytest.raises(ArchiveError, match="changed"):
        state.disconnect(original["revision"])
    moves = dict(changes, remove_local=True)
    with pytest.raises(ArchiveError, match="Test"):
        state.configure(updated["revision"], moves, ticket=None, passphrase=None)
    ticket = state.probe(str(drive))["ticket"]
    state.configure(updated["revision"], moves, ticket=ticket, passphrase=None)
    with pytest.raises(ArchiveError, match="Test"):
        state.configure(state.current()["revision"], dict(moves, minimum_days=30), ticket=ticket, passphrase=None)


@pytest.mark.parametrize("name,value", [("minimum_days", 0), ("minimum_days", True), ("minimum_days", 36501),
                                        ("remove_local", "false"), ("results", 1), ("automatic", None)])
def test_invalid_switches_or_age_are_rejected(drive: Path, name: str, value: object) -> None:
    with pytest.raises(ArchiveError, match="switches"):
        state.configure("new", {**_settings(drive), name: value}, ticket=None, passphrase=PHRASE)
    assert not list(drive.iterdir())


@pytest.mark.parametrize(("winerror", "attempts"), [(5, 6), (32, 6), (None, 1)])
def test_denied_settings_replace_preserves_old_record_and_cleans_temp(
    drive: Path, monkeypatch: pytest.MonkeyPatch, winerror: int | None, attempts: int,
) -> None:
    from types import SimpleNamespace

    from forven import util

    state.save_json("job.json", {"id": "old"})
    folder = state.local()
    prior = set(folder.iterdir())
    waits: list[float] = []
    calls = 0

    def denied(source: Path, destination: Path) -> None:
        nonlocal calls
        calls += 1
        assert destination == folder / "job.json"
        assert source.is_file() and state.read_json("job.json") == {"id": "old"}
        error = PermissionError("unavailable")
        error.winerror = winerror
        raise error

    monkeypatch.setattr(util, "time", SimpleNamespace(sleep=waits.append))
    monkeypatch.setattr(state.os, "replace", denied)
    with pytest.raises(PermissionError):
        state.save_json("job.json", {"id": "new"})
    assert calls == attempts and len(waits) == attempts - 1
    assert sum(waits) < .5
    assert set(folder.iterdir()) == prior
    assert state.read_json("job.json") == {"id": "old"}
