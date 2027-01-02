"""Shared result file identities, write safety and reversible local retention.

Only this module translates result/job IDs into on-disk names. The maintenance
pass and the result readers must agree, including for legacy aliases.
"""
from __future__ import annotations

import gzip
import hashlib
import heapq
import json
import logging
import os
import re
import sqlite3
import stat
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("forven.result_artifacts")

RETENTION_ENABLED = "results_artifact_retention_enabled"
STORAGE_DEFAULTS = {
    "results_min_free_disk_gb": 10,
    "results_artifacts_max_gb": 15,
    "retention_archived_result_artifacts_days": 14,
}
_STORAGE_LIMITS = {
    "results_min_free_disk_gb": 1_000_000,
    "results_artifacts_max_gb": 1_000_000,
    "retention_archived_result_artifacts_days": 36_500,
}
GIB = 1024**3
_UNSAFE_ARTIFACT_KEY = re.compile(r"[^A-Za-z0-9._-]+")
_PREFIX = {"walk_forward": "wf", "optimization": "opt", "grid_search": "gs"}


def storage_settings(values: object, *, strict: bool = False) -> dict[str, int | bool]:
    """Normalize saved settings, or strictly validate a partial operator edit.

    Never round an invalid value down to zero. Zero disables a guard.
    """
    raw = values if isinstance(values, dict) else {}
    result: dict[str, int | bool] = {}
    if not strict or RETENTION_ENABLED in raw:
        toggle = raw.get(RETENTION_ENABLED, False)
        if strict and not isinstance(toggle, bool):
            raise ValueError(f"Use true or false for {RETENTION_ENABLED}.")
        # Neither an old numeric threshold nor a string like "false" is consent.
        result[RETENTION_ENABLED] = toggle is True
    for key, default in STORAGE_DEFAULTS.items():
        if strict and key not in raw:
            continue
        value = raw.get(key, default)
        maximum = _STORAGE_LIMITS[key]
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value.strip()):
            value = int(value)
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        if type(value) is not int or not 0 <= value <= maximum:
            if strict:
                raise ValueError(f"Enter a whole number from 0 to {maximum} for {key}.")
            value = default
        result[key] = value
    return result


def safe_result_artifact_key(value: object) -> str:
    """Sanitize before joining a name to a path, including Windows separators."""
    return _UNSAFE_ARTIFACT_KEY.sub("-", str(value or "").strip()).strip("-") or "result"


def _candidate_ids(result_id: str, job: object, result_type: str) -> list[str]:
    names = []
    if result_id and str(result_id).strip():
        names.append(safe_result_artifact_key(result_id))
    job_id = str(job or "").strip()
    if job_id:
        job_key = safe_result_artifact_key(job_id)
        if job_key not in names:
            names.append(job_key)
        if not job_id.startswith(("bt_", "wf_", "opt_", "gs_")):
            prefix = _PREFIX.get(result_type, "bt")
            alias = safe_result_artifact_key(f"{prefix}_{job_id}")
            if alias not in names:
                names.append(alias)
    return names


def result_artifact_candidate_ids(result_id: str, meta: dict, result_type: str) -> list[str]:
    return _candidate_ids(result_id, (meta or {}).get("job_id"), result_type)


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def safe_directory(directory: Path) -> bool:
    """Do not redirect a write or a sweep through a link or Windows junction."""
    try:
        info = directory.lstat()
        return (
            stat.S_ISDIR(info.st_mode)
            and not _is_link(info)
            and not any(_is_link(parent.lstat()) for parent in directory.absolute().parents)
        )
    except OSError:
        return False


def entry_metadata(entry: os.DirEntry[str]) -> os.stat_result:
    """Get link count and identity without following symlinks or junctions."""
    info = entry.stat(follow_symlinks=False)
    # Windows may fill st_nlink, st_ino and st_dev with zero in DirEntry.stat.
    # Reopen the metadata by path before eligibility or hard-link accounting.
    if info.st_nlink == 0:
        return os.lstat(entry.path)
    return info


