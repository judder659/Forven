"""Dormancy controls for Regime Lab."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

import psutil

from forven.config import FORVEN_HOME, _LEGACY_HOME_NAMES
from forven.lab_db import (
    LabJobState,
    get_lab_meta,
    get_regime_program,
    init_lab_db,
    list_lab_jobs,
    set_lab_job_state,
    set_lab_meta,
    update_regime_program,
)
from forven.lab_features import regime_lab_enabled
from forven.lab_orchestrator import (
    DEFAULT_ORCHESTRATOR_CONFIG,
    DEFAULT_ORCHESTRATOR_STATUS,
    ORCHESTRATOR_CONFIG_META_KEY,
    ORCHESTRATOR_STATUS_META_KEY,
)
from forven.service_lock import read_service_pid

LAB_WORKER_STATUS_META_KEY = "lab_worker_status"
LAB_WORKER_PID_FILE = "lab_worker.pid"


def regime_lab_dormancy_message(*, action: str | None = None) -> str:
    action_suffix = f" and cannot {action}" if action else ""
    return (
        f"Regime Lab is dormant{action_suffix}. "
        "Set FORVEN_ENABLE_REGIME_LAB=1 to re-enable it."
    )


def _lab_worker_pid_path() -> Path:
    return FORVEN_HOME / "lab" / LAB_WORKER_PID_FILE


def _normalize_orchestrator_config() -> dict[str, Any]:
    raw = get_lab_meta(ORCHESTRATOR_CONFIG_META_KEY, {})
    config = dict(DEFAULT_ORCHESTRATOR_CONFIG)
    if isinstance(raw, dict):
        config.update(raw)
    return config


def _normalize_orchestrator_status() -> dict[str, Any]:
    raw = get_lab_meta(ORCHESTRATOR_STATUS_META_KEY, {})
    status = dict(DEFAULT_ORCHESTRATOR_STATUS)
    if isinstance(raw, dict):
        status.update(raw)
    return status


def is_profile_lab_worker(process: psutil.Process) -> bool:
    """Confirm the worker command and profile before trusting a stored PID."""
    args = process.cmdline()
    if not args:
        return False
    command = Path(args[0]).name.lower()
    if re.fullmatch(r"pythonw?(?:\d+(?:\.\d+)?)?(?:\.exe)?", command):
        if args[1:5] != ["-m", "forven", "lab", "worker"] and not (
            len(args) >= 4 and Path(args[1]).name.lower() in {"forven", "forven.exe"} and args[2:4] == ["lab", "worker"]
        ):
            return False
    elif command not in {"forven", "forven.exe"} or args[1:3] != ["lab", "worker"]:
        return False

    # A copied profile can hold the PID of a perfectly valid worker in a
    # different installation. Match the worker's own root, including the
    # default when the launcher did not set FORVEN_HOME.
    environment = process.environ()
    explicit = environment.get("FORVEN_HOME")
    home = environment.get("USERPROFILE" if os.name == "nt" else "HOME")
    root = Path(explicit or "~/.forven")
    if root.parts and root.parts[0] == "~":
        if not home:
            return False
        root = Path(home).joinpath(*root.parts[1:])
    if home and root.parent == Path(home) and root.name in _LEGACY_HOME_NAMES:
        root = Path(home) / ".forven"
    if not root.is_absolute():
        root = Path(process.cwd()) / root
    return root.is_absolute() and root.resolve() == FORVEN_HOME.resolve()


def stop_profile_lab_workers() -> int:
    """Stop only verified workers recorded in the current profile."""
    meta = get_lab_meta(LAB_WORKER_STATUS_META_KEY, {})
    meta = meta if isinstance(meta, dict) else {}
    pid_candidates: set[int] = set()
    for candidate in (meta.get("pid"), meta.get("active_pid"), read_service_pid(_lab_worker_pid_path())):
        try:
            pid_candidates.add(int(candidate))
        except (TypeError, ValueError, OverflowError):
            continue

    stopped = 0
    for pid in sorted(pid_candidates):
        if pid <= 1 or pid == os.getpid():
            continue
        try:
            process = psutil.Process(pid)
            if not is_profile_lab_worker(process):
                continue
        except (psutil.Error, OSError, ValueError, OverflowError):
            continue
        try:
            process.terminate()
            process.wait(timeout=3)
            stopped += 1
        except psutil.TimeoutExpired:
            try:
                process.kill()
                process.wait(timeout=3)
                stopped += 1
            except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied):
                continue
        except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied):
            continue
    return stopped


def quiesce_regime_lab(*, reason: str = "feature_dormant") -> dict[str, int]:
    """Force Regime Lab into a dormant, non-running state without deleting data."""
    init_lab_db()

    config = _normalize_orchestrator_config()
    config["enabled"] = False
    config["auto_start_worker"] = False
    set_lab_meta(ORCHESTRATOR_CONFIG_META_KEY, config)

    status = _normalize_orchestrator_status()
    status["state"] = "paused"
    status["next_run_at"] = None
    status["pending_model_job_id"] = None
    status["pending_segments_job_id"] = None
    status["pending_matrix_job_id"] = None
    status["last_error"] = reason
    set_lab_meta(ORCHESTRATOR_STATUS_META_KEY, status)

    program_id = str(config.get("program_id") or status.get("program_id") or "").strip()
    if program_id:
        program = get_regime_program(program_id)
        if program is not None:
            update_regime_program(program.id, status="paused")

    failed_jobs = 0
    while True:
        jobs = list_lab_jobs(states=[LabJobState.QUEUED, LabJobState.RUNNING], limit=500)
        if not jobs:
            break
        for job in jobs:
            updated = set_lab_job_state(
                job.id,
                state=LabJobState.FAILED,
                error_json={"error": reason, "reason": "Regime Lab is dormant"},
                progress_json={"phase": "dormant"},
                expected_claim=job,
            )
            if updated is not None:
                failed_jobs += 1

    worker_meta = get_lab_meta(LAB_WORKER_STATUS_META_KEY, {})
    normalized_worker_meta = dict(worker_meta) if isinstance(worker_meta, dict) else {}

    stopped_workers = stop_profile_lab_workers()

    normalized_worker_meta["state"] = "stopped"
    normalized_worker_meta["pid"] = None
    normalized_worker_meta["current_job_id"] = None
    normalized_worker_meta["last_error"] = reason
    normalized_worker_meta["heartbeat_at"] = time.time()
    normalized_worker_meta["is_stale"] = True
    set_lab_meta(LAB_WORKER_STATUS_META_KEY, normalized_worker_meta)

    return {
        "failed_jobs": failed_jobs,
        "stopped_workers": stopped_workers,
    }


def ensure_regime_lab_enabled(*, action: str, reason: str = "feature_dormant") -> None:
    if regime_lab_enabled():
        return
    quiesce_regime_lab(reason=reason)
    raise RuntimeError(regime_lab_dormancy_message(action=action))


__all__ = [
    "ensure_regime_lab_enabled",
    "is_profile_lab_worker",
    "quiesce_regime_lab",
    "regime_lab_dormancy_message",
    "stop_profile_lab_workers",
]
