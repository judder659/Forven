"""Verified transfers. Hold neither SQLite nor scheduler locks over drive I/O."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from filelock import FileLock

from forven import config, result_artifacts as results
from forven.backups import MIN_FREE_SPACE_RESERVE_BYTES, _is_managed_backup
from forven.db import get_db_best_effort
from forven.storage_archive import codec, sources, state
from forven.storage_archive.codec import ArchiveError, Receipt
from forven.storage_archive.sources import Source

log = logging.getLogger(__name__)
CHANGED = "A file changed during verification. Keep your originals and preview the transfer again."


def _version(path: Path) -> tuple:
    info = path.lstat()
    if not results._single_file(info):
        raise ArchiveError(CHANGED)
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size, info.st_mtime_ns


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


def _record(copy: Verified) -> None:
    # Store the recovery index only in the private local profile. No result
    # names, strategy identifiers or profile paths in clear text on the share.
    index = state.local() / "catalog.jsonl"
    if not os.path.lexists(index):
        index.touch(mode=0o600, exist_ok=False)
    entry = {"archive": copy.path.parent.name, "file": copy.path.name, "original": copy.receipt.name,
             "bytes": copy.receipt.size, "sha256": copy.receipt.sha256}
    with open(index, "ab", opener=results.open_result_file) as out:
        out.write(json.dumps(entry).encode() + b"\n")
        out.flush()
        os.fsync(out.fileno())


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
        state.sync_directory(root)
    else:
        receipt = Receipt(source.path.name, source.file.size, _digest(source.path))
    before = _version(target)
    if codec.verify(target, key=key) != receipt or not source.unchanged() or before != _version(target):
        raise ArchiveError(CHANGED)
    copy = Verified(source, target, before, receipt)
    state.current(settings["revision"])
    _record(copy)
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
        raise ArchiveError("Not enough free space for a compressed local restore point")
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
            state.sync_directory(directory)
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
    """Free the local snapshot once its copy on the archive drive has verified.

    The local copy is removed BEFORE the compressed restore point is refreshed.
    The restore point is a convenience for when the drive is offline; the
    verified copy on the drive is the backup. Requiring room for the restore
    point first meant a full disk kept every local snapshot, which is how the
    disk filled and later snapshots were refused.
    """
    if not settings["remove_local"] or not copy.source.backup:
        return None
    copy.recheck(state.target(settings))
    directory = copy.source.path.parent
    with FileLock(str(directory / ".database-backup.lock"), timeout=0), state.settings_lock():
        state.current(settings["revision"])
        if not copy.source.unchanged():
            return None
        paths = results._quarantine(directory, [copy.source.file])
    if not paths:
        return None
    freed = _remove_detached(paths, [copy])
    try:
        cache_growth = _cache_snapshot(copy, settings, key)
    except (ArchiveError, OSError) as exc:
        # Never fail a verified transfer over the optional local restore point.
        # The previous restore point, if any, is left in place.
        reason = str(exc) if isinstance(exc, ArchiveError) else type(exc).__name__
        log.warning("Skipped refreshing the local restore point (%s). The copy on the archive drive verified.", reason)
        cache_growth = 0
    return max(0, freed - cache_growth)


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
        version = conn.execute("PRAGMA data_version").fetchone()[0]
        eligible = sources.eligible(conn, [c.source for c in copies], settings["minimum_days"])
        with state.settings_lock():
            state.current(settings["revision"])
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("PRAGMA data_version").fetchone()[0] == version:
                paths = results._quarantine(directory, [s.file for s in eligible if s.unchanged()])
    return _remove_detached(paths, copies), len(copies) - len(paths)
