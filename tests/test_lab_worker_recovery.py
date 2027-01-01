"""Exercise Regime Lab restart and lease handoffs without running a real workload."""
from __future__ import annotations

from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import socket
import sqlite3
import threading
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psutil
import pytest

from forven import health_monitor, lab_db, lab_dormancy, lab_orchestrator, lab_worker_service as worker
from forven.lab_models import LabJobState


@pytest.fixture
def isolated_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "FORVEN_HOME", tmp_path)
    monkeypatch.setattr(lab_dormancy, "FORVEN_HOME", tmp_path)
    monkeypatch.setenv("FORVEN_ENABLE_REGIME_LAB", "1")
    monkeypatch.setattr(worker, "maybe_enqueue_due_continuous_cycle", lambda: None)
    monkeypatch.setattr(worker, "_check_resource_gate", lambda **_: {"action": "full", "effective_matrix_workers": 1})
    monkeypatch.setattr(worker, "_cpu_gate_skip_since", None)


@pytest.mark.parametrize("source", ["dormancy", "health"])
@pytest.mark.parametrize("identity", ["other_profile", "other_command", "unverified", "worker"])
def test_worker_cleanup_only_stops_the_recorded_lab_worker_in_this_profile(
    isolated_worker: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, identity: str,
) -> None:
    pid = 12345
    args = ["python3", "-m", "forven", "lab", "worker", "--poll-seconds", "5"]
    if identity == "other_command":
        args = ["python3", "-m", "pytest", "tests/test_lab_worker_service.py"]
    profile = tmp_path / "other" if identity == "other_profile" else tmp_path
    process = SimpleNamespace(
        pid=pid, info={"cmdline": args}, cmdline=Mock(return_value=args),
        environ=Mock(return_value={"FORVEN_HOME": str(profile)}),
        status=Mock(return_value=psutil.STATUS_RUNNING), is_running=Mock(return_value=True),
        terminate=Mock(), kill=Mock(), wait=Mock(),
    )
    if identity == "unverified":
        process.cmdline.side_effect = psutil.AccessDenied(pid)
    path = worker._pid_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(pid))
    lab_db.set_lab_meta(worker.WORKER_STATUS_META_KEY, {"pid": pid, "hostname": socket.gethostname()})
    monkeypatch.setattr(psutil, "Process", lambda _: process)
    monkeypatch.setattr(psutil, "process_iter", lambda *_: [process])
    assert worker._is_pid_alive(pid) is (identity in {"worker", "unverified"})
    if source == "dormancy":
        stopped = lab_dormancy.quiesce_regime_lab()["stopped_workers"]
    else:
        stopped = health_monitor._kill_lab_worker_processes()
    assert stopped == int(identity == "worker")
    assert process.terminate.call_count + process.kill.call_count == stopped


@pytest.mark.parametrize("explicit", [None, "~/.forven", ".forven", ".juddex", ".judex"])
def test_worker_identity_resolves_default_and_legacy_profile_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: str | None,
) -> None:
    monkeypatch.setattr(lab_dormancy, "FORVEN_HOME", tmp_path / ".forven")
    environment = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    if explicit:
        environment["FORVEN_HOME"] = str(tmp_path / explicit) if explicit.startswith(".jud") else explicit
    process = Mock(spec=psutil.Process)
    process.cmdline.return_value = ["python.exe" if os.name == "nt" else "python", "-m", "forven", "lab", "worker"]
    process.environ.return_value = environment
    process.cwd.return_value = str(tmp_path)
    assert lab_dormancy.is_profile_lab_worker(process)


@pytest.mark.parametrize("status", ["queued", "expired", "succeeded"])
def test_worker_restart_after_long_downtime_preserves_the_original_chain(
    isolated_worker: None, monkeypatch: pytest.MonkeyPatch, status: str,
) -> None:
    job = lab_db.enqueue_lab_job(job_type=worker.SEGMENT_BUILD_JOB_TYPE, payload={"cycle_id": "original"})
    if status != "queued":
        assert lab_db.claim_next_lab_job(worker_id="previous").id == job.id
    if status == "expired":
        with lab_db.get_lab_db() as conn:
            conn.execute("UPDATE lab_job_queue SET lease_expires_at='2000-01-01' WHERE id=?", (job.id,))
    if status == "succeeded":
        lab_db.set_lab_job_state(job.id, state=LabJobState.SUCCEEDED, progress_json={"phase": "completed"})
    lab_db.set_lab_meta(lab_orchestrator.ORCHESTRATOR_CONFIG_META_KEY, {"enabled": True})
    lab_db.set_lab_meta(lab_orchestrator.ORCHESTRATOR_STATUS_META_KEY, {
        "state": "queued_segments", "last_cycle_started_at": "2000-01-01T00:00:00+00:00",
        "pending_segments_job_id": job.id,
    })
    finish = Mock(return_value={"status": "ok"})
    monkeypatch.setattr(worker, "run_segment_build_job", finish)
    monkeypatch.setattr(worker, "handle_orchestrator_success", Mock())
    worker.run_lab_worker_loop(worker_id="successor", once=True)
    refreshed = lab_db.get_lab_job(job.id)
    assert refreshed.state == LabJobState.SUCCEEDED
    if status == "succeeded":
        finish.assert_not_called()
        assert refreshed.progress_json == {"phase": "completed"}
    else:
        finish.assert_called_once_with({"cycle_id": "original"})
        assert refreshed.attempts == (2 if status == "expired" else 1)