def _single_file(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and not _is_link(info) and info.st_nlink == 1


class FileReplacedDuringOpen(OSError):
    """The inspected file was replaced or unlinked before its handle was verified."""


def open_result_file(path: str, flags: int) -> int:
    """Open one known result file without following a link out of its folder."""
    candidate = Path(path)
    if not safe_directory(candidate.parent):
        raise OSError("Invalid result directory")
    expected = candidate.lstat()
    if stat.S_ISREG(expected.st_mode) and expected.st_nlink == 0:
        raise FileReplacedDuringOpen("Result changed while it was being opened")
    if not _single_file(expected):
        raise OSError("Refusing to read a linked or non-file result artifact")
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        opened = os.fstat(fd)
        if opened.st_nlink == 0 or not os.path.samestat(expected, opened):
            raise FileReplacedDuringOpen("Result changed while it was being opened")
        if not _single_file(opened):
            raise OSError("Refusing to read a linked or non-file result artifact")
        return fd
    except BaseException:
        os.close(fd)
        raise


def write_artifact(directory: Path, filename: str, payload: str) -> None:
    """Publish only complete files. ENOSPC must leave any previous copy intact."""
    if not safe_directory(directory):
        raise OSError("Invalid result directory")
    if not filename or safe_result_artifact_key(filename) != filename or filename in {".", ".."}:
        raise OSError("Invalid result artifact filename")
    target = directory / filename
    try:
        existing = target.lstat()
    except FileNotFoundError:
        pass
    else:
        if not _single_file(existing):
            raise OSError("Refusing to replace a linked or non-file result artifact")
    pending = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".result-", delete=False) as stream:
            pending = Path(stream.name)
            stream.write(payload.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, target)
        pending = None
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


# A user can still have the only copy of a trade ledger in this directory.
# Only the recognized, explicitly owned filenames participate in retention.
_SUFFIXES = (
    "_benchmark_full.json", "_equity_full.json", "_benchmark.json", "_equity.json",
    "_trades_is.json", "_trades.json", "_chart.json",
)
QUARANTINE = ".forven-quarantine"
RETENTION_MARKER = '{"retention":"archived"}'
MAX_MOVES = 128
_MAX_COMPRESSION_BYTES = 256 * 1024**2
_TERMINAL = {"", "completed", "succeeded", "success", "done", "failed", "cancelled", "canceled", "error"}
_ARCHIVED = {"archived", "rejected"}
_LAST_OWNERSHIP_SCAN = threading.local()


@dataclass(frozen=True, slots=True)
class OwnershipWatermark:
    """Cheap pre-scan snapshot used to reverify a small batch on a busy DB."""

    data_version: int
    tables: frozenset[str]
    max_rowids: dict[str, int]


