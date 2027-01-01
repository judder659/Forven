"""Shared, filesystem-only archive access.

The caller supplies profile paths and key handling. Pre-migration snapshots
can run before database initialization, without importing a job or opening
the application database to discover archive policy.
"""

from __future__ import annotations

import base64
import errno
import json
import os
import secrets
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from cryptography.fernet import InvalidToken
from filelock import FileLock

from forven import result_artifacts as results
from forven.result_artifacts import (
    FileReplacedDuringOpen,
    open_result_file,
    safe_directory,
)
from forven.storage_archive.codec import ArchiveError, Receipt
from forven.util import replace_staged_file

BACKUP_STATUS = "database-backup.json"
PUBLIC = (
    "directory",
    "minimum_days",
    "backups",
    "results",
    "automatic",
    "remove_local",
)
CHANGED = "Archive settings changed. Reload Settings and check your selection again."
OFFLINE = "The archive drive is unavailable or has changed. Reconnect the original drive and test the folder."
BUSY = "An archive job is running. Wait for it to finish and refresh."
FILE_CHANGED = "A file changed during verification. Keep your originals and preview the transfer again."


def _version(info: os.stat_result) -> tuple:
    if not results._single_file(info):
        raise ArchiveError(FILE_CHANGED)
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size, info.st_mtime_ns


def file_version(path: Path) -> tuple:
    # Windows can report creation time through lstat and change time through
    # fstat after a rename. Compare handle metadata on both sides of readback
    # so we retain both timestamp checks as well as the file identity.
    if sys.platform == "win32":
        return readback_version(path)
    return _version(path.lstat())


def readback_version(path: Path) -> tuple:
    """Establish the verification baseline on a freshly opened read handle.

    SMB can return provisional client timestamps after the writer closes.
    Opening for reading refreshes them. Keep comparing the complete version
    across verification, including both timestamps.
    """
    with open(path, "rb", opener=open_result_file) as stream:
        fd = stream.fileno()
        version = _version(os.fstat(fd))
        if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
            try:
                # Ask the client to read back from the drive when supported.
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            except OSError:
                # Advisory only. Authenticated readback is still mandatory.
                pass
        return version


def sync_directory(directory: Path) -> None:
    if os.name == "posix":
        fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def direct_backups(settings: dict) -> bool:
    """Copy-only and manual archives still promise an ordinary local snapshot."""
    return all(
        settings.get(k) is True for k in ("backups", "automatic", "remove_local")
    )


