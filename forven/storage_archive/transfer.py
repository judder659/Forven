"""Verified transfers. Hold neither SQLite nor scheduler locks over drive I/O."""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from filelock import FileLock

from forven import config
from forven import result_artifacts as results
from forven.backups import MIN_FREE_SPACE_RESERVE_BYTES, _is_managed_backup
from forven.db import get_db_best_effort
from forven.storage_archive import codec, sources, state, store
from forven.storage_archive.codec import ArchiveError, Receipt
from forven.storage_archive.sources import Source
from forven.storage_archive.store import FILE_CHANGED as CHANGED
from forven.storage_archive.store import file_version as _version


def _digest(path: Path) -> str:
    with open(path, "rb", opener=results.open_result_file) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@dataclass(frozen=True)
class Verified:
    source: Source
    path: Path
    version: tuple
    receipt: Receipt

    def recheck(self, root: Path) -> None:
        if self.path.parent != root or _version(self.path) != self.version:
            raise ArchiveError(CHANGED)


def send(source: Source, settings: dict, key: bytes) -> Verified:
    state.current(settings["revision"])
    if not source.unchanged():
        raise ArchiveError(CHANGED)
    source.validate_snapshot()
    root = state.target(settings)
    target = root / source.archive_name
    if not os.path.lexists(target):
        # An interrupted or truncated write can never masquerade as an
        # accepted archive. An old partial is never reused or auto-purged.
        pending = root / f".pending-{uuid4().hex}"
        receipt = codec.seal(source.path, pending, key, bytes.fromhex(settings["salt"]))
        if state.target(settings) != root or os.path.lexists(target) or not source.unchanged():
            raise ArchiveError(CHANGED)
        pending.rename(target)
        store.sync_directory(root)
    else:
        receipt = Receipt(source.path.name, source.file.size, _digest(source.path))
    before = store.readback_version(target)
    if codec.verify(target, key=key) != receipt or not source.unchanged() or before != _version(target):
        raise ArchiveError(CHANGED)
    copy = Verified(source, target, before, receipt)
    state.current(settings["revision"])
    state.profile().record_receipt(copy.path, copy.receipt)
    return copy


def _cache_snapshot(copy: Verified, settings: dict, key: bytes) -> int:
    """Keep one verified local restore point and return the change in cache size."""
    directory = config.FORVEN_HOME / "backups/archive-cache"
    directory.mkdir(mode=0o700, exist_ok=True)
    if not results.safe_directory(directory):
        raise ArchiveError("Check the local backup cache folder. Local snapshots were kept.")
    target = directory / f"latest-{settings['marker'][:12]}.fva"
    original = None
    if os.path.lexists(target):
        original = _version(target)
        previous = codec.verify(target, key=key)
        if not _is_managed_backup(previous.name, "scheduled"):
            raise ArchiveError(CHANGED)
        if previous.name > copy.receipt.name or previous == copy.receipt:
            return 0
        if previous.name == copy.receipt.name:
            raise ArchiveError(CHANGED)
    size = copy.path.stat().st_size
    reserve = max(MIN_FREE_SPACE_RESERVE_BYTES, copy.receipt.size)
    if shutil.disk_usage(directory).free < reserve + size:
        raise ArchiveError("Free space for a compressed local restore point, then retry. Local snapshots were kept.")
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        stage = Path(tmp) / "copy"
        with open(copy.path, "rb", opener=results.open_result_file) as src, stage.open("xb") as out:
            remaining = size
            while remaining:
                block = src.read(min(remaining, 512 * 1024))
                if not block:
                    raise ArchiveError(CHANGED)
                out.write(block)
                remaining -= len(block)
            out.flush()
            os.fsync(out.fileno())
        if codec.verify(stage, key=key) != copy.receipt:
            raise ArchiveError(CHANGED)
        with state.settings_lock():
            state.current(settings["revision"])
            if (_version(target) if os.path.lexists(target) else None) != original:
                raise ArchiveError(CHANGED)
            os.replace(stage, target)
            store.sync_directory(directory)
    return size - (original[3] if original else 0)


def _remove_detached(paths: list[Path], copies: list[Verified]) -> int:
    """Only remove the exact local bytes verified on the other drive."""
    by_name = {c.receipt.name: c for c in copies}
    total = 0
    for path in paths:
        copy = by_name[path.name]
        info = _version(path)
        if (info[:2] != copy.source.file.identity[:2] or info[3] != copy.receipt.size
                or _digest(path) != copy.receipt.sha256 or info != _version(path)):
            raise ArchiveError("A local file changed. Check the .forven-quarantine recovery folder.")
        path.unlink()
        total += copy.receipt.size
    if paths:
        paths[0].parent.rmdir()
    return total


def retire_snapshot(copy: Verified, settings: dict, key: bytes) -> int | None:
    if not settings["remove_local"] or not copy.source.backup:
        return None
    # An operator-confirmed move of legacy files on a direct route must
    # not silently stage another database-sized file on the source volume.
    cache_growth = 0 if store.direct_backups(settings) else _cache_snapshot(copy, settings, key)
    copy.recheck(state.target(settings))
    directory = copy.source.path.parent
    with FileLock(str(directory / ".database-backup.lock"), timeout=0), state.settings_lock():
        state.current(settings["revision"])
        if not copy.source.unchanged():
            return None
        paths = results._quarantine(directory, [copy.source.file])
    return max(0, _remove_detached(paths, [copy]) - cache_growth) if paths else None


def retire_results(copies: list[Verified], settings: dict) -> tuple[int, int]:
    """Recheck all aliases, task references and pins after the slow copy."""
    if not copies or not settings["remove_local"]:
        return 0, 0
    directory = copies[0].source.path.parent
    if len(copies) > results.MAX_MOVES or any(c.source.backup or c.source.path.parent != directory for c in copies):
        raise ArchiveError(CHANGED)
    root = state.target(settings)
    for copy in copies:
        copy.recheck(root)
    paths: list[Path] = []
    with get_db_best_effort() as conn:
        watermark = results.capture_ownership_watermark(conn)
        days = settings["minimum_days"]
        cutoff = time.time() - days * 86400
        eligible = sources.eligible(conn, [c.source for c in copies], days)
        eligible_keys = {s.file.key for s in eligible}
        with state.settings_lock():
            state.current(settings["revision"])
            conn.execute("BEGIN IMMEDIATE")
            verified_keys = results.reverify_eligible_keys(
                conn, watermark, eligible_keys, created_before=cutoff,
            )
            if verified_keys:
                paths = results._quarantine(
                    directory,
                    [s.file for s in eligible if s.file.key in verified_keys and s.unchanged()],
                )
    return _remove_detached(paths, copies), len(copies) - len(paths)
