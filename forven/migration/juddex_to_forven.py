"""Upgrade historical profiles, keeping SQLite sources intact for rollback."""
from __future__ import annotations

from contextlib import closing
import filecmp
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

log = logging.getLogger(__name__)

BREADCRUMB = "LEGACY_MOVED_TO_FORVEN"


# Prefer the current name if a legacy directory contains both. Publish the
# main database last so an interrupted migration can finish on the next boot.
SQLITE_NAMES = {
    "bot-memory.sqlite3": "bot-memory.sqlite3",
    "forven_lab.db": "forven_lab.db",
    "juddex_lab.db": "forven_lab.db",
    "forven.db": "forven.db",
    "juddex.db": "forven.db",
}
SIDECARS = ("-journal", "-wal", "-shm")
SQLITE_FILES = frozenset(name + suffix for name in SQLITE_NAMES for suffix in ("", *SIDECARS))


def _preferred_key_path() -> Path:
    # Match secret_storage without importing it. Its config import would run
    # the very migration we still need to validate.
    if sys.platform.startswith("win") and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "Forven" / ".forven_key"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    root = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return root / "forven" / ".forven_key"


def check_legacy_keys(source: Path, target: Path) -> None:
    """Never associate an imported database with a different profile key."""
    def read_key(path: Path) -> bytes | None:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise RuntimeError("Check the profile key locations before importing the legacy home.")
        return path.read_bytes().strip() if path.is_file() else None

    keys = {read_key(source / ".forven_key"), read_key(source / ".juddex_key"), read_key(target / ".forven_key")}
    if keys == {None}:
        return
    configured = os.environ.get("FORVEN_ENCRYPTION_KEY", "").strip()
    keys.add(configured.encode() if configured else read_key(_preferred_key_path()))
    keys.discard(None)
    if not all(keys) or len(keys) > 1:
        raise RuntimeError("The profile keys differ. Restore the matching database and key together.")


def _copy_legacy_file(src: Path, dst: Path) -> None:
    """Never let a partial config or key become authoritative after a failed copy."""
    if dst.exists():
        return
    fd, name = tempfile.mkstemp(prefix=".legacy-", dir=dst.parent)
    os.close(fd)
    try:
        shutil.copy2(src, name)
        if dst.name == ".forven_key":
            os.chmod(name, 0o600)
        if not os.path.lexists(dst):
            os.replace(name, dst)
    finally:
        Path(name).unlink(missing_ok=True)


def merge_legacy_files(source: Path, target: Path, *, verify: bool = False) -> list[Path]:
    """Keep existing documents. Report anything unsafe to remove at cutover."""
    renames = {"juddex.duckdb": "forven.duckdb", ".juddex_key": ".forven_key"}
    retained: list[Path] = []

    def merge(old: Path, new: Path) -> None:
        new.mkdir(mode=0o700, parents=True, exist_ok=True)
        for src in sorted(old.iterdir()):
            if old == source and src.name in SQLITE_FILES:
                continue
            dst = new / (renames.get(src.name, src.name) if old == source else src.name)
            if src.is_symlink() or dst.is_symlink():
                retained.append(src)
            elif src.is_dir() and (not dst.exists() or dst.is_dir()):
                merge(src, dst)
            elif not src.is_file() or (dst.exists() and not dst.is_file()):
                retained.append(src)
            else:
                _copy_legacy_file(src, dst)
                if verify and not filecmp.cmp(src, dst, shallow=False):
                    retained.append(src)

    merge(source, target)
    return retained


