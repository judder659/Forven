"""Local control state for a removable archive. Never create a missing mount path."""
from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import secrets
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator
from uuid import uuid4

from cryptography.fernet import InvalidToken
from filelock import FileLock, Timeout

from forven import config
from forven.result_artifacts import FileReplacedDuringOpen, open_result_file, safe_directory
from forven.secret_storage import decrypt_secret, encrypt_secret, is_encrypted_secret
from forven.storage_archive.codec import ArchiveError, derive_key
from forven.util import replace_staged_file

PUBLIC = ("directory", "minimum_days", "backups", "results", "automatic", "remove_local")
CHANGED = "Archive settings changed. Reload Settings and check your selection again."
OFFLINE = "The archive drive is unavailable or has changed. Reconnect the original drive and test the folder."
RETEST = "Test the selected folder again before saving these settings."


def local() -> Path:
    directory = config.FORVEN_HOME / "storage-archive"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not safe_directory(directory):
        raise ArchiveError("Check the local archive settings directory and its permissions.")
    return directory


@contextmanager
def settings_lock() -> Iterator[None]:
    try:
        with FileLock(str(local() / ".settings.lock"), timeout=2):
            yield
    except Timeout as exc:
        raise ArchiveError("Storage settings are in use. Refresh and retry shortly.") from exc


def read_json(name: str, default: Any = None) -> Any:
    # Retry the full path and handle checks if an atomic save races open.
    # Parse only after opening succeeds, so a bad read is never retried.
    try:
        for attempt in range(3):
            try:
                stream = open(local() / name, "rb", opener=open_result_file)
            except FileReplacedDuringOpen:
                if attempt == 2:
                    raise
            except PermissionError as exc:
                # Windows can surface a rename in progress as plain EACCES
                # from os.open, without a native sharing-violation code.
                if sys.platform != "win32" or exc.errno != errno.EACCES or attempt == 2:
                    raise
                time.sleep(0.01 * 2**attempt)
            except FileNotFoundError:
                if attempt:
                    raise  # The record disappeared after a verified replacement.
                return default
            else:
                with stream:
                    return json.load(stream)
    except (OSError, ValueError) as exc:
        raise ArchiveError("Local archive records are unreadable. Check disk permissions and the profile backup.") from exc


def save_json(name: str, value: Any) -> None:
    directory = local()
    pending = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as out:
            pending = Path(out.name)
            out.write(json.dumps(value, separators=(",", ":"), allow_nan=False).encode())
            out.flush()
            os.fsync(out.fileno())
        replace_staged_file(pending, directory / name)
        pending = None
        sync_directory(directory)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def sync_directory(directory: Path) -> None:
    if os.name == "posix":
        fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def current(revision: str | None = None) -> dict:
    state = read_json("settings.json", {"revision": "new"})
    if (
        not isinstance(state, dict) or not isinstance(state.get("revision"), str)
        or ("directory" in state and (
            not isinstance(state["directory"], str) or type(state.get("minimum_days")) is not int
            or not 1 <= state["minimum_days"] <= 36500
            or any(type(state.get(k)) is not bool for k in PUBLIC[2:])
            or not (state.get("backups") or state.get("results"))
            or any(not isinstance(state.get(k), str) for k in ("marker", "salt", "wrapped_key"))
        ))
    ):
        raise ArchiveError("The archive settings are damaged. Restore your local settings before continuing.")
    if revision is not None and revision != state["revision"]:
        raise ArchiveError(CHANGED)
    return state


def public(state: dict) -> dict | None:
    return {k: state[k] for k in PUBLIC} if "directory" in state else None


def archive_key(state: dict) -> bytes:
    try:
        if not is_encrypted_secret(state["wrapped_key"]):
            raise ValueError
        bundle = base64.b64decode(decrypt_secret(state["wrapped_key"]), validate=True)
        # The passphrase must still derive this key when the local profile
        # is gone. Never use a separately edited or damaged KDF salt.
        if len(bundle) != 48 or not secrets.compare_digest(bundle[:16].hex(), state["salt"]):
            raise ValueError
        return bundle[16:]
    except (InvalidToken, KeyError, ValueError, RuntimeError, OSError) as exc:
        raise ArchiveError(
            "Cannot unlock the archive. Restore the profile encryption key or use your recovery passphrase offline."
        ) from exc


def _base(directory: str) -> Path:
    # Map a network drive in the operating system first. Never send SMB
    # credentials to a UNC path supplied by a browser.
    text = directory.strip()
    if (
        not text or len(text) > 2048 or any(ord(char) < 32 for char in text)
        or text.startswith(("//", "\\\\")) or "://" in text
    ):
        raise ArchiveError("Enter an existing folder on a mounted or mapped drive. URLs and UNC paths are unsupported.")
    folder = Path(text)
    if not folder.is_absolute() or ".." in folder.parts or folder == folder.parent:
        raise ArchiveError("Choose an absolute path to a dedicated folder on a mounted drive.")
    if os.name == "nt" and any(":" in part or part.endswith((" ", ".")) for part in folder.parts[1:]):
        raise ArchiveError("Use an ordinary folder on a mapped drive.")
    protected = (config.FORVEN_HOME, config.repo_results_dir(), Path(__file__).resolve().parents[2])
    if any(folder.is_relative_to(item.absolute()) for item in protected):
        raise ArchiveError("Choose a folder outside the active Forven installation, profile and results.")
    if not safe_directory(folder):
        raise ArchiveError("The folder is missing or linked. Mount the drive and select an existing, direct folder.")
    return folder


def _same_volume(folder: Path) -> bool:
    device = folder.stat().st_dev
    # A nested mount can differ from the device holding the profile.
    home = config.FORVEN_HOME
    roots = (home, home / "backups", home / "backups/database", home / "backups/archive-cache",
             home / "data/results", config.repo_results_dir())
    return any(path.exists() and path.stat().st_dev == device for path in roots)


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
    folder = _base(directory)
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
        "free_bytes": shutil.disk_usage(folder).free, "same_volume": _same_volume(folder),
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


def target(state: dict) -> Path:
    """The marker, not just available space or a matching path, identifies this share."""
    base = _base(state["directory"])
    token = state.get("marker", "")
    if len(token) != 64 or not all(c in "0123456789abcdef" for c in token):
        raise ArchiveError(OFFLINE)
    root = base / f"Forven-{token[:12]}"
    if not safe_directory(root):
        raise ArchiveError(OFFLINE)
    try:
        with open(root / ".forven-archive", "rb", opener=open_result_file) as f:
            if not secrets.compare_digest(f.read(65), token.encode()):
                raise ArchiveError(OFFLINE)
        if state["remove_local"] and _same_volume(root):
            raise ArchiveError("Choose a separate drive before freeing local space.")
    except OSError as exc:
        raise ArchiveError(OFFLINE) from exc
    return root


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
    base = _base(settings["directory"])
    change = old.get("directory") != str(base)
    expand = settings["remove_local"] and (
        not old.get("remove_local") or any(settings[k] and not old.get(k) for k in ("backups", "results"))
        or settings["minimum_days"] < old.get("minimum_days", 1)
    )
    if change or expand:
        _require_test(base, revision, ticket)
    if settings["remove_local"] and _same_volume(base):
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
