"""One-shot cutover from ~/.juddex to ~/.forven.

Stop both installations and keep an independent backup before running this
script. Automatic startup leaves existing databases alone. This explicit
cutover can replace a newly initialized database if the older database has
more strategies. It saves the current database first, retaining older backups.

Run python scripts/migrate_juddex_home.py to import and keep the originals.
Use --cleanup only for a stopped installation. Skipped databases, conflicting
documents and files that changed during import prevent deletion.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

# Use the migration helpers from this checkout without importing forven.config,
# whose startup hooks can migrate a profile before the checks below.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from filelock import FileLock

from forven.migration.juddex_to_forven import (
    SIDECARS, SQLITE_NAMES, check_legacy_keys, merge_legacy_files, restore_legacy_databases,
)

LEGACY = Path.home() / ".juddex"
CANONICAL = Path.home() / ".forven"


def _strategy_count(path: Path) -> int | None:
    """Read a stopped, sidecar-free database without creating new journals."""
    uri = path.absolute().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='strategies'").fetchone():
            return None
        return int(conn.execute("SELECT COUNT(*) FROM strategies").fetchone()[0])


def _backup_current(path: Path) -> None:
    index = 0
    while True:
        suffix = "" if not index else f".{index}"
        backup = path.with_name(path.name + ".pre-juddex-migration.bak" + suffix)
        try:
            fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
        except FileExistsError:
            index += 1
            continue
        with os.fdopen(fd, "wb") as copy, path.open("rb") as original:
            shutil.copyfileobj(original, copy)
            copy.flush()
            os.fsync(copy.fileno())
        print(f"Preserved {path.name} in {backup.name}")
        return


def _check_destination(path: Path) -> None:
    if path.is_symlink() or any(os.path.lexists(str(path) + suffix) for suffix in SIDECARS):
        raise RuntimeError(f"Check {path.name} and its SQLite sidecars before replacing the database.")


def _publish(snapshot: Path, target: Path) -> bool:
    with FileLock(target.with_name(f".{target.name}.migration.lock"), timeout=5, mode=0o600):
        _check_destination(target)
        if target.exists():
            if target.stat().st_size and not _has_more_strategies(snapshot, target):
                print(f"Kept {target.name}. The source has no confirmed increase in strategies.")
                return False
            _backup_current(target)
        _check_destination(target)
        os.replace(snapshot, target)
        print(f"Imported {target.name}")
        return True


def _has_more_strategies(snapshot: Path, target: Path) -> bool:
    prior, incoming = _strategy_count(target), _strategy_count(snapshot)
    return prior is not None and incoming is not None and incoming > prior


def _inventory() -> dict[Path, tuple[int, int]]:
    inventory = {}
    for path in LEGACY.rglob("*"):
        info = path.lstat()
        inventory[path] = (info.st_size, info.st_mtime_ns)
    return inventory


def _cutover(cleanup: bool) -> int:
    if LEGACY.is_symlink() or CANONICAL.is_symlink():
        raise RuntimeError("Use the original profile directories for the cutover.")
    if not LEGACY.is_dir():
        print("No legacy home found.")
        return 0
    check_legacy_keys(LEGACY, CANONICAL)
    before = _inventory() if cleanup else {}
    CANONICAL.mkdir(mode=0o700, parents=True, exist_ok=True)
    present = [name for name in SQLITE_NAMES if (LEGACY / name).is_file()]
    imported = 0
    with tempfile.TemporaryDirectory(dir=CANONICAL, prefix=".cutover-") as temp:
        # Validate all snapshots before publishing any database. SQLite backup
        # includes committed WAL pages without transplanting a journal.
        stage = Path(temp)
        restore_legacy_databases(LEGACY, stage, stopped=cleanup)
        targets = [name for name in dict.fromkeys(SQLITE_NAMES.values()) if (stage / name).is_file()]
        for name in targets:
            _check_destination(CANONICAL / name)
        # The main database tells startup the import is complete. If a key or
        # settings copy fails, keep the old database active and allow retry.
        retained = merge_legacy_files(LEGACY, CANONICAL, verify=cleanup)
        for name in targets:
            imported += int(_publish(stage / name, CANONICAL / name))

    if cleanup:
        if (not imported or imported != len(present) or retained or _inventory() != before
                or any(os.path.lexists(LEGACY / (name + suffix)) for name in SQLITE_NAMES for suffix in SIDECARS)):
            print("Cleanup refused. Some files were skipped, changed, or still have SQLite sidecars.")
            return 2
        shutil.rmtree(LEGACY)
        print("Removed the verified legacy copy.")
    else:
        print("Originals preserved. Verify the restored profile before removing them.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cleanup", action="store_true", help="Remove the legacy home only after a complete import.")
    args = parser.parse_args()
    try:
        return _cutover(args.cleanup)
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        print(f"Cutover failed. Check both profiles before restarting. {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
