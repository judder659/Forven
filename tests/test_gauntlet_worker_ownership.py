"""API and runtime drivers share durable job handles, not Python thread state."""

from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace
from typing import Any

import pytest

from forven import cpu_priority, scheduler
from forven.db import get_db, kv_set
from forven.gauntlet import engine, settings, worker
from tests.test_pipeline_outcome_integrity import _workflow


def _claimed_worker(monkeypatch: pytest.MonkeyPatch) -> tuple[dict, dict, dict]:
    workflow = _workflow()
    monkeypatch.setattr(worker, "_active", set())
    monkeypatch.setattr(worker._pool, "submit", lambda *_: None)
    result = engine.resume_workflow(workflow["id"], background_steps=True)["last_outcome"]
    step = engine._running_step(workflow["id"])
    assert step and result["background_job_id"] in worker._active
    return workflow, step, result


def _age(step: dict, output: dict) -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE gauntlet_steps SET output_json=?, started_at='2000-01-01' WHERE id=?",
            (json.dumps(output), step["id"]),
        )


def test_runtime_status_does_not_wait_for_worker_settings(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    locks = []

    def capacity() -> int:
        locks.append(worker._lock.locked())
        return 2

    monkeypatch.setattr(engine, "_resolve_gauntlet_drain_workers", capacity)
    assert worker.has_capacity()
    _claimed_worker(monkeypatch)
    assert locks and not any(locks)


def test_setup_failure_is_durable_and_returns_capacity(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow, step, result = _claimed_worker(monkeypatch)

    def fail(_: str) -> None:
        raise RuntimeError("setup failed")

    monkeypatch.setattr(cpu_priority, "lower_thread_priority", fail)
    worker._execute(result["background_job_id"], workflow, step, lambda *_: pytest.fail("must not run"))
    assert worker.runtime_status()["active_steps"] == 0
    outcome = engine.resume_workflow(workflow["id"])["last_outcome"]
    assert outcome["status"] == "blocked_runtime"
    assert outcome["merit"] is False and outcome["retryable"]
    assert outcome["message"] == "setup failed"


def test_startup_reaper_preserves_active_local_job(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, step, result = _claimed_worker(monkeypatch)
    _age(step, result)
    assert engine.recover_stale_running_steps(stale_after_minutes=1, refund_restart_attempt=True) == {
        "blocked_runtime": 0,
    }


def test_immediate_restart_refunds_a_confirmed_interrupted_worker_once(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow, step, original = _claimed_worker(monkeypatch)
    # Simulate the same PID being reused before the one-minute startup scan.
    worker._active.clear()
    original["owner_created_at"] -= 60
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_steps SET output_json=? WHERE id=?", (json.dumps(original), step["id"]))
    assert engine.recover_stale_running_steps(stale_after_minutes=1, refund_restart_attempt=True) == {
        "blocked_runtime": 1, "attempts_refunded": 1,
    }
    assert engine.recover_stale_running_steps(stale_after_minutes=1, refund_restart_attempt=True) == {
        "blocked_runtime": 0,
    }
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_steps SET updated_at='2000-01-01' WHERE id=?", (step["id"],))
    assert engine.requeue_retryable_blocked_steps() == 1
    resumed = engine.resume_workflow(workflow["id"], background_steps=True)["last_outcome"]
    assert resumed["background_job_id"] != original["background_job_id"]
    assert resumed["background_attempt"] == original["background_attempt"]


@pytest.mark.parametrize("identity", ["legacy", "stale_attempt", "invalid_birth"])
def test_immediate_restart_leaves_a_fresh_unidentified_claim_alone(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, identity: str,
) -> None:
    workflow, step, original = _claimed_worker(monkeypatch)
    worker._active.clear()
    if identity == "legacy":
        for key in ("owner_pid", "owner_created_at", "dispatched_at"):
            original.pop(key)
    elif identity == "stale_attempt":
        original["background_attempt"] -= 1
        original["owner_created_at"] -= 60
    else:
        original["owner_created_at"] = False
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_steps SET output_json=? WHERE id=?", (json.dumps(original), step["id"]))
    assert engine.recover_stale_running_steps(stale_after_minutes=1, refund_restart_attempt=True) == {
        "blocked_runtime": 0,
    }
    assert engine._running_step(workflow["id"])["id"] == step["id"]


@pytest.mark.parametrize("owner", ["running", "pid_reused", "expired"])
def test_polling_across_processes_honours_identity_and_budget(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, owner: str,
) -> None:
    workflow, step, result = _claimed_worker(monkeypatch)
    assert result["owner_pid"] == os.getpid()
    assert result["owner_created_at"] > 0
    assert result["dispatched_at"] <= time.time()
    worker._active.clear()
    result["owner_pid"] += 100
    owner_start = result["owner_created_at"] + (1 if owner == "pid_reused" else 0)
    if owner == "expired":
        result["dispatched_at"] -= worker.STEP_BUDGET_SECONDS + 600
    process = SimpleNamespace(create_time=lambda: owner_start, status=lambda: "running")
    fake_psutil = SimpleNamespace(Process=lambda pid: process, STATUS_ZOMBIE="zombie")
    monkeypatch.setattr(worker, "psutil", fake_psutil)
    _age(step, result)
    if owner == "running":
        assert engine.recover_stale_running_steps(stale_after_minutes=1)["blocked_runtime"] == 0
        assert engine.resume_workflow(workflow["id"])["last_outcome"] == result
    else:
        outcome = engine.resume_workflow(workflow["id"])["last_outcome"]
        assert outcome["status"] == "blocked_runtime" and outcome["merit"] is False


def test_reaper_losing_to_just_committed_result_leaves_it_pollable(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow, step, result = _claimed_worker(monkeypatch)
    _age(step, result)

    def finish(_: dict[str, Any]) -> bool:
        worker._execute(result["background_job_id"], workflow, step, lambda *_: {"status": "passed"})
        return False

    monkeypatch.setattr(worker, "job_is_active", finish)
    assert engine.recover_stale_running_steps()["blocked_runtime"] == 0
    assert engine.resume_workflow(workflow["id"])["last_outcome"]["status"] == "passed"


@pytest.mark.parametrize("setting, expected", [(7, 7), ("12", 12), (False, 30), ("bad", 30), (0, 30)])
def test_scheduler_and_snapshot_share_live_stale_timeout(
    forven_db: object, setting: object, expected: int,
) -> None:
    kv_set("forven:settings", {"gauntlet_step_stale_minutes": 55})
    kv_set("forven:pipeline:settings", {"gauntlet_step_stale_minutes": setting})
    assert scheduler._load_runtime_task_timeout_settings()["gauntlet_stale_minutes"] == expected
    assert settings.build_settings_snapshot()["workflow"]["step_stale_minutes"] == expected
