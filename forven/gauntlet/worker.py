"""Bounded, restart-aware execution of expensive gauntlet steps."""

from __future__ import annotations

import importlib
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from uuid import uuid4

import psutil

from forven.gauntlet.queries import ACTIVE_STEP_SQL, ACTIVE_WORKFLOW_SQL

log = logging.getLogger(__name__)
STEP_BUDGET_SECONDS = 1200.0  # below the 30-minute stale lease; worker sublimits remain
_lock = threading.Lock()
_active: set[str] = set()
_REPLAY_PREFIX = "paper-recheck-"
_yield_to_gauntlet = False
_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="gauntlet-step")


_attempt: ContextVar[dict[str, Any] | None] = ContextVar("gauntlet_attempt", default=None)


@contextmanager
def validation_attempt(step: dict[str, Any], job_id: str | None = None) -> Iterator[None]:
    """Carry the exact dispatch through threaded and synchronous validation adapters."""
    token = _attempt.set({
        "step_id": step["id"], "attempt": step["attempt_count"], "background_job_id": job_id,
        "step_key": step.get("step_key"),
        # Poll heartbeats move started_at for background jobs. Those have a
        # unique job ID; inline runs must also bind their dispatch timestamp.
        "started_at": None if job_id else step.get("started_at"),
    } if step.get("id") and step.get("attempt_count") else None)
    try:
        yield
    finally:
        _attempt.reset(token)


def current_attempt() -> dict[str, Any] | None:
    return _attempt.get()


def attempt_is_current(conn: sqlite3.Connection, claim: dict[str, Any], strategy_id: str) -> bool:
    """Check inside the result's write transaction so cancellation cannot slip in."""
    return conn.execute(
        f"""SELECT 1 FROM gauntlet_steps st JOIN gauntlet_workflows w ON w.id=st.workflow_id
            JOIN strategies s ON s.id=w.strategy_id
            WHERE st.id=? AND st.status='running' AND st.attempt_count=?
              AND json_valid(st.output_json) AND json_extract(st.output_json, '$.background_job_id') IS ?
              AND w.strategy_id=? AND w.status='running'
              AND (? IS NULL OR st.started_at IS ?) AND {ACTIVE_WORKFLOW_SQL}""",
        (claim.get("step_id"), claim.get("attempt"), claim.get("background_job_id"), strategy_id,
         claim.get("started_at"), claim.get("started_at")),
    ).fetchone() is not None


def _claim_capacity(limit: int) -> bool:
    """Remember one denied regular turn under _lock, without queueing an attempt."""
    global _yield_to_gauntlet
    available = len(_active) < limit
    _yield_to_gauntlet = (
        not available and limit == 1 and any(job.startswith(_REPLAY_PREFIX) for job in _active)
    )
    return available


def has_capacity(*, for_claim: bool = False) -> bool:
    _resolve_gauntlet_drain_workers = importlib.import_module("forven.gauntlet.engine")._resolve_gauntlet_drain_workers
    limit = _resolve_gauntlet_drain_workers()  # never hold the worker lock across a KV read
    with _lock:
        return _claim_capacity(limit) if for_claim else len(_active) < limit


@contextmanager
def spare_slot(*, first_in_pass: bool = True, extra: bool = False) -> Iterator[bool]:
    """Use idle capacity without starving regular claims on a single worker.

    The scheduler can start private replay before every Gauntlet tick. If
    another claim waited behind this replay, stop the batch and yield the next
    dispatch to the regular queue. Idle and multi-worker profiles still drain
    a full batch. Never interrupt an in-flight job.
    """
    global _yield_to_gauntlet
    limit = importlib.import_module("forven.gauntlet.engine")._resolve_gauntlet_drain_workers()
    token = f"{_REPLAY_PREFIX}{uuid4().hex}"
    with _lock:
        waiting = _yield_to_gauntlet and limit == 1
        if (first_in_pass and not extra) or limit > 1:
            _yield_to_gauntlet = False
        available = not waiting and len(_active) < limit
        # The helper can acquire its slot before the primary or outlive it.
        # Reserve ordinary capacity whenever a second replay would start.
        replays = sum(job.startswith(_REPLAY_PREFIX) for job in _active)
        if extra or replays:
            available = available and replays < 2 and limit >= 3 and len(_active) < limit - 1
        if available:
            _active.add(token)
    try:
        yield available
    finally:
        if available:
            with _lock:
                _active.discard(token)


