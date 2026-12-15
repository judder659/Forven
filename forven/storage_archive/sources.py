"""Select stable, local sources. A preview contains fingerprints, never input paths."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from forven import config, result_artifacts as results
from forven.backups import _is_managed_backup
from forven.db import get_db_best_effort
from forven.maintenance import _resolve_results_dir
from forven.storage_archive.codec import ArchiveError


@dataclass(frozen=True)
class Source:
    path: Path
    file: results._File
    backup: bool

    @property
    def fingerprint(self) -> str:
        data = [self.backup, self.file.name, self.file.identity, self.file.size, self.file.mtime]
        return hashlib.sha256(json.dumps(data).encode()).hexdigest()

    @property
    def archive_name(self) -> str:
        # Only the time of a scheduled snapshot and an opaque identity are
        # visible on the drive. The original result name is encrypted.
        prefix = self.path.stem if self.backup else "result"
        return f"{prefix}-{self.fingerprint}.fva"

    def unchanged(self) -> bool:
        try:
            if not results.safe_directory(self.path.parent) or not self.file.unchanged(self.path):
                return False
            info = self.path.lstat()
            if info.st_size != self.file.size or info.st_mtime != self.file.mtime:
                return False
            return not self.backup or not any(
                os.path.lexists(str(self.path) + suffix) for suffix in ("-wal", "-journal", "-shm")
            )
        except OSError:
            return False

    def validate_snapshot(self) -> None:
        # Read only a completed local standalone file, never a live database
        # or an SQLite file on the archive mount.
        if not self.backup:
            return
        try:
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
                conn.execute("PRAGMA trusted_schema=OFF")
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                if {"schema_version", "strategies", "trades"} <= tables and (
                    conn.execute("PRAGMA quick_check(1)").fetchall() == [("ok",)]
                ):
                    return
        except sqlite3.Error:
            pass
        raise ArchiveError("A scheduled snapshot failed its SQLite check. Keep the original and inspect the backup.")


def _safe_root(directory: Path) -> bool:
    if not os.path.lexists(directory):
        return False
    if not results.safe_directory(directory):
        raise ArchiveError("A local source folder is linked or unavailable. Check the backup and results folders.")
    return True


def scheduled() -> list[Source]:
    directory = config.FORVEN_HOME / "backups/database"
    if not _safe_root(directory):
        return []
    selected = []
    for path in directory.iterdir():
        if not _is_managed_backup(path.name, "scheduled"):
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not results._single_file(info):
            continue
        file = results._File(path.name, "", info.st_size, info.st_mtime,
                             (info.st_dev, info.st_ino, info.st_ctime_ns))
        source = Source(path, file, True)
        if source.unchanged():
            selected.append(source)
    return sorted(selected, key=lambda source: source.path.name, reverse=True)


def eligible(conn: sqlite3.Connection, items: list[Source], days: int) -> list[Source]:
    cutoff = time.time() - days * 86400
    owners = results._ownership(conn, {s.file.key for s in items}, created_before=cutoff)
    return [s for s in items if owners.get(s.file.key) in {"archive", "trash"} and s.file.mtime <= cutoff]


def select(settings: dict) -> list[Source]:
    selected = scheduled() if settings["backups"] else []
    if settings["results"]:
        directory = _resolve_results_dir()
        days = settings["minimum_days"]
        if _safe_root(directory):
            files, _, _ = results._inventory(directory, days * 86400)
            if files:
                items = [Source(directory / file.name, file, False) for file in files]
                with get_db_best_effort() as conn:
                    selected.extend(eligible(conn, items, days))
    return selected
