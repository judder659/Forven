"""One background measurement of local storage, shared by polling tabs."""
from __future__ import annotations

import os
import shutil
import stat
import threading
import time
from pathlib import Path

from forven import config
from forven.backups import required_snapshot_bytes, required_stream_bytes
from forven.maintenance import _resolve_results_dir
from forven.result_artifacts import _is_link, entry_metadata, safe_directory

_LOCK = threading.Lock()
_EMPTY = dict(database_bytes=None, backup_bytes=None, results_bytes=None, free_bytes=None,
              required_bytes=None, scanning=False, error=None)
_cache: dict = {}
_scan: threading.Thread | None = None
_TTL_SECONDS = 300


def _tree_size(root: Path) -> int:
    """Do not follow junctions, symlinks or aliases outside the selected tree."""
    if not os.path.lexists(root):
        return 0
    if not safe_directory(root):
        raise OSError("Not a direct directory")
    folders = [root]
    seen: set[tuple[int, int]] = set()
    total = 0
    while folders:
        folder = folders.pop()
        if not safe_directory(folder):
            continue
        with os.scandir(folder) as entries:
            for item in entries:
                try:
                    info = entry_metadata(item)
                except FileNotFoundError:
                    continue  # A writer may have just published a partial file.
                if _is_link(info):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    folders.append(Path(item.path))
                elif stat.S_ISREG(info.st_mode):
                    if info.st_nlink > 1:
                        identity = (info.st_dev, info.st_ino)
                        if identity in seen:
                            continue
                        seen.add(identity)
                    total += info.st_size
    return total


def _database_size(path: Path) -> int:
    total = 0
    for suffix in ("", "-wal"):
        try:
            info = Path(str(path) + suffix).lstat()
        except FileNotFoundError:
            continue
        if _is_link(info) or not stat.S_ISREG(info.st_mode):
            raise OSError("Database path is redirected")
        total += info.st_size
    return total


def _measure(home: Path) -> dict:
    result = _EMPTY.copy()
    try:
        main = _database_size(home / "forven.db")
        result["_stream_free"] = shutil.disk_usage(home).free
        result["_stream_reserve"] = required_stream_bytes(main)
        destination = home / "backups/database"
        while destination != home and not destination.exists():
            destination = destination.parent
        result["free_bytes"] = shutil.disk_usage(destination).free
        result["required_bytes"] = max(main, required_snapshot_bytes(main))
        result["database_bytes"] = main + _database_size(home / "forven_lab.db") + _database_size(
            home / "bot-memory.sqlite3"
        )
        result["backup_bytes"] = _tree_size(home / "backups")
        result["results_bytes"] = _tree_size(_resolve_results_dir())
    except OSError:
        result["error"] = "Some local files are unavailable. Check your profile and results folder, then retry."
    return result


def _worker(home: Path) -> None:
    global _scan
    result = dict(_EMPTY, error="Storage could not be measured. Check folder access and retry.")
    try:
        result = _measure(home)
    finally:
        with _LOCK:
            _cache.update(home=home, finished=time.monotonic(), result=result)
            _scan = None


def status(*, refresh: bool = False, direct: bool = False) -> dict:
    global _scan
    home = config.FORVEN_HOME
    with _LOCK:
        same = home == _cache.get("home")
        stale = not same or time.monotonic() - _cache["finished"] >= _TTL_SECONDS
        if _scan is None and (refresh or stale):
            _scan = threading.Thread(target=_worker, args=(home,), name="forven-storage-usage", daemon=True)
            try:
                _scan.start()
            except RuntimeError:
                _scan = None
                return dict(_EMPTY, error="Unable to start storage measurement. Retry shortly.")
        result = dict(_cache["result"] if same else _EMPTY, scanning=_scan is not None)
        free = result.pop("_stream_free", None)
        reserve = result.pop("_stream_reserve", None)
        if direct:
            result.update(free_bytes=free, required_bytes=reserve)
        return result