def test_pre_lease_upgrade_resumes_only_abandoned_running_jobs(isolated_worker: None) -> None:
    # The former table had no worker identity, heartbeat or lease columns.
    with lab_db.get_lab_db() as conn:
        conn.execute("""
            CREATE TABLE lab_job_queue (
                id TEXT PRIMARY KEY, experiment_id TEXT, job_type TEXT NOT NULL, state TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}', attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3, error_json TEXT NOT NULL DEFAULT '{}',
                deadletter_reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                started_at TEXT, completed_at TEXT
            )
        """)
        conn.executemany(
            """INSERT INTO lab_job_queue(id, job_type, state, attempts, created_at, updated_at, started_at)
               VALUES(?, 'model_rebuild', 'running', 1, datetime('now','-2 days'),
                      datetime('now',?), datetime('now','-1 day'))""",
            [("abandoned", "-1 day"), ("recent", "-1 second")],
        )
    lab_db.init_lab_db()
    assert lab_db.recover_stale_lab_jobs(worker_timeout_seconds=180) == 1
    resumed = lab_db.claim_next_lab_job(worker_id="new")
    assert resumed.id == "abandoned" and resumed.attempts == 2
    assert lab_db.recover_stale_lab_jobs(worker_timeout_seconds=180) == 0
    assert lab_db.get_lab_job("recent").state == LabJobState.RUNNING


