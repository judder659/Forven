"""One verified database snapshot sent directly to the configured archive."""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import Future
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from filelock import Timeout

from forven.storage_archive import MAX_UPGRADE_BACKUP_SECONDS, codec, snapshot, store
from forven.storage_archive.codec import ArchiveError

log = logging.getLogger(__name__)
_STATUS = store.BACKUP_STATUS
# Leave time for cleanup before the scheduler's 600s timeout.
_TIMEOUT = 540.0
_FAILED = "Remote database backup failed. Check the archive connection, free space and permissions."


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _backup_timeout(reason: str, source: Path) -> float:
    """Allow verification of large pre-upgrade archives outside the scheduled job budget."""
    if reason != "pre-migration":
        return _TIMEOUT
    try:
        size = source.lstat().st_size
    except OSError:
        # The snapshot reader will report a missing or unreadable source.
        return _TIMEOUT
    # The reader checks the full database, then the archive is read back.
    # Budget nine minutes per 3 GiB, retaining a hard upper bound on startup.
    return min(MAX_UPGRADE_BACKUP_SECONDS, _TIMEOUT * max(1.0, size / (3 * 1024**3)))


def status(profile: store.ArchiveStore, settings: dict) -> dict | None:
    """No mount access on a settings read. Retain the last good receipt on failure."""
    if not store.direct_backups(settings):
        return None
    saved = profile.read_json(_STATUS, {})
    if not isinstance(saved, dict) or saved.get("revision") != settings["revision"]:
        return None
    report = {
        k: saved.get(k)
        for k in (
            "state",
            "reason",
            "started_at",
            "finished_at",
            "message",
            "verified_at",
            "file",
            "bytes",
            "stored_bytes",
        )
    }
    if report["state"] == "running":
        try:
            with profile.job_lock():
                if saved == profile.read_json(_STATUS):
                    report.update(
                        state="error",
                        message="The backup was interrupted. Check the archive and retry.",
                    )
        except Timeout:
            pass
    return report


def _send(
    profile: store.ArchiveStore,
    source: Path,
    name: str,
    settings: dict,
    reserve: int,
    deadline: float,
) -> tuple[Path, codec.Receipt, int]:
    snapshot.check_time(deadline)
    key = profile.archive_key(settings)
    root = profile.target(settings)
    snapshot.check_time(deadline)
    pending = root / f".pending-{uuid4().hex}"
    target = root / f"{Path(name).stem}-{uuid4().hex}.fva"
    created = None
    try:
        # Only ciphertext reaches the share. Do not open a SQLite connection
        # there or write a plaintext snapshot, even temporarily.
        with pending.open("xb") as out:
            created = os.fstat(out.fileno())
            with snapshot.stream(source, reserve, deadline) as (size, blocks):
                receipt = codec.seal_blocks(
                    name, size, blocks, out, key, bytes.fromhex(settings["salt"])
                )
        # The SQLite read transaction has ended. Verify every decrypted block
        # and the full digest before a file can appear as a recovery point.
        snapshot.check_time(deadline)
        before = store.readback_version(pending)
        if (
            not os.path.samestat(created, pending.lstat())
            or codec.verify(pending, key=key) != receipt
            or profile.target(settings) != root
            or store.file_version(pending) != before
            or os.path.lexists(target)
        ):
            raise ArchiveError(store.FILE_CHANGED)
        current = profile.current(settings["revision"])
        if current != settings or profile.archive_key(current) != key:
            raise ArchiveError(store.CHANGED)
        snapshot.check_time(deadline)
        pending.rename(target)
        created = None
        store.sync_directory(root)
        after = store.file_version(target)
        if after[:2] != before[:2] or after[3:] != before[3:]:
            raise ArchiveError(store.FILE_CHANGED)
        snapshot.check_time(deadline)
        profile.record_receipt(target, receipt)
        return target, receipt, after[3]
    finally:
        # Never remove a pre-existing file or a replacement on another mount.
        if created is not None:
            try:
                current = pending.lstat()
                if current.st_nlink == 1 and os.path.samestat(created, current):
                    pending.unlink()
            except OSError:
                log.warning(
                    "An incomplete encrypted transfer may remain on the archive drive."
                )


def create(
    profile: store.ArchiveStore,
    source: Path,
    name: str,
    reason: str,
    settings: dict,
    reserve: int,
) -> Path:
    """Fail closed. A remote failure never starts local pruning or a local copy."""
    deadline = time.monotonic() + _backup_timeout(reason, source)
    lock = profile.job_lock()
    result: Future[tuple[Path, codec.Receipt, int]] = Future()

    def send() -> None:
        try:
            result.set_result(_send(profile, source, name, settings, reserve, deadline))
        except BaseException as exc:
            result.set_exception(exc)

    try:
        lock.acquire()
    except Timeout:
        raise ArchiveError(store.BUSY) from None
    except OSError:
        raise ArchiveError(_FAILED) from None

    started = False
    try:
        if profile.current(settings["revision"]) != settings:
            raise ArchiveError(store.CHANGED)
        report = status(profile, settings) or {}
        report.update(
            revision=settings["revision"],
            state="running",
            reason=reason,
            started_at=_now(),
            finished_at=None,
            message="Writing and verifying the encrypted backup.",
        )
        profile.save_json(_STATUS, report)
        try:
            # A network filesystem can block even on stat() or fsync(). Bound
            # startup as well as the WAL reader. Only this caller reports success.
            threading.Thread(
                target=send, name="forven-direct-archive", daemon=True
            ).start()
            started = True
            target, receipt, stored = result.result(
                timeout=max(0.0, deadline - time.monotonic())
            )
            snapshot.check_time(deadline)
        except Exception as exc:
            message = str(exc) if isinstance(exc, ArchiveError) else _FAILED
            if isinstance(exc, TimeoutError):
                message = snapshot._TIMEOUT
            report.update(state="error", message=message, finished_at=_now())
            profile.save_json(_STATUS, report)
            raise ArchiveError(message) from None
        now = _now()
        report.update(
            state="verified",
            message="Encrypted database backup verified on the archive drive.",
            verified_at=now,
            finished_at=now,
            file=target.name,
            bytes=receipt.size,
            stored_bytes=stored,
        )
        profile.save_json(_STATUS, report)
        return target
    except OSError:
        raise ArchiveError(_FAILED) from None
    finally:
        # Keep the cross-process lease until any delayed I/O has actually
        # unwound. FileLock has thread_local=False for this handoff.
        if started:
            result.add_done_callback(lambda _: lock.release())
        else:
            lock.release()
