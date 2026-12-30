"""Local control state for a removable archive. Never create a missing mount path."""
from __future__ import annotations

import base64
import hashlib
import os
import secrets
import shutil
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator
from uuid import uuid4

from filelock import FileLock, Timeout

from forven import config
from forven.result_artifacts import open_result_file
from forven.secret_storage import decrypt_secret, encrypt_secret, is_encrypted_secret
from forven.storage_archive import store
from forven.storage_archive.codec import ArchiveError, derive_key

CHANGED = store.CHANGED
PUBLIC = store.PUBLIC
OFFLINE = store.OFFLINE
RETEST = "Test the selected folder again before saving these settings."


def profile() -> store.ArchiveStore:
    return store.ArchiveStore(config.FORVEN_HOME, config.repo_results_dir(), decrypt_secret, is_encrypted_secret)


def local() -> Path:
    return profile().local()


def read_json(name: str, default: Any = None) -> Any:
    return profile().read_json(name, default)


def save_json(name: str, value: Any) -> None:
    profile().save_json(name, value)


def current(revision: str | None = None) -> dict:
    return profile().current(revision)


def archive_key(state: dict) -> bytes:
    return profile().archive_key(state)


def target(state: dict) -> Path:
    return profile().target(state)


@contextmanager
def settings_lock() -> Iterator[None]:
    try:
        with FileLock(str(local() / ".settings.lock"), timeout=2):
            yield
    except Timeout as exc:
        raise ArchiveError("Storage settings are in use. Refresh and retry shortly.") from exc


def public(state: dict) -> dict | None:
    return {k: state[k] for k in PUBLIC} if "directory" in state else None


def _identity(folder: Path) -> list[int]:
    info = folder.stat()
    return [info.st_dev, info.st_ino]


def _marker(path: Path, data: bytes) -> os.stat_result:
    with path.open("xb") as target:
        target.write(data)
        target.flush()
        os.fsync(target.fileno())
        info = os.fstat(target.fileno())
    with open(path, "rb", opener=open_result_file) as source:
        if source.read(len(data) + 1) != data or not os.path.samestat(os.fstat(source.fileno()), info):
            raise ArchiveError("The drive did not return the test file intact. Check the mount and permissions.")
    return info


DriveRunner = Callable[[Callable[[], dict]], dict]


def _direct(action: Callable[[], dict]) -> dict:
    return action()


def _check_folder(directory: str, state: dict) -> dict:
    folder = profile().base(directory)
    identity = _identity(folder)
    if state.get("directory") == str(folder):
        target(state)
    path = folder / f".forven-test-{uuid4().hex}"
    info = _marker(path, os.urandom(32))
    if not os.path.samestat(info, path.lstat()):
        raise ArchiveError(OFFLINE)
    path.unlink()
    if _identity(folder) != identity:
        raise ArchiveError(OFFLINE)
    return {
        "directory": str(folder), "identity": identity,
        "free_bytes": shutil.disk_usage(folder).free, "same_volume": profile().same_volume(folder),
    }


def probe(directory: str, *, run_drive: DriveRunner = _direct) -> dict:
    state = current()
    checked = run_drive(lambda: _check_folder(directory, state))
    ticket = secrets.token_urlsafe(32)
    with settings_lock():
        current(state["revision"])
        save_json("test.json", {
            "revision": state["revision"], "directory": checked["directory"], "identity": checked["identity"],
            "expires": time.time() + 600, "digest": hashlib.sha256(ticket.encode()).hexdigest(),
        })
    return {
        "directory": checked["directory"], "ticket": ticket,
        "free_bytes": checked["free_bytes"], "same_volume": checked["same_volume"],
    }


def _require_test(folder: Path, revision: str, ticket: str | None) -> None:
    probe_result = read_json("test.json", {})
    if (
        not ticket or probe_result.get("expires", 0) < time.time()
        or probe_result.get("directory") != str(folder)
        or probe_result.get("revision") != revision or probe_result.get("identity") != _identity(folder)
        or not secrets.compare_digest(probe_result.get("digest", ""), hashlib.sha256(ticket.encode()).hexdigest())
    ):
        raise ArchiveError(RETEST)


def _prepare_settings(
    revision: str, settings: dict, *, ticket: str | None, passphrase: str | None,
) -> dict:
    old = current(revision)
    if not settings.get("backups") and not settings.get("results"):
        raise ArchiveError("Select scheduled backups, older results or both.")
    if (
        type(settings.get("minimum_days")) is not int or not 1 <= settings["minimum_days"] <= 36500
        or any(type(settings.get(k)) is not bool for k in PUBLIC[2:])
    ):
        raise ArchiveError("Check the archive switches and choose a whole number of days from 1 to 36,500.")
    base = profile().base(settings["directory"])
    change = old.get("directory") != str(base)
    expand = settings["remove_local"] and (
        not old.get("remove_local") or any(settings[k] and not old.get(k) for k in ("backups", "results"))
        or settings["minimum_days"] < old.get("minimum_days", 1)
    )
    if change or expand:
        _require_test(base, revision, ticket)
    if settings["remove_local"] and profile().same_volume(base):
        raise ArchiveError("Choose a separate drive before freeing local space.")
    new = {k: settings[k] for k in PUBLIC}
    new.update(directory=str(base), revision=uuid4().hex)
    if change:
        salt = os.urandom(16)
        key = derive_key(passphrase or "", salt)
        new.update(marker=secrets.token_hex(32), salt=salt.hex(),
                   wrapped_key=encrypt_secret(base64.b64encode(salt + key).decode("ascii")))
        if archive_key(new) != key:
            raise ArchiveError("Could not verify the local key. Check encryption settings and try again.")
        _require_test(base, revision, ticket)
        root = base / f"Forven-{new['marker'][:12]}"
        root.mkdir(mode=0o700)
        _marker(root / ".forven-archive", new["marker"].encode())
    else:
        if passphrase:
            raise ArchiveError("Disconnect before starting a new archive with another recovery passphrase.")
        new.update({k: old[k] for k in ("marker", "salt", "wrapped_key")})
        archive_key(new)
    target(new)
    return new


def configure(
    revision: str, settings: dict, *, ticket: str | None, passphrase: str | None,
    run_drive: DriveRunner = _direct,
) -> None:
    # A worker can outlive a timed-out request. It must never publish settings
    # or enable a scheduled transfer after the caller has reported failure.
    new = run_drive(lambda: _prepare_settings(revision, settings, ticket=ticket, passphrase=passphrase))
    with settings_lock():
        current(revision)
        save_json("settings.json", new)


def disconnect(revision: str) -> None:
    # No drive access. A disconnected operator can always stop future moves.
    with settings_lock():
        current(revision)
        save_json("settings.json", {"revision": uuid4().hex})
