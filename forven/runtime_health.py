from __future__ import annotations

import os
import hashlib
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import ctypes
except ImportError:  # pragma: no cover
    ctypes = None

from forven.config import FORVEN_HOME
from forven.db import kv_get, kv_set, kv_write_scope
from forven.service_lock import ServiceLock, read_service_pid

_RUNTIME_FINGERPRINT_FILES = (
    "forven/daemon.py",
    "forven/control_plane/status.py",
    "forven/api_domains/trading.py",
    "forven/exchange/risk.py",
    "forven/exchange/hyperliquid.py",
    "forven/scanner.py",
    "forven/exchange/entry_guard.py",
    "forven/runtime_health.py",
    "forven/runtime_worker.py",
    "forven/scheduler.py",
    "forven/backups.py",
    "forven/live_netting.py",
    "forven/mark_watcher.py",
    "forven/trade_state.py",
    "forven/execution_observations.py",
    "forven/sandbox/strategy_worker.py",
    "forven/monitoring.py",
    "forven/trade_accounting.py",
    "forven/live_graduation.py",
    "forven/probation.py",
    "forven/secret_storage.py",
    "forven/db.py",
    "forven/migrations.py",
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_timestamp(value: object) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_epoch_seconds(value: object) -> datetime | None:
    try:
        seconds = float(value)
    except Exception:
        return None
    if seconds <= 0:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except Exception:
        return None


def read_daemon_lock_pid(lock_path: Path | None = None) -> int | None:
    path = Path(lock_path or (FORVEN_HOME / "daemon.lock"))
    return read_service_pid(path)


_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5
_STILL_ACTIVE = 259


def _win32_process_exit_code(pid: int) -> tuple[int | None, int]:
    """Open ``pid`` for a limited query and read its exit code (every Win32 call lives here).

    Returns ``(None, GetLastError())`` when the process cannot be opened, else
    ``(exit_code, 0)``. The exit code is STILL_ACTIVE while the process runs, and is
    reported as STILL_ACTIVE when it cannot be read: the process exists.
    """
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None, ctypes.get_last_error()  # type: ignore[attr-defined]
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return _STILL_ACTIVE, 0
        return exit_code.value, 0
    finally:
        kernel32.CloseHandle(handle)


def pid_exists(pid: int) -> bool:
    """Is ``pid`` a running process? The one liveness probe (daemon, bot, watchdog).

    On Windows, a PID that can be opened is not necessarily running: an exited
    process stays openable for as long as anything holds a handle to it, and an
    orphaned multiprocessing spawn worker holds one to its dead parent for life.
    So the probe also requires the exit code to still be STILL_ACTIVE.
    """
    normalized_pid = int(pid)
    # Never wrap damaged metadata onto a real process or overflow os.kill.
    if not 0 < normalized_pid <= (0xFFFFFFFF if os.name == "nt" else 0x7FFFFFFF):
        return False
    if os.name == "nt" and ctypes is not None:
        exit_code, error = _win32_process_exit_code(normalized_pid)
        if exit_code is None:
            # Access denied still means the PID exists (like EPERM below);
            # ERROR_INVALID_PARAMETER means no process has it.
            return error == _ERROR_ACCESS_DENIED
        return exit_code == _STILL_ACTIVE

    try:
        os.kill(normalized_pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def remove_stale_daemon_lock(expected_pid: int | None = None) -> bool:
    lock_path = Path(FORVEN_HOME) / "daemon.lock"
    pid = read_daemon_lock_pid(lock_path)
    if pid is None or (expected_pid is not None and pid != expected_pid) or pid_exists(pid):
        return False
    try:
        return ServiceLock(lock_path).clear_stale_pid(pid)
    except OSError:
        return False


def normalize_daemon_state(
    *,
    stale_after_seconds: float = 900.0,
    write_back: bool = True,
) -> dict[str, Any]:
    raw_state = kv_get("daemon_state", {}) or {}
    state = dict(raw_state) if isinstance(raw_state, dict) else {}

    pid = state.get("pid")
    try:
        normalized_pid = int(pid) if pid is not None else None
    except Exception:
        normalized_pid = None
    if normalized_pid is None:
        normalized_pid = read_daemon_lock_pid()

    process_alive = pid_exists(normalized_pid) if normalized_pid is not None else None
    last_tick = _parse_epoch_seconds(state.get("last_tick_ts")) or _parse_timestamp(state.get("last_scan"))
    age_seconds = None
    if last_tick is not None:
        age_seconds = (datetime.now(timezone.utc) - last_tick).total_seconds()

    running = bool(state.get("running"))
    stale_process = bool(
        running
        and process_alive is False
        and (age_seconds is None or age_seconds > max(float(stale_after_seconds), 1.0))
    )
    if stale_process:
        state["running"] = False
        state["stopped_at"] = state.get("stopped_at") or _now_iso()
        state["stale_process_detected"] = True
        state["stale_pid"] = normalized_pid
        remove_stale_daemon_lock(normalized_pid)
        if write_back:
            # A slow process probe may race a fresh daemon heartbeat. Only
            # persist the correction if it still describes the same snapshot.
            with kv_write_scope():
                changed = kv_get("daemon_state", {}) != raw_state
                if not changed:
                    kv_set("daemon_state", state)
            if changed:
                return normalize_daemon_state(stale_after_seconds=stale_after_seconds, write_back=False)

    derived = dict(state)
    derived["pid"] = normalized_pid
    derived["process_alive"] = process_alive
    derived["age_seconds"] = None if age_seconds is None else round(age_seconds, 3)
    return derived


@lru_cache(maxsize=192)
def _source_digest(path: Path, version: tuple[int, ...]) -> bytes:
    # Rehash changed files only. The inode and change time also catch atomic
    # replacement and same-size changes with a preserved modification time.
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").digest()


def compute_runtime_code_fingerprint(paths: tuple[str, ...] | None = None) -> dict[str, Any]:
    """Compare startup and disk manifests. This cannot attest loaded bytecode."""
    repo_root = Path(__file__).resolve().parent.parent
    digest = hashlib.sha256()
    included: list[str] = []
    available = True
    if paths is None:
        components = ("portfolio", "storage_archive")
        extra = []
        for component in components:
            modules = sorted((repo_root / "forven" / component).glob("*.py"))
            if not modules:
                available = False
            extra.extend(path.relative_to(repo_root).as_posix() for path in modules)
        paths = (*_RUNTIME_FINGERPRINT_FILES, *extra)
    for relative in paths:
        path = repo_root / relative
        try:
            info = path.stat()
            version = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            content = _source_digest(path, version)
        except OSError:
            available = False
            continue
        included.append(relative)
        digest.update(relative.encode("utf-8"))
        digest.update(content)
    return {
        "fingerprint": digest.hexdigest() if available and included else None,
        "files": included,
        "generated_at": _now_iso(),
    }


STARTUP_CODE = compute_runtime_code_fingerprint()


def portfolio_runtime(daemon_fingerprint: object) -> dict:
    """Expose short source fingerprints only. Missing evidence never counts as a match."""
    current = compute_runtime_code_fingerprint().get("fingerprint")
    api = STARTUP_CODE.get("fingerprint")
    daemon = daemon_fingerprint if isinstance(daemon_fingerprint, str) else None
    if not daemon or len(daemon) != 64 or any(c not in "0123456789abcdef" for c in daemon):
        daemon = None
    return {
        "api": api[:12] if api else None,
        "daemon": daemon[:12] if daemon else None,
        "disk": current[:12] if current else None,
        "api_matches_disk": api == current if api and current else None,
        "daemon_matches_disk": daemon == current if daemon and current else None,
    }