def runtime_status() -> dict[str, Any]:
    with _lock:
        return {"active_steps": len(_active), "step_budget_seconds": STEP_BUDGET_SECONDS}


def _output(step: dict[str, Any]) -> dict[str, Any]:
    try:
        output = json.loads(step.get("output_json") or "{}")
        return output if isinstance(output, dict) else {}
    except (TypeError, ValueError):
        return {}


def process_owner() -> dict[str, int | float]:
    """Persist process birth time alongside the PID to guard against PID reuse."""
    return {"owner_pid": os.getpid(), "owner_created_at": psutil.Process().create_time(), "dispatched_at": time.time()}


def _running(job_id: str, attempt: int) -> dict[str, Any]:
    return {
        "status": "running", "background_job_id": job_id, "background_attempt": attempt,
        **process_owner(), "message": "Validation is running in a bounded worker",
    }


def job_is_active(output: dict[str, Any]) -> bool:
    """Recognize a runtime-owned job even when this poll runs in the API process."""
    job_id = str(output.get("background_job_id") or "")
    with _lock:
        if job_id in _active:
            return True
    # This process has an authoritative active set. For another process, guard
    # PID reuse and bound reliance on liveness in case its executor has failed.
    # Neither polling nor heartbeating extends this worker budget.
    return output.get("owner_pid") != os.getpid() and owner_is_alive(output, max_age=STEP_BUDGET_SECONDS + 60)


def owner_is_alive(output: dict[str, Any], *, max_age: float | None = None) -> bool:
    """Check an executor's durable process identity without relying on thread state."""
    try:
        pid = int(output.get("owner_pid") or 0)
        age = time.time() - float(output.get("dispatched_at") or 0)
        if pid <= 0 or (max_age is not None and not 0 <= age <= max_age):
            return False
        owner = psutil.Process(pid)
        return (
            owner.create_time() == float(output.get("owner_created_at") or 0)
            and owner.status() != psutil.STATUS_ZOMBIE
        )
    except (TypeError, ValueError, OverflowError, psutil.NoSuchProcess, psutil.ZombieProcess):
        return False
    except psutil.AccessDenied:
        # Do not duplicate a possibly live job on a protected OS process.
        return True


def _execute(
    job_id: str, workflow: dict[str, Any], step: dict[str, Any],
    adapter: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
) -> None:
    try:
        try:
            work_budget = importlib.import_module("forven.work_budget").work_budget
            # Setup can fail too. It must release capacity and publish a retryable outcome.
            importlib.import_module("forven.cpu_priority").lower_thread_priority("gauntlet")
            with work_budget(time.monotonic() + STEP_BUDGET_SECONDS), validation_attempt(step, job_id):
                # An operator can move a strategy while this job waits for a
                # thread. Recheck before invoking even the first adapter.
                with importlib.import_module("forven.db").get_db() as conn:
                    if not attempt_is_current(conn, current_attempt() or {}, workflow["strategy_id"]):
                        return
                outcome = adapter(workflow, step)
        except Exception as exc:
            outcome = {
                "status": "blocked_runtime", "retryable": True, "merit": False,
                "message": str(exc), "runner_error": True,
            }
        if not isinstance(outcome, dict) or not outcome.get("status"):
            outcome = {"status": "blocked_runtime", "retryable": True, "message": "Worker returned no explicit outcome"}
        # Results survive a process restart, but only the active attempt may
        # publish an outcome. Cancellation/retry must invalidate late writers.
        with importlib.import_module("forven.db").get_db() as conn:
            conn.execute(
                f"""INSERT INTO gauntlet_artifacts
                   (workflow_id, step_id, artifact_type, artifact_key, payload_json, created_at)
                   SELECT workflow_id, id, 'background_outcome', ?, ?, datetime('now')
                   FROM gauntlet_steps WHERE id=? AND status='running' AND attempt_count=?
                   AND json_valid(output_json) AND json_extract(output_json, '$.background_job_id')=?
                   AND {ACTIVE_STEP_SQL}""",
                (job_id, importlib.import_module("forven.gauntlet.store")._json_dumps(outcome), step["id"], step["attempt_count"], job_id),
            )
    except Exception:
        log.exception("Failed to persist background outcome for %s", job_id)
    finally:
        with _lock:
            _active.discard(job_id)


