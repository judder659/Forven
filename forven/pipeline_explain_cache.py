"""Serve the Forge's fleet gate explainer without making the page wait for it.

``explain_pipeline`` dry-runs every gate for every active strategy (500+ on a
busy install). That takes seconds on a quiet machine and over a minute while the
scanner, backtests and the probation watchdog's hourly refresh share the same
process, so the Forge sat on "Reading the gates…" and the 120s fetch could time
out ("signal timed out" in Needs you).

This wraps it in a stale-while-revalidate cache:

* a copy under ``FRESH_SECONDS`` old is served as is;
* an older copy (up to ``STALE_MAX_SECONDS``) is served at once, marked
  ``refreshing``, while one background thread rebuilds it;
* with no usable copy, or with ``fresh=True`` (after the operator changed
  something), the caller builds it; concurrent callers share that one build.

The last copy for each dashboard query is written next to its database.
Ad-hoc page sizes share the bounded in-memory cache only.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("forven.pipeline_explain_cache")

FRESH_SECONDS = 20.0
STALE_MAX_SECONDS = 30 * 60.0
SNAPSHOT_FORMAT = 3
MAX_ENTRIES = 12
DASHBOARD_LIMITS = {200, 1000}

_lock = threading.Lock()
# key -> {"at": epoch seconds, "payload": dict}
_entries: OrderedDict[tuple, dict[str, Any]] = OrderedDict()
# A joiner must see the actual result (including failure), never a stale entry.
_building: dict[tuple, Future[dict[str, Any]]] = {}


def _db_path() -> str:
    from forven import db

    return str(getattr(db, "FORVEN_DB", ""))


def _key(stage: str | None, limit: int) -> tuple:
    from forven.util import normalize_stage

    # Match explain_pipeline's query, including aliases and its page-size cap.
    # Filter text must never become an arbitrary file name or collide with "all".
    stage = str(stage or "").strip().lower()
    normalized = stage if stage in {"", "probation"} else normalize_stage(stage)
    db_path = _db_path()
    try:
        stat = Path(db_path).stat()
        identity = f"{stat.st_dev}:{stat.st_ino}"
    except OSError:
        identity = None
    return (db_path, normalized, max(1, min(int(limit), 1000)), identity)


def _snapshot_path(key: tuple) -> Path | None:
    db_path, stage, limit, _ = key
    if not db_path or limit not in DASHBOARD_LIMITS:
        return None
    return Path(db_path).parent / "cache" / f"pipeline_explain_{stage or 'all'}_{limit}.json"


def _read_snapshot(key: tuple) -> dict[str, Any] | None:
    path = _snapshot_path(key)
    if path is None or not path.exists():
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            blob = json.load(fh)
    except (OSError, ValueError) as exc:
        log.debug("Pipeline explain snapshot unreadable (%s): %s", path, exc)
        return None
    if not isinstance(blob, dict) or blob.get("format") != SNAPSHOT_FORMAT:
        return None
    if blob.get("database") != [Path(key[0]).name, key[3]]:
        return None
    at = blob.get("at")
    payload = blob.get("payload")
    if not isinstance(at, (int, float)) or not isinstance(payload, dict) or not payload.get("ok"):
        return None
    return {"at": float(at), "payload": payload}


def _write_snapshot(key: tuple, entry: dict[str, Any]) -> None:
    path = _snapshot_path(key)
    if path is None:
        return
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"format": SNAPSHOT_FORMAT, "database": [Path(key[0]).name, key[3]], **entry}, fh)
        # Windows: a reader holding the file can make replace fail briefly.
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                time.sleep(0.1 * (attempt + 1))
        log.debug("Pipeline explain snapshot not replaced (file busy): %s", path)
    except OSError as exc:
        log.debug("Pipeline explain snapshot not written (%s): %s", path, exc)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _usable(entry: dict[str, Any] | None, now: float) -> bool:
    return entry is not None and 0 <= now - entry["at"] <= STALE_MAX_SECONDS


def _remember(key: tuple, entry: dict[str, Any]) -> None:
    """Bound resident fleet reports. Caller holds _lock."""
    _entries[key] = entry
    _entries.move_to_end(key)
    while len(_entries) > MAX_ENTRIES:
        _entries.popitem(last=False)


def _build(
    key: tuple, compute: Callable[[], dict[str, Any]], *, background: bool = False, fresh: bool = False,
) -> Future[dict[str, Any]]:
    """Reserve before starting a thread so even simultaneous stale reads coalesce."""
    with _lock:
        running = _building.get(key)
        if running is not None:
            return running
        future: Future[dict[str, Any]] = Future()
        # Another reader may have completed a rebuild while we were reading disk.
        current = _entries.get(key)
        if not fresh and current is not None and 0 <= time.time() - current["at"] < FRESH_SECONDS:
            future.set_result(current)
            return future
        _building[key] = future

    def run() -> None:
        try:
            payload = compute()
            entry = {"at": time.time(), "payload": payload}
            if isinstance(payload, dict) and payload.get("ok"):
                with _lock:
                    _remember(key, entry)
                _write_snapshot(key, entry)
            future.set_result(entry)
        except BaseException as exc:
            future.set_exception(exc)
            if background:
                log.warning("Background pipeline explain refresh failed: %s", exc)
        finally:
            with _lock:
                _building.pop(key, None)

    if background:
        try:
            threading.Thread(target=run, name="pipeline-explain-refresh", daemon=True).start()
        except RuntimeError as exc:
            # Thread creation can fail during shutdown. Never strand a joiner.
            future.set_exception(exc)
            with _lock:
                _building.pop(key, None)
            log.warning("Could not schedule pipeline explain refresh: %s", exc)
    else:
        run()
    return future


def _serve(entry: dict[str, Any], now: float, *, refreshing: bool) -> dict[str, Any]:
    payload = dict(entry["payload"])
    age = max(0.0, now - entry["at"])
    payload["cache"] = {"age_seconds": round(age, 1), "refreshing": refreshing, "stale": age >= FRESH_SECONDS}
    return payload


def cached_explain_pipeline(
    stage: str | None = None,
    limit: int = 200,
    *,
    fresh: bool = False,
    compute: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """``explain_pipeline`` behind the stale-while-revalidate cache above."""
    key = _key(stage, limit)
    if compute is None:
        from forven.pipeline_explain import explain_pipeline

        def compute() -> dict[str, Any]:
            return explain_pipeline(stage=key[1] or None, limit=key[2])

    now = time.time()
    if not fresh:
        with _lock:
            entry = _entries.get(key)
            if entry is not None:
                _entries.move_to_end(key)
        if not _usable(entry, now) or now - entry["at"] >= FRESH_SECONDS:
            # A restart, or the other API worker, may have a newer copy on disk.
            disk = _read_snapshot(key)
            if _usable(disk, now) and (not _usable(entry, now) or disk["at"] > entry["at"]):
                entry = disk
                with _lock:
                    current = _entries.get(key)
                    if not _usable(current, now) or current["at"] < disk["at"]:
                        _remember(key, disk)
                    else:
                        entry = current
        if _usable(entry, now):
            if now - entry["at"] < FRESH_SECONDS:
                return _serve(entry, now, refreshing=False)
            rebuild = _build(key, compute, background=True)
            if rebuild.done() and not rebuild.exception() and rebuild.result()["payload"].get("ok"):
                return _serve(rebuild.result(), time.time(), refreshing=False)
            return _serve(entry, now, refreshing=not rebuild.done())
    entry = _build(key, compute, fresh=fresh).result()
    return _serve(entry, time.time(), refreshing=False)


def clear() -> None:
    """Drop the in-memory copies (tests)."""
    with _lock:
        _entries.clear()