def _restore_database(source: Path, target: Path, *, stopped: bool) -> None:
    """Publish a consistent SQLite snapshot, including committed WAL pages."""
    from filelock import FileLock

    with FileLock(target.with_name(f".{target.name}.migration.lock"), timeout=1800, mode=0o600):
        if target.exists():
            return
        if (
            source.is_symlink() or target.is_symlink()
            or any(os.path.lexists(str(target) + suffix) for suffix in SIDECARS)
        ):
            raise RuntimeError(f"Check {target.name} and its sidecars before importing the legacy database.")
        fd, name = tempfile.mkstemp(prefix=".legacy-", dir=target.parent)
        os.close(fd)
        try:
            deadline = time.monotonic() + 30

            def check_busy(status: int, remaining: int, total: int) -> None:
                if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() > deadline:
                    raise RuntimeError("Stop the older installation before importing its database.")

            uri = source.absolute().as_uri() + "?mode=ro"
            if stopped and not any(os.path.lexists(str(source) + suffix) for suffix in SIDECARS):
                # Opening a clean WAL database can otherwise create an empty
                # -wal and -shm, making a stopped profile look active.
                uri += "&immutable=1"
            with closing(sqlite3.connect(uri, uri=True)) as original, closing(sqlite3.connect(name)) as copy:
                original.execute("BEGIN")
                original.backup(copy, pages=512, progress=check_busy)
                if copy.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                    raise RuntimeError(f"Legacy database verification failed for {target.name}.")
            os.replace(name, target)
        finally:
            for suffix in ("", *SIDECARS):
                Path(name + suffix).unlink(missing_ok=True)


def restore_legacy_databases(source: Path, destination: Path, *, stopped: bool = False) -> None:
    """Never merge a journal, WAL or shared-memory file into an unrelated database."""
    # Resolve all aliases before publishing any snapshot. A zero-byte file
    # passes SQLite's quick_check but can hide an entire older installation.
    pending: dict[Path, Path] = {}
    for old, new in SQLITE_NAMES.items():
        primary, target = source / old, destination / new
        if target.exists() and target.stat().st_size:
            continue
        if primary.is_symlink() or (primary.exists() and not primary.is_file()):
            raise RuntimeError(f"Check {old} before importing. Expected a regular SQLite database.")
        if primary.is_file():
            chosen = target if target.exists() else pending.setdefault(target, primary)
            if chosen != primary and not chosen.stat().st_size and primary.stat().st_size:
                raise RuntimeError(
                    f"{chosen.name} is empty but {old} contains data. Back up both files and restore the correct database."
                )
        elif any(os.path.lexists(str(primary) + suffix) for suffix in SIDECARS):
            raise RuntimeError(f"Found legacy sidecars without {old}. Restore the complete database before starting.")
    if not pending:
        return
    destination.mkdir(parents=True, exist_ok=True)
    if source == destination and destination / "forven.db" in pending:
        check_legacy_keys(source, destination)
        old_key = source / ".juddex_key"
        if old_key.is_file():
            _copy_legacy_file(old_key, destination / ".forven_key")
    for target, primary in pending.items():
        _restore_database(primary, target, stopped=stopped)


def migrate_home_directory() -> bool:
    """Return True if a migration occurred, False if skipped."""
    home = Path.home()
    legacy = home / ".juddex"
    current = home / ".forven"

    requested = os.environ.get("FORVEN_HOME")
    if requested and Path(requested).expanduser() not in (current, legacy, home / ".judex"):
        return False
    if current.exists():
        return False
    if not legacy.is_dir() or legacy.is_symlink():
        return False
    # SQLite installations use the shared CLI/API snapshot path in config.
    # Moving the directory first stranded juddex.db under its obsolete name.
    if any((legacy / name).exists() for name in SQLITE_FILES):
        return False

    check_legacy_keys(legacy, current)
    log.warning("Forven: migrating %s -> %s (one-shot)", legacy, current)
    legacy.rename(current)

    for old_name, new_name in (
        ("juddex.duckdb", "forven.duckdb"),
        (".juddex_key", ".forven_key"),
    ):
        old_path = current / old_name
        new_path = current / new_name
        if old_path.exists() and not new_path.exists():
            old_path.rename(new_path)

    try:
        (home / ".juddex").mkdir(exist_ok=True)
        (home / ".juddex" / BREADCRUMB).write_text(
            f"This directory's contents were moved to {current} during the "
            f"Juddex -> Forven rename. Safe to delete.\n"
        )
    except OSError:
        pass

    return True