def run_or_poll(
    workflow: dict[str, Any], step: dict[str, Any],
    adapter: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    _resolve_gauntlet_drain_workers = importlib.import_module("forven.gauntlet.engine")._resolve_gauntlet_drain_workers
    get_db = importlib.import_module("forven.db").get_db
    _json_dumps = importlib.import_module("forven.gauntlet.store")._json_dumps
    output = _output(step)
    attempt = int(step["attempt_count"])
    job_id = str(output.get("background_job_id") or "")
    if int(output.get("background_attempt", attempt)) != attempt:
        job_id = ""  # a retry must dispatch fresh work, not poll a failed prior job
    if job_id:
        with get_db() as conn:
            row = conn.execute(
                """SELECT payload_json FROM gauntlet_artifacts WHERE workflow_id=?
                   AND step_id=? AND artifact_type='background_outcome' AND artifact_key=?
                   ORDER BY id DESC LIMIT 1""", (workflow["id"], step["id"], job_id),
            ).fetchone()
        if row:
            return json.loads(row["payload_json"])
        if job_is_active(output):
            return output
        # Completion can land between the first database read and the active-set
        # check. Re-read after observing inactivity before declaring a lost job.
        with get_db() as conn:
            row = conn.execute(
                """SELECT payload_json FROM gauntlet_artifacts WHERE workflow_id=?
                   AND step_id=? AND artifact_type='background_outcome' AND artifact_key=?
                   ORDER BY id DESC LIMIT 1""", (workflow["id"], step["id"], job_id),
            ).fetchone()
        if row:
            return json.loads(row["payload_json"])
        return {
            "status": "blocked_runtime", "retryable": True, "merit": False,
            "message": "Background validation was interrupted before its outcome was persisted; retry the step",
        }

    limit = _resolve_gauntlet_drain_workers()
    with _lock:
        if not _claim_capacity(limit):
            return {
                "status": "blocked_runtime", "retryable": True, "merit": False,
                "reason_code": "validation_in_flight", "message": "Validation worker capacity is occupied",
            }
        job_id = uuid4().hex
        _active.add(job_id)
    try:
        outcome = _running(job_id, attempt)
        # Save the handle BEFORE dispatch. A second caller cannot dispatch the
        # same claim, and a fast worker always has a durable owner to check.
        with get_db() as conn:
            saved = conn.execute(
                f"""UPDATE gauntlet_steps SET output_json=? WHERE id=? AND status='running'
                   AND attempt_count=? AND started_at IS ? AND output_json IS ? AND {ACTIVE_STEP_SQL}""",
                (_json_dumps(outcome), step["id"], step["attempt_count"], step.get("started_at"), step.get("output_json")),
            )
            if not saved.rowcount:
                with _lock:
                    _active.discard(job_id)
                current = conn.execute("SELECT output_json FROM gauntlet_steps WHERE id=?", (step["id"],)).fetchone()
                existing = _output(dict(current)) if current else {}
                return existing if existing.get("background_job_id") else {
                    "status": "running", "message": "Another driver owns this step",
                }
        _pool.submit(_execute, job_id, dict(workflow), dict(step), adapter)
    except Exception:
        with _lock:
            _active.discard(job_id)
        raise
    return outcome