@dataclass(frozen=True)
class ArchiveStore:
    home: Path
    results: Path
    decrypt: Callable[[str], str]
    is_encrypted: Callable[[object], bool]

    def local(self) -> Path:
        directory = self.home / "storage-archive"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not safe_directory(directory):
            raise ArchiveError(
                "Check the local archive settings directory and its permissions."
            )
        return directory

    def job_lock(self) -> FileLock:
        return FileLock(str(self.local() / ".job.lock"), timeout=0, thread_local=False)

    def read_json(self, name: str, default: Any = None) -> Any:
        # Retry the full path and handle checks if an atomic save races open.
        # Parse only after opening succeeds, so a bad read is never retried.
        try:
            # The transfer worker may publish several records in one burst.
            # Retry a proven replacement for at most 31 ms of total backoff.
            for attempt in range(6):
                try:
                    stream = open(self.local() / name, "rb", opener=open_result_file)
                except FileReplacedDuringOpen:
                    if attempt == 5:
                        raise
                    time.sleep(0.001 * 2**attempt)
                except PermissionError as exc:
                    # Windows can surface a rename in progress as plain EACCES
                    # from os.open, without a native sharing-violation code.
                    if (
                        sys.platform != "win32"
                        or exc.errno != errno.EACCES
                        or attempt >= 2
                    ):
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
            raise ArchiveError(
                "Local archive records are unreadable. Check disk permissions and the profile backup."
            ) from exc

    def save_json(self, name: str, value: Any) -> None:
        directory = self.local()
        pending = None
        try:
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as out:
                pending = Path(out.name)
                out.write(
                    json.dumps(value, separators=(",", ":"), allow_nan=False).encode()
                )
                out.flush()
                os.fsync(out.fileno())
            replace_staged_file(pending, directory / name)
            pending = None
            sync_directory(directory)
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)

    def current(self, revision: str | None = None) -> dict:
        state = self.read_json("settings.json", {"revision": "new"})
        if (
            not isinstance(state, dict)
            or not isinstance(state.get("revision"), str)
            or not state["revision"].strip()
            or ("directory" not in state and set(state) != {"revision"})
            or (
                "directory" in state
                and (
                    not isinstance(state["directory"], str)
                    or not state["directory"].strip()
                    or type(state.get("minimum_days")) is not int
                    or not 1 <= state["minimum_days"] <= 36500
                    or any(type(state.get(k)) is not bool for k in PUBLIC[2:])
                    or not (state.get("backups") or state.get("results"))
                    or any(
                        not isinstance(state.get(k), str)
                        for k in ("marker", "salt", "wrapped_key")
                    )
                )
            )
        ):
            raise ArchiveError(
                "The archive settings are damaged. Restore your local settings before continuing."
            )
        if revision is not None and revision != state["revision"]:
            raise ArchiveError(CHANGED)
        return state

    def backup_settings(self) -> dict:
        """Do not create an archive profile on local-only installations."""
        directory = self.home / "storage-archive"
        try:
            directory.lstat()
            if not safe_directory(directory):
                raise ArchiveError(
                    "Check the local archive settings directory and its permissions."
                )
            try:
                (directory / "settings.json").lstat()
            except FileNotFoundError:
                # Disconnect saves a new revision. If only the policy was
                # lost after a direct attempt, never infer local permission.
                (directory / BACKUP_STATUS).lstat()
                raise ArchiveError(
                    "Archive settings are missing. Restore the profile or reconnect the drive."
                )
        except FileNotFoundError:
            return {}
        except OSError:
            raise ArchiveError(
                "Check the local archive settings and profile permissions."
            ) from None
        settings = self.current()
        if settings["revision"] == "new":
            raise ArchiveError(CHANGED)
        return settings

    def archive_key(self, state: dict) -> bytes:
        try:
            if not self.is_encrypted(state["wrapped_key"]):
                raise ValueError
            bundle = base64.b64decode(self.decrypt(state["wrapped_key"]), validate=True)
            # The passphrase must still derive this key when the local profile
            # is gone. Never use a separately edited or damaged KDF salt.
            if len(bundle) != 48 or not secrets.compare_digest(
                bundle[:16].hex(), state["salt"]
            ):
                raise ValueError
            return bundle[16:]
        except (InvalidToken, KeyError, ValueError, RuntimeError, OSError) as exc:
            raise ArchiveError(
                "Cannot unlock the archive. Restore the profile encryption key or use your recovery passphrase offline."
            ) from exc

    def base(self, directory: str) -> Path:
        # Map a network drive in the operating system first. Never send SMB
        # credentials to a UNC path supplied by a browser.
        text = directory.strip()
        if (
            not text
            or len(text) > 2048
            or any(ord(char) < 32 for char in text)
            or text.startswith(("//", "\\\\"))
            or "://" in text
        ):
            raise ArchiveError(
                "Enter an existing folder on a mounted or mapped drive. URLs and UNC paths are unsupported."
            )
        folder = Path(text)
        if not folder.is_absolute() or ".." in folder.parts or folder == folder.parent:
            raise ArchiveError(
                "Choose an absolute path to a dedicated folder on a mounted drive."
            )
        if os.name == "nt" and any(
            ":" in part or part.endswith((" ", ".")) for part in folder.parts[1:]
        ):
            raise ArchiveError("Use an ordinary folder on a mapped drive.")
        protected = (self.home, self.results, Path(__file__).resolve().parents[2])
        if any(folder.is_relative_to(item.absolute()) for item in protected):
            raise ArchiveError(
                "Choose a folder outside the active Forven installation, profile and results."
            )
        if not safe_directory(folder):
            raise ArchiveError(
                "The folder is missing or linked. Mount the drive and select an existing, direct folder."
            )
        return folder

    def same_volume(self, folder: Path) -> bool:
        device = folder.stat().st_dev
        # A nested mount can differ from the device holding the profile.
        home = self.home
        roots = (
            home,
            home / "backups",
            home / "backups/database",
            home / "backups/archive-cache",
            home / "data/results",
            self.results,
        )
        return any(path.exists() and path.stat().st_dev == device for path in roots)

    def target(self, state: dict) -> Path:
        """The marker, not just available space or a matching path, identifies this share."""
        base = self.base(state["directory"])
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
            if state["remove_local"] and self.same_volume(root):
                raise ArchiveError(
                    "Choose a separate drive before freeing local space."
                )
        except OSError as exc:
            raise ArchiveError(OFFLINE) from exc
        return root

    def record_receipt(self, path: Path, receipt: Receipt) -> None:
        # Store the recovery index only in the private local profile. No result
        # names, strategy identifiers or profile paths in clear text on the share.
        index = self.local() / "catalog.jsonl"
        if not os.path.lexists(index):
            index.touch(mode=0o600, exist_ok=False)
        entry = {
            "archive": path.parent.name,
            "file": path.name,
            "original": receipt.name,
            "bytes": receipt.size,
            "sha256": receipt.sha256,
        }
        with open(index, "ab", opener=results.open_result_file) as out:
            out.write(json.dumps(entry).encode() + b"\n")
            out.flush()
            os.fsync(out.fileno())