def test_recent_heartbeat_from_a_dead_local_worker_does_not_block_restart(
    isolated_worker: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab_db.set_lab_meta(worker.WORKER_STATUS_META_KEY, {
        "state": "running", "pid": 12345, "hostname": socket.gethostname(), "heartbeat_at": time.time(),
    })
    monkeypatch.setattr(worker, "_is_pid_alive", lambda _: False)
    assert worker.get_lab_worker_status()["active"] is False


@pytest.mark.parametrize("stage", ["starting", "stopped"])
def test_status_write_error_never_strands_the_worker_lock(
    isolated_worker: None, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    def status(**values: Any) -> None:
        if values["state"] == stage:
            raise sqlite3.OperationalError("status temporarily unavailable")

    monkeypatch.setattr(worker, "_write_worker_status", status)
    with pytest.raises(sqlite3.OperationalError, match="temporarily unavailable"):
        worker.run_lab_worker_loop(worker_id="first", once=True)
    try:
        assert worker.acquire_pid_lock()
    finally:
        worker.release_pid_lock()


def test_two_stale_pid_checks_cannot_start_duplicate_workers(
    isolated_worker: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = worker._pid_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("12345")
    checking = threading.Event()
    resume = threading.Event()

    def dead(_: int) -> bool:
        if not checking.is_set():
            checking.set()
            assert resume.wait(10)
        return False

    monkeypatch.setattr(worker, "_is_pid_alive", dead)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(worker.acquire_pid_lock)
            try:
                assert checking.wait(10)
                second = worker.acquire_pid_lock()
            finally:
                resume.set()
            assert first.result(timeout=10) is True
            assert second is False
    finally:
        worker.release_pid_lock()


@pytest.mark.parametrize("change", ["heartbeat", "complete"])
def test_stale_recovery_respects_an_intervening_heartbeat_or_completion(
    isolated_worker: None, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    job = lab_db.enqueue_lab_job(job_type="model_rebuild")
    assert lab_db.claim_next_lab_job(worker_id="current").id == job.id
    with lab_db.get_lab_db() as conn:
        conn.execute("UPDATE lab_job_queue SET lease_expires_at='2000-01-01' WHERE id=?", (job.id,))
    original = lab_db._execute_lab_write

    def interleave(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        if "UPDATE lab_job_queue" in sql:
            monkeypatch.setattr(lab_db, "_execute_lab_write", original)
            if change == "heartbeat":
                lab_db.heartbeat_lab_job(job.id, worker_id="current")
            else:
                lab_db.set_lab_job_state(job.id, state=LabJobState.SUCCEEDED)
        return original(conn, sql, params)

    monkeypatch.setattr(lab_db, "_execute_lab_write", interleave)
    assert lab_db.recover_stale_lab_jobs() == 0
    expected = LabJobState.RUNNING if change == "heartbeat" else LabJobState.SUCCEEDED
    assert lab_db.get_lab_job(job.id).state == expected
    assert all(event["event_type"] != "requeued_stale" for event in lab_db.list_lab_job_events(job.id))


@pytest.mark.parametrize("outcome", ["success", "failed", "aborted"])
@pytest.mark.parametrize("successor", ["other", "same-id"])
def test_late_result_cannot_finish_a_reclaimed_job_or_advance_the_chain(
    isolated_worker: None, monkeypatch: pytest.MonkeyPatch, outcome: str, successor: str,
) -> None:
    job = lab_db.enqueue_lab_job(job_type=worker.MODEL_REBUILD_JOB_TYPE)
    first = lab_db.claim_next_lab_job(worker_id="same-id")
    success, failure = Mock(), Mock()
    monkeypatch.setattr(worker, "handle_orchestrator_success", success)
    monkeypatch.setattr(worker, "handle_orchestrator_failure", failure)

    def finish_after_handoff(payload: dict) -> dict:
        with lab_db.get_lab_db() as conn:
            conn.execute("UPDATE lab_job_queue SET lease_expires_at='2000-01-01' WHERE id=?", (job.id,))
        assert lab_db.recover_stale_lab_jobs() == 1
        assert lab_db.claim_next_lab_job(worker_id=successor).id == first.id
        if outcome == "failed":
            raise RuntimeError("old result")
        if outcome == "aborted":
            raise worker.JobAbortedError("old task")
        return {"status": "ok"}

    monkeypatch.setattr(worker, "run_model_rebuild_job", finish_after_handoff)
    worker.process_claimed_lab_job(worker_id="same-id", job_id=job.id)
    refreshed = lab_db.get_lab_job(job.id)
    assert refreshed.state == LabJobState.RUNNING and refreshed.claimed_by == successor
    assert refreshed.attempts == first.attempts + 1
    success.assert_not_called()
    failure.assert_not_called()


def test_worker_status_error_cannot_undo_successful_lab_work(
    isolated_worker: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = lab_db.enqueue_lab_job(job_type=worker.MODEL_REBUILD_JOB_TYPE)
    assert lab_db.claim_next_lab_job(worker_id="first").id == job.id
    monkeypatch.setattr(worker, "run_model_rebuild_job", lambda _: {"status": "ok"})
    failure = Mock()
    monkeypatch.setattr(worker, "handle_orchestrator_failure", failure)
    monkeypatch.setattr(worker, "_write_worker_status", Mock(side_effect=[None, sqlite3.OperationalError("busy"), None]))
    worker.process_claimed_lab_job(worker_id="first", job_id=job.id)
    assert lab_db.get_lab_job(job.id).state == LabJobState.SUCCEEDED
    failure.assert_not_called()


@pytest.mark.parametrize("current", [True, False])
def test_matrix_progress_keeps_only_its_own_worker_healthy(
    isolated_worker: None, monkeypatch: pytest.MonkeyPatch, current: bool,
) -> None:
    job = lab_db.enqueue_lab_job(job_type=worker.MATRIX_JOB_TYPE)
    claim = lab_db.claim_next_lab_job(worker_id="worker")
    assert claim.id == job.id
    lab_db.set_lab_meta(worker.WORKER_STATUS_META_KEY, {
        "state": "running", "worker_id": "worker", "pid": 12345, "hostname": socket.gethostname(),
        "heartbeat_at": time.time() - 3600, "current_job_id": job.id if current else "replacement",
    })
    monkeypatch.setattr(worker, "_is_pid_alive", lambda _: True)
    lab_db.heartbeat_lab_job(
        job.id, worker_id="worker", expected_claim=claim, progress_json={"phase": "matrix", "completed_steps": 42},
    )
    assert worker.get_lab_worker_status()["active"] is current
    assert (health_monitor.check_lab_worker().state == health_monitor.State.GREEN) is current
    assert lab_db.get_lab_job(job.id).progress_json["completed_steps"] == 42