def capture_ownership_watermark(conn: sqlite3.Connection) -> OwnershipWatermark:
    """Capture data_version and table high-water marks outside the write lock."""
    data_version = conn.execute("PRAGMA data_version").fetchone()[0]
    tables = frozenset(row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"))
    max_rowids: dict[str, int] = {}
    for table in (
        "backtest_results",
        "backtest_runs",
        "backtest_result_trash",
        "gauntlet_artifacts",
        "gauntlet_steps",
    ):
        if table in tables:
            max_rowids[table] = int(
                conn.execute(f"SELECT COALESCE(MAX(rowid), 0) FROM {table}").fetchone()[0] or 0
            )
    return OwnershipWatermark(data_version=data_version, tables=tables, max_rowids=max_rowids)


@dataclass(frozen=True, slots=True)
class _File:
    name: str
    key: str
    size: int
    mtime: float
    identity: tuple[int, int, int]

    def unchanged(self, path: Path) -> bool:
        info = path.lstat()
        return _single_file(info) and self.identity == (info.st_dev, info.st_ino, info.st_ctime_ns)


def _inventory(directory: Path, minimum_age: int | None) -> tuple[list[_File], set[str], int]:
    """Stat metadata only. Leave unrelated JSON, hidden files and links alone."""
    files = []
    ledgers = set()
    total = 0
    cutoff = None if minimum_age is None else time.time() - minimum_age
    with os.scandir(directory) as entries:
        for entry in entries:
            name = entry.name
            if name.startswith(".") or not name.endswith(_SUFFIXES) or safe_result_artifact_key(name) != name:
                continue
            suffix = next(s for s in _SUFFIXES if name.endswith(s))
            key = name[:-len(suffix)].casefold()
            if not key or key.startswith("rob_"):
                continue
            if suffix != "_chart.json":
                ledgers.add(key)
            try:
                info = entry_metadata(entry)
            except FileNotFoundError:
                continue
            if not _single_file(info):
                continue
            total += info.st_size
            if cutoff is None or info.st_mtime <= cutoff:
                identity = (info.st_dev, info.st_ino, info.st_ctime_ns)
                files.append(_File(name, key, info.st_size, info.st_mtime, identity))
    return files, ledgers, total


def removed_result_key(identifier: str) -> str:
    """One privacy-preserving visibility key for manual and scheduled expiry."""
    digest = hashlib.sha256(safe_result_artifact_key(identifier).encode()).hexdigest()
    return "forven:removed-result:" + digest


def existing_artifact_keys(directory: Path) -> set[str]:
    """Avoid creating per-run cleanup markers for absent files."""
    if not safe_directory(directory):
        return set()
    try:
        with os.scandir(directory) as entries:
            return {
                entry.name[:-len(suffix)] for entry in entries
                if entry.name.endswith(_SUFFIXES)
                for suffix in _SUFFIXES if entry.name.endswith(suffix)
            }
    except OSError:
        return set()


def pending_references(conn: sqlite3.Connection, *, include_history: bool = False) -> tuple[set[str], set[str]]:
    """Resolve indirect result, job and pending strategy references in bulk."""
    keys: set[str] = set()
    strategies: set[str] = set()
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def protect(value: object) -> None:
        if value:
            keys.add(safe_result_artifact_key(value).casefold())

    for (value,) in conn.execute("SELECT pinned_backtest_id FROM strategies WHERE pinned_backtest_id IS NOT NULL"):
        protect(value)
    if include_history:
        for sql in (
            "SELECT run_id FROM backtest_runs",
            """SELECT t.result_id FROM backtest_result_trash t LEFT JOIN backtest_results r
               ON r.result_id=t.result_id WHERE r.result_id IS NULL""",
        ):
            for (value,) in conn.execute(sql):
                protect(value)
        for table in ("gauntlet_artifacts", "gauntlet_steps"):
            if table in tables:
                for (value,) in conn.execute(f"SELECT result_id FROM {table} WHERE result_id IS NOT NULL"):
                    protect(value)
    if "gauntlet_workflows" in tables:
        strategies.update(row[0] for row in conn.execute(
            """SELECT strategy_id FROM gauntlet_workflows
               WHERE status NOT IN ('passed','failed_gate','cancelled')"""
        ))

    def inspect(value: object) -> None:
        if isinstance(value, list):
            for item in value:
                inspect(item)
        if not isinstance(value, dict):
            return
        for key, item in value.items():
            if key in {"result_id", "backtest_id", "pinned_backtest_id", "job_id"}:
                protect(item)
                if key == "job_id" and item:
                    for prefix in ("bt", "opt", "wf", "gs"):
                        protect(f"{prefix}_{item}")
            elif key == "strategy_id" and isinstance(item, str):
                strategies.add(item)
            elif isinstance(item, (dict, list)):
                inspect(item)

    queries = [
        "SELECT NULL, payload FROM tasks WHERE status NOT IN ('done','completed','succeeded','cancelled','rejected')",
        """SELECT strategy_id, input_data FROM agent_tasks
           WHERE status NOT IN ('done','completed','succeeded','cancelled','rejected')""",
        "SELECT target_id, payload FROM approvals WHERE status IN ('pending_approval','pending')",
    ]
    if "gauntlet_steps" in tables:
        for column in ("input_json", "output_json"):
            queries.append(
                f"""SELECT NULL, {column} FROM gauntlet_steps
                    WHERE status NOT IN ('passed','failed_gate','skipped','cancelled')"""
            )
    for sql in queries:
        for strategy, raw in conn.execute(sql):
            if strategy:
                strategies.add(strategy)
                protect(strategy)
            if raw:
                try:
                    inspect(json.loads(raw))
                except (TypeError, ValueError):
                    # Old task payloads can be unstructured prose.
                    continue
    return keys, strategies


def archived_result(kind: str, status: str, stage: str | None) -> bool:
    # Legacy rows defaulted stage to quick_screen even after status changed.
    # An explicit active stage takes precedence over an old archive label.
    return (
        status in _ARCHIVED
        and stage in {None, "", "quick_screen", "archived", "rejected"}
        and kind in {"backtest", "optimization", "grid_search", "walk_forward"}
    )


def _ownership(
    conn: sqlite3.Connection, keys: set[str], *, created_before: float | None = None,
) -> dict[str, str]:
    """Protect every alias of a protected result, including colliding sanitized IDs."""
    referenced, busy = pending_references(conn, include_history=True)
    owners = dict.fromkeys(keys & referenced, "protected")
    key_rowids: dict[str, set[int]] = {}
    incomplete = False
    rows = conn.execute(
        """
        SELECT r.rowid, r.result_id, r.result_type, s.status, s.stage, r.strategy_id,
               r.deleted_at IS NOT NULL OR t.result_id IS NOT NULL,
               CASE WHEN json_valid(r.config_json) THEN json_extract(r.config_json,'$.job_id') END,
               CASE WHEN json_valid(r.config_json) THEN
                   CASE WHEN json_type(r.config_json)='object'
                   THEN coalesce(json_extract(r.config_json,'$.status'),'') END END,
               CASE WHEN s.status IN ('archived','rejected') THEN
                   CASE WHEN json_valid(r.metrics_json) THEN
                       CASE WHEN json_type(r.metrics_json)='object'
                       THEN coalesce(json_extract(r.metrics_json,'$.status'),'') END END END,
               CASE WHEN ? THEN CAST(strftime('%s',r.created_at) AS INTEGER) END
          FROM backtest_results r LEFT JOIN strategies s ON r.strategy_id=s.id
          LEFT JOIN backtest_result_trash t ON t.result_id=r.result_id
        """, (created_before is not None,),
    )
    for rowid, rid, kind, status, stage, strategy, trashed, job, config_status, metric_status, created in rows:
        if config_status is None:
            incomplete = True
        aliases = {v.casefold() for v in _candidate_ids(rid, job, kind)}
        if keys.isdisjoint(aliases):
            continue
        matches = keys & aliases
        can_move = (
            archived_result(kind, status, stage)
            and strategy not in busy and aliases.isdisjoint(referenced)
            and config_status is not None and str(config_status).strip().lower() in _TERMINAL
            and metric_status is not None and str(metric_status).strip().lower() in _TERMINAL
        )
        if created_before is not None:
            # Off-device transfers have a stricter contract than reversible
            # local retention. Age both the source file and its parent record.
            completed = {"", "completed", "succeeded", "success", "done"}
            can_move = (
                can_move and created is not None and 0 < created <= created_before
                and str(config_status).strip().lower() in completed
                and str(metric_status).strip().lower() in completed
            )
        for key in matches:
            key_rowids.setdefault(key, set()).add(int(rowid))
            if key in owners or not can_move:
                owners[key] = "protected"
            else:
                owners[key] = "trash" if trashed else "archive"
    if incomplete:
        # Corrupt configuration may have hidden an otherwise unreferenced job.
        for key in keys - owners.keys():
            owners[key] = "protected"
    _LAST_OWNERSHIP_SCAN.conn_id = id(conn)
    _LAST_OWNERSHIP_SCAN.key_rowids = key_rowids
    return owners


def reverify_eligible_keys(
    conn: sqlite3.Connection,
    watermark: OwnershipWatermark,
    candidate_keys: set[str],
    *,
    expected_owners: dict[str, str] | None = None,
    created_before: float | None = None,
    expected_markers: dict[str, str | None] | None = None,
) -> set[str]:
    """Reverify a bounded batch inside BEGIN IMMEDIATE when unrelated writes bumped data_version.

    Returns the subset of ``candidate_keys`` confirmed still safe to retire.
    """
    if not candidate_keys:
        return set()
    if conn.execute("PRAGMA data_version").fetchone()[0] == watermark.data_version:
        return set(candidate_keys)
    if getattr(_LAST_OWNERSHIP_SCAN, "conn_id", None) != id(conn):
        return set()
    key_rowids: dict[str, set[int]] = getattr(_LAST_OWNERSHIP_SCAN, "key_rowids", {})

    referenced: set[str] = set()
    busy: set[str] = set()

    def protect(value: object) -> None:
        if value:
            referenced.add(safe_result_artifact_key(value).casefold())

    def inspect(value: object) -> None:
        if isinstance(value, list):
            for item in value:
                inspect(item)
        if not isinstance(value, dict):
            return
        for key, item in value.items():
            if key in {"result_id", "backtest_id", "pinned_backtest_id", "job_id"}:
                protect(item)
                if key == "job_id" and item:
                    for prefix in ("bt", "opt", "wf", "gs"):
                        protect(f"{prefix}_{item}")
            elif key == "strategy_id" and isinstance(item, str):
                busy.add(item)
            elif isinstance(item, (dict, list)):
                inspect(item)

    for (value,) in conn.execute("SELECT pinned_backtest_id FROM strategies WHERE pinned_backtest_id IS NOT NULL"):
        protect(value)
    if "backtest_runs" in watermark.tables:
        for (value,) in conn.execute(
            "SELECT run_id FROM backtest_runs WHERE rowid > ?",
            (watermark.max_rowids.get("backtest_runs", 0),),
        ):
            protect(value)
    if "backtest_result_trash" in watermark.tables:
        for (value,) in conn.execute(
            """SELECT t.result_id FROM backtest_result_trash t
               LEFT JOIN backtest_results r ON r.result_id=t.result_id
               WHERE t.rowid > ? AND r.result_id IS NULL""",
            (watermark.max_rowids.get("backtest_result_trash", 0),),
        ):
            protect(value)
    if "gauntlet_artifacts" in watermark.tables:
        for (value,) in conn.execute(
            "SELECT result_id FROM gauntlet_artifacts WHERE rowid > ? AND result_id IS NOT NULL",
            (watermark.max_rowids.get("gauntlet_artifacts", 0),),
        ):
            protect(value)
    if "gauntlet_steps" in watermark.tables:
        for rid, in_json, out_json, step_status in conn.execute(
            "SELECT result_id, input_json, output_json, status FROM gauntlet_steps WHERE rowid > ?",
            (watermark.max_rowids.get("gauntlet_steps", 0),),
        ):
            protect(rid)
            if step_status not in {"passed", "failed_gate", "skipped", "cancelled"}:
                for raw in (in_json, out_json):
                    if raw:
                        try:
                            inspect(json.loads(raw))
                        except (TypeError, ValueError):
                            continue
    if "gauntlet_workflows" in watermark.tables:
        busy.update(row[0] for row in conn.execute(
            """SELECT strategy_id FROM gauntlet_workflows
               WHERE status NOT IN ('passed','failed_gate','cancelled')"""
        ))
    for sql in (
        "SELECT NULL, payload FROM tasks WHERE status NOT IN ('done','completed','succeeded','cancelled','rejected')",
        """SELECT strategy_id, input_data FROM agent_tasks
           WHERE status NOT IN ('done','completed','succeeded','cancelled','rejected')""",
        "SELECT target_id, payload FROM approvals WHERE status IN ('pending_approval','pending')",
    ):
        for strategy, raw in conn.execute(sql):
            if strategy:
                busy.add(strategy)
                protect(strategy)
            if raw:
                try:
                    inspect(json.loads(raw))
                except (TypeError, ValueError):
                    continue

    # Re-evaluate only the previously matched backtest_results rows plus any
    # newly inserted rows since the pre-scan watermark.
    matched_ids = sorted({rid for k in candidate_keys for rid in key_rowids.get(k, ())})
    max_bt = watermark.max_rowids.get("backtest_results", 0)
    params: list[object] = [created_before is not None]
    if matched_ids:
        placeholders = ",".join("?" * len(matched_ids))
        where_clause = f"r.rowid IN ({placeholders}) OR r.rowid > ?"
        params.extend(matched_ids)
        params.append(max_bt)
    else:
        where_clause = "r.rowid > ?"
        params.append(max_bt)

    rechecked_owners: dict[str, str] = dict.fromkeys(candidate_keys & referenced, "protected")
    incomplete_new = False
    rows = conn.execute(
        f"""
        SELECT r.rowid, r.result_id, r.result_type, s.status, s.stage, r.strategy_id,
               r.deleted_at IS NOT NULL OR t.result_id IS NOT NULL,
               CASE WHEN json_valid(r.config_json) THEN json_extract(r.config_json,'$.job_id') END,
               CASE WHEN json_valid(r.config_json) THEN
                   CASE WHEN json_type(r.config_json)='object'
                   THEN coalesce(json_extract(r.config_json,'$.status'),'') END END,
               CASE WHEN s.status IN ('archived','rejected') THEN
                   CASE WHEN json_valid(r.metrics_json) THEN
                       CASE WHEN json_type(r.metrics_json)='object'
                       THEN coalesce(json_extract(r.metrics_json,'$.status'),'') END END END,
               CASE WHEN ? THEN CAST(strftime('%s',r.created_at) AS INTEGER) END
          FROM backtest_results r LEFT JOIN strategies s ON r.strategy_id=s.id
          LEFT JOIN backtest_result_trash t ON t.result_id=r.result_id
         WHERE {where_clause}
        """,
        params,
    )
    for rowid, rid, kind, status, stage, strategy, trashed, job, config_status, metric_status, created in rows:
        if config_status is None:
            incomplete_new = True
        aliases = {v.casefold() for v in _candidate_ids(rid, job, kind)}
        if candidate_keys.isdisjoint(aliases):
            continue
        matches = candidate_keys & aliases
        can_move = (
            archived_result(kind, status, stage)
            and strategy not in busy and aliases.isdisjoint(referenced)
            and config_status is not None and str(config_status).strip().lower() in _TERMINAL
            and metric_status is not None and str(metric_status).strip().lower() in _TERMINAL
        )
        if created_before is not None:
            completed = {"", "completed", "succeeded", "success", "done"}
            can_move = (
                can_move and created is not None and 0 < created <= created_before
                and str(config_status).strip().lower() in completed
                and str(metric_status).strip().lower() in completed
            )
        for key in matches:
            if key in rechecked_owners or not can_move:
                rechecked_owners[key] = "protected"
            else:
                rechecked_owners[key] = "trash" if trashed else "archive"
    if incomplete_new:
        for key in candidate_keys - rechecked_owners.keys():
            rechecked_owners[key] = "protected"

    if expected_markers:
        marker_keys = list(expected_markers.keys())
        ph = ",".join("?" * len(marker_keys))
        live_markers = dict(conn.execute(f"SELECT key, value FROM kv WHERE key IN ({ph})", marker_keys))
        for mkey, expected_val in expected_markers.items():
            if live_markers.get(mkey) != expected_val:
                return set()

    still_valid: set[str] = set()
    for key in candidate_keys:
        if key in referenced:
            continue
        new_owner = rechecked_owners.get(key)
        if new_owner == "protected":
            continue
        if expected_owners is not None:
            prior = expected_owners.get(key)
            if prior in {"archive", "trash"}:
                if new_owner not in {"archive", "trash"}:
                    continue
            elif prior is None:
                # Orphan/expired file must still have no newly attached row.
                if new_owner is not None:
                    continue
        else:
            if new_owner not in {"archive", "trash"}:
                continue
        still_valid.add(key)
    return still_valid


def _plan(
    files: list[_File], ledgers: set[str], owners: dict[str, str], total: int, *,
    budget: int, archived_days: int, expired: set[str], only_expired: bool, limit: int,
) -> list[_File]:
    cutoff = time.time() - archived_days * 86400

    def priority(file: _File) -> int:
        owner = owners.get(file.key)
        chart = file.name.endswith("_chart.json")
        if owner is None and file.key in expired:
            return -3
        if only_expired or owner == "protected":
            return 3
        if owner is None:
            # The only recognizable orphan without a local row is an
            # isolated backtest chart cache. File-only histories are valid.
            if chart and file.key not in ledgers and re.fullmatch(r"bt_[a-z0-9_-]+", file.key):
                return -2
            return 3
        if owner == "archive" and chart and archived_days and file.mtime <= cutoff:
            return -1
        return 0 if owner == "trash" else 1 if chart else 2

    ordered = heapq.nsmallest(
        limit, ((priority(file), file.mtime, file.name, file) for file in files),
    )
    plan = []
    for rank, _, _, file in ordered:
        if rank == 3 or (rank >= 0 and (not budget or total <= budget)):
            break
        plan.append(file)
        total -= file.size
    return plan


def _quarantine(directory: Path, plan: list[_File]) -> list[Path]:
    """Rename, never unlink, selected files into a fresh owner-only folder."""
    root = directory / QUARANTINE
    if not safe_directory(directory):
        return []
    root.mkdir(mode=0o700, exist_ok=True)
    if not safe_directory(root):
        return []
    mode = root.lstat()
    if os.name == "posix" and (mode.st_uid != os.geteuid() or mode.st_mode & 0o077):
        return []
    batch = Path(tempfile.mkdtemp(prefix="saved-", dir=root))
    moved = []
    for file in plan:
        source = directory / file.name
        target = batch / file.name
        try:
            if not file.unchanged(source) or os.path.lexists(target):
                continue
            source.rename(target)
            moved.append(target)
        except FileNotFoundError:
            continue
        except OSError as exc:
            log.warning("Could not move a result file to recovery storage: %s", exc)
    if not moved:
        batch.rmdir()
    return moved


def quarantine_expired(
    conn: sqlite3.Connection, directory: Path, *, budget: int, archived_days: int,
    minimum_age: int, only_expired: bool, limit: int, scheduled: bool,
) -> list[Path]:
    """Keep the SQLite writer lock solely for a short batch of metadata renames."""
    if not safe_directory(directory) or limit <= 0:
        return []
    files, ledgers, total = _inventory(directory, minimum_age)
    if not files:
        return []
    watermark = capture_ownership_watermark(conn)
    owners = _ownership(conn, {file.key for file in files})
    # Expired local rows can no longer be looked up by job ID. The same
    # hashed marker that hides file-only fallback lets an interrupted sweep
    # resume without retaining raw IDs, filenames or result payloads.
    markers = dict(conn.execute(
        "SELECT key, value FROM kv WHERE key GLOB 'forven:removed-result:*'"
    ))
    expired: set[str] = set()
    if markers:
        for file in files:
            suffix = next(s for s in _SUFFIXES if file.name.endswith(s))
            marker = markers.get(removed_result_key(file.name[:-len(suffix)]))
            if marker == RETENTION_MARKER and file.key not in owners:
                expired.add(file.key)
            elif marker:
                owners[file.key] = "protected"
    plan = _plan(
        files, ledgers, owners, total, budget=budget, archived_days=archived_days,
        expired=expired, only_expired=only_expired, limit=min(limit, MAX_MOVES),
    )
    if not plan:
        return []
    plan_keys = {file.key for file in plan}
    plan_markers: dict[str, str | None] = {}
    for file in plan:
        suffix = next(s for s in _SUFFIXES if file.name.endswith(s))
        mkey = removed_result_key(file.name[:-len(suffix)])
        plan_markers[mkey] = markers.get(mkey)
    conn.execute("BEGIN IMMEDIATE")
    verified_keys = reverify_eligible_keys(
        conn, watermark, plan_keys, expected_owners=owners, expected_markers=plan_markers,
    )
    if verified_keys != plan_keys:
        # An intervening save pinned a run, changed ownership, or updated a marker.
        # Leave all files in place and reconsider on the next maintenance pass.
        return []
    if scheduled:
        # The operator may have withdrawn consent before the final writer lock.
        saved = conn.execute("SELECT value FROM kv WHERE key='forven:pipeline:settings'").fetchone()
        current = storage_settings(json.loads(saved[0]) if saved else None)
        if (
            current[RETENTION_ENABLED] is not True
            or current["results_artifacts_max_gb"] * GIB != budget
            or current["retention_archived_result_artifacts_days"] != archived_days
        ):
            return []
    return _quarantine(directory, plan)


def compress_recovered(paths: list[Path]) -> None:
    """Outside the writer lock, compact a bounded amount of archived data.

    A crash, ENOSPC or verification error leaves the original recoverable.
    Previously archived batches are never visited or auto-purged.
    """
    left = _MAX_COMPRESSION_BYTES
    for path in paths:
        temp = None
        try:
            info = path.lstat()
            if not _single_file(info) or not 4096 <= info.st_size <= left or not safe_directory(path.parent):
                continue
            left -= info.st_size
            complete = path.with_name(path.name + ".gz")
            if os.path.lexists(complete):
                continue
            digest = hashlib.sha256()
            copied = 0
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".compress-", delete=False) as destination:
                temp = Path(destination.name)
                with open(path, "rb", opener=open_result_file) as source, gzip.GzipFile(
                    filename=path.name, fileobj=destination, mode="wb", compresslevel=1,
                ) as compressed:
                    while block := source.read(1024 * 256):
                        digest.update(block)
                        copied += len(block)
                        compressed.write(block)
                destination.flush()
                os.fsync(destination.fileno())
            if copied != info.st_size or temp.stat().st_size >= info.st_size:
                continue
            with gzip.open(temp, "rb") as check:
                if hashlib.file_digest(check, "sha256").digest() != digest.digest():
                    continue
            temp.rename(complete)
            temp = None
            if os.name == "posix":
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            latest = path.lstat()
            if os.path.samestat(info, latest) and info.st_ctime_ns == latest.st_ctime_ns and _single_file(latest):
                path.unlink()
        except (OSError, EOFError):
            log.info("Leaving an uncompressed result in recovery storage")
        finally:
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    log.info("Could not remove an unfinished recovery copy")
