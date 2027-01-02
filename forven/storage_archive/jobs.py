"""An isolated, single-flight archive worker shared by the scheduler and API."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from uuid import uuid4

from filelock import FileLock, Timeout

from forven import config
from forven.result_artifacts import MAX_MOVES
from forven.storage_archive import sources, state, store, transfer, usage
from forven.storage_archive.codec import ArchiveError
from forven.storage_archive.store import BUSY

log = logging.getLogger(__name__)
PREVIEW_CHANGED = "The preview has changed or expired. Run a new preview before transferring files."
STOPPED = "The transfer stopped. Check the archive connection and free space, then preview again."


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _lock() -> FileLock:
    return state.profile().job_lock()


def _save(job: dict) -> None:
    state.save_json("job.json", job)


def status(revision: str) -> dict | None:
    job = state.read_json("job.json")
    if not job or job.get("revision") != revision:
        return None
    if job["state"] == "running":
        try:
            with _lock():
                # The previous worker may have published its receipt while
                # this request was acquiring the lock.
                job = state.read_json("job.json")
                if not job or job.get("revision") != revision:
                    return None
                if job["state"] == "running":
                    job.update(state="error", message="Last job interrupted. Preview again to resume.",
                               finished_at=_now())
                    _save(job)
        except Timeout:
            pass
    return {k: v for k, v in job.items() if k != "revision"}


def _transfer(settings: dict, job: dict, items: list[sources.Source], key: bytes) -> None:
    copies: list[transfer.Verified] = []

    def finish_batch() -> None:
        freed, skipped = transfer.retire_results(copies, settings)
        job["freed_bytes"] += freed
        job["skipped_files"] += skipped
        copies.clear()
        _save(job)

    last = time.monotonic()
    for item in items:
        if not item.unchanged():
            job["skipped_files"] += 1
            continue
        copy = transfer.send(item, settings, key)
        job["verified_files"] += 1
        job["verified_bytes"] += item.file.size
        if settings["remove_local"]:
            if item.backup:
                freed = transfer.retire_snapshot(copy, settings, key)
                job["freed_bytes"] += freed or 0
                job["skipped_files"] += int(freed is None)
            else:
                copies.append(copy)
        if len(copies) >= MAX_MOVES:
            finish_batch()
        if time.monotonic() - last >= 1:
            _save(job)
            last = time.monotonic()
    if copies:
        finish_batch()


def _worker(
    settings: dict, job: dict, lock: FileLock, preview_id: str | None, automatic: bool = False,
) -> None:
    try:
        key = state.archive_key(settings)
        state.target(settings)
        # With direct snapshots the scheduled job already verified its file.
        # Leave pre-existing local backups for explicit operator preview.
        results_only = automatic and store.direct_backups(settings)
        items = sources.select(dict(settings, backups=False) if results_only else settings)
        state.current(settings["revision"])
        if preview_id is not None:
            plan = state.read_json("preview.json", {})
            if (plan.get("id") != preview_id or plan.get("revision") != settings["revision"]
                    or plan.get("expires", 0) < time.time()):
                raise ArchiveError(PREVIEW_CHANGED)
            allowed = set(plan["files"])
            items = [s for s in items if s.fingerprint in allowed]
            job["skipped_files"] = len(allowed) - len(items)
        job.update(total_files=len(items), total_bytes=sum(s.file.size for s in items))
        if job["kind"] == "preview":
            state.save_json("preview.json", {
                "revision": settings["revision"], "id": job["id"], "expires": time.time() + 1800,
                "files": [s.fingerprint for s in items],
            })
            job["message"] = "Preview valid for 30 minutes. No files were changed."
        else:
            job["message"] = "Encrypting files and checking each copy."
            _save(job)
            _transfer(settings, job, items, key)
            job["message"] = (
                "Some files changed or became active. Local originals were kept. Preview again."
                if job["skipped_files"] else "Verification complete." if items else "No eligible files."
            )
        job["state"] = "complete"
    except Exception as exc:
        # Never put raw exceptions, paths, tokens or provider messages into logs.
        job.update(state="error", message=str(exc) if isinstance(exc, ArchiveError) else STOPPED)
        log.warning("Storage archive job stopped (%s). See Settings > Data.", type(exc).__name__)
    finally:
        try:
            job["finished_at"] = _now()
            _save(job)
            if job["kind"] == "transfer":
                usage.status(refresh=True)
        except (OSError, ArchiveError):
            log.warning("Failed to save archive progress. Check the local profile.")
        finally:
            lock.release()


def start(revision: str, *, preview_id: str | None = None, automatic: bool = False) -> dict:
    lock = _lock()
    try:
        lock.acquire()
    except Timeout as exc:
        raise ArchiveError(BUSY) from exc
    try:
        settings = state.current(revision)
        if not settings.get("directory") or (automatic and not settings.get("automatic")):
            raise ArchiveError(state.CHANGED)
        if preview_id is not None:
            previous = state.read_json("job.json", {})
            if (previous.get("revision") != revision or previous.get("id") != preview_id
                    or previous.get("kind") != "preview" or previous.get("state") != "complete"
                    or not previous.get("total_files")):
                raise ArchiveError(PREVIEW_CHANGED)
        job = dict(
            revision=revision, id=uuid4().hex, kind="transfer" if automatic or preview_id is not None else "preview",
            state="running", total_files=0, total_bytes=0, verified_files=0, verified_bytes=0, freed_bytes=0,
            skipped_files=0, message="Checking eligible files.", finished_at=None,
        )
        _save(job)
        initial = {k: v for k, v in job.items() if k != "revision"}
        threading.Thread(target=_worker, args=(settings, job, lock, preview_id, automatic),
                         name="forven-storage-archive", daemon=True).start()
        return initial
    except BaseException:
        lock.release()
        raise


def after_backup() -> None:
    """An optional archive pass is separate from the verified database backup."""
    try:
        if not (config.FORVEN_HOME / "storage-archive/settings.json").is_file():
            return
        settings = state.current()
        if store.direct_backups(settings) and not settings["results"]:
            return
        if settings.get("automatic") is True:
            start(settings["revision"], automatic=True)
    except Exception as exc:
        log.warning("Archive dispatch deferred (%s). Backup completed. See Settings > Data.", type(exc).__name__)
