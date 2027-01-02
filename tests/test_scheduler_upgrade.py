"""Scheduler upgrades and edits against a disposable database, without running any jobs."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from forven import db, scheduler


def _jobs() -> dict[str, dict]:
    return {job["id"]: job for job in scheduler.get_jobs()}


def test_restoring_one_missing_default_preserves_other_job_definitions_and_claims(forven_db: Path) -> None:
    scheduler.seed_forven_jobs()
    with db.get_db() as conn:
        conn.execute("DELETE FROM scheduler_jobs WHERE id='forven-testing-cycle'")
        conn.execute(
            """UPDATE scheduler_jobs SET enabled=0,schedule_expr='1800000',name='Custom schedule'
               WHERE id IN ('forven-strategy-creation','forven-data-sla-collector')""",
        )
        conn.execute(
            """UPDATE scheduler_jobs SET running_since=datetime('now'),last_status='error',last_error='read failed',
                   last_run_at=datetime('now','-1 day'),next_run_at=datetime('now','+4 days')
               WHERE id='forven-weekly-review'""",
        )
    before = _jobs()
    assert scheduler.reconcile_forven_jobs() == {"removed": 0, "added": 1}
    after = _jobs()
    assert after.pop("forven-testing-cycle")["enabled"] == 1
    assert before == after
    assert scheduler.reconcile_forven_jobs() == {"removed": 0, "added": 0}


def test_unset_and_corrupt_timers_recover_without_dispatching_a_catchup_burst(forven_db: Path) -> None:
    scheduler.seed_forven_jobs()
    with db.get_db() as conn:
        conn.execute("UPDATE scheduler_jobs SET next_run_at=NULL WHERE id='forven-weekly-review'")
        conn.execute("UPDATE scheduler_jobs SET next_run_at='old format' WHERE id='forven-testing-cycle'")
        conn.execute("UPDATE scheduler_jobs SET next_run_at=NULL,enabled=0 WHERE id='forven-strategy-creation'")
    started = datetime.now(timezone.utc)
    scheduler.reconcile_forven_jobs()
    jobs = _jobs()
    for key in ("forven-weekly-review", "forven-testing-cycle"):
        assert datetime.fromisoformat(jobs[key]["next_run_at"]) > started
    assert jobs["forven-strategy-creation"]["enabled"] == 0
    scheduler.reconcile_forven_jobs()
    assert _jobs() == jobs


def test_legacy_running_timestamp_does_not_allow_two_claims(forven_db: Path) -> None:
    scheduler.add_job("test", "Research", "interval", "60000", "noop")
    now = datetime(2026, 1, 11, 12, tzinfo=timezone.utc)
    with db.get_db() as conn:
        conn.execute("UPDATE scheduler_jobs SET running_since='2026-01-11 11:59:55' WHERE id='test'")
    assert not scheduler._try_mark_job_running("test", now, stale_seconds=60)
    assert scheduler._try_mark_job_running("test", now + timedelta(minutes=2), stale_seconds=60)


def test_auto_cadence_change_waits_for_the_current_due_slot(forven_db: Path) -> None:
    job_id = "forven-testing-cycle"
    scheduler.add_job(job_id, "Test", "interval", "60000", "noop")
    db.kv_set("forven:settings", {"throughput_auto_scheduler_control": True, "testing_interval_minutes": 7})
    assert scheduler._try_mark_job_running(job_id, datetime.now(timezone.utc))
    active = _jobs()[job_id]
    assert scheduler.apply_runtime_scheduler_overrides() == 0
    assert _jobs()[job_id] == active
    with db.get_db() as conn:
        conn.execute("UPDATE scheduler_jobs SET running_since=NULL WHERE id=?", (job_id,))
    assert scheduler.apply_runtime_scheduler_overrides() == 1
    assert _jobs()[job_id]["schedule_expr"] == str(7 * 60 * 1000)


def test_reset_scheduler_timers_preserves_custom_definitions(forven_db: Path) -> None:
    scheduler.add_job("forven-testing-cycle", "Test", "interval", "720000", "noop")
    scheduler.add_job("local", "Local", "interval", "60000", "noop")
    with db.get_db() as conn:
        conn.execute("UPDATE scheduler_jobs SET enabled=0 WHERE id='forven-testing-cycle'")
        conn.execute("UPDATE scheduler_jobs SET next_run_at=datetime('now','-1 day')")
    db.factory_reset([key for key in db.FACTORY_RESET_CATEGORIES if key != "scheduler_jobs"])
    jobs = _jobs()
    assert not jobs["forven-testing-cycle"]["enabled"]
    assert jobs["forven-testing-cycle"]["schedule_expr"] == "720000"
    assert datetime.fromisoformat(jobs["local"]["next_run_at"]) > datetime.now(timezone.utc)


@pytest.mark.parametrize("enabled", [False, True])
def test_collector_migration_preserves_a_renamed_funding_job(forven_db: Path, enabled: bool) -> None:
    scheduler.seed_forven_jobs()
    job_id = "forven-data-hl-venue-collect"
    with db.get_db() as conn:
        conn.execute(
            "UPDATE scheduler_jobs SET name='Offline source', enabled=?, schedule_expr='7200000' WHERE id=?",
            (enabled, job_id),
        )
        conn.execute("DELETE FROM scheduler_jobs WHERE id='forven-testing-cycle'")
    before = _jobs()[job_id]
    assert scheduler.migrate_data_sla_collector() is False
    assert scheduler.reconcile_forven_jobs()["added"] == 1
    assert scheduler.migrate_data_sla_collector() is False
    assert _jobs()[job_id] == before


@pytest.mark.parametrize("setting", ["manual", "hourly", "disabled", "claimed", "legacy"])
def test_legacy_scanner_migration_preserves_operator_intervals_and_claims(forven_db: Path, setting: str) -> None:
    job_id = "forven-scanner-hourly"
    scheduler.add_job(job_id, "Scanner", "interval", "3600000", "scanner")
    if setting == "manual":
        db.kv_set("forven:settings", {"throughput_auto_scheduler_control": False})
    if setting == "hourly":
        db.kv_set("forven:settings", {"scanner_execution_interval_minutes": 60})
    if setting == "disabled":
        scheduler.enable_job(job_id, False)
    if setting == "claimed":
        assert scheduler._try_mark_job_running(job_id, datetime.now(timezone.utc))
    before = _jobs()[job_id]
    changed = scheduler.migrate_legacy_scanner_cadence()
    after = _jobs()[job_id]
    if setting == "legacy":
        assert changed and after["schedule_expr"] == "300000"
        assert after["name"] == before["name"]
        due = datetime.fromisoformat(after["next_run_at"])
        assert (due.timestamp() - scheduler._BAR_ALIGN_OFFSET_SECONDS) % 300 == 0
    else:
        assert not changed and after == before


@pytest.fixture
def schedules(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from forven.routers.ops import router

    scheduler.add_job("forven-scanner-signal", "Scan", "interval", "60000", "noop")
    monkeypatch.setenv("FORVEN_API_KEY", "fixture")
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "operator")
    connect = db._connect_db

    def short_wait(timeout: float, isolation_level: str | None = "") -> sqlite3.Connection:
        return connect(timeout=0.05, isolation_level=isolation_level)

    monkeypatch.setattr(db, "_connect_db", short_wait)
    app = FastAPI()
    app.include_router(router)
    return TestClient(app, headers={"x-api-key": "fixture", "x-operator-key": "operator"})


def test_one_schedules_save_updates_cadence_and_enablement_atomically(schedules: TestClient) -> None:
    with schedules as client:
        response = client.patch("/api/scheduler/forven-scanner-signal", json={
            "schedule_type": "interval", "schedule_expr": "300000", "enabled": False,
        })
    assert response.status_code == 200
    saved = _jobs()["forven-scanner-signal"]
    assert saved["schedule_expr"] == "300000" and not saved["enabled"]
    assert saved["next_run_at"] == response.json()["next_run_at"]
    due = datetime.fromisoformat(saved["next_run_at"])
    assert (due.timestamp() - scheduler._BAR_ALIGN_OFFSET_SECONDS) % 300 == 0


@pytest.mark.parametrize("interval", ["0", "-60000"])
def test_nonpositive_interval_is_rejected_without_changing_the_job(schedules: TestClient, interval: str) -> None:
    before = _jobs()
    with schedules as client:
        response = client.patch("/api/scheduler/forven-scanner-signal", json={"schedule_expr": interval})
    assert response.status_code == 400
    assert _jobs() == before


@pytest.mark.parametrize("cadence", [{}, {"schedule_type": "interval", "schedule_expr": "invalid"}])
def test_operator_can_disable_an_unreadable_legacy_schedule(schedules: TestClient, cadence: dict) -> None:
    with db.get_db() as conn:
        conn.execute("UPDATE scheduler_jobs SET schedule_expr='invalid' WHERE id='forven-scanner-signal'")
    with schedules as client:
        response = client.patch("/api/scheduler/forven-scanner-signal", json={"enabled": False, **cadence})
    assert response.status_code == 200
    assert not _jobs()["forven-scanner-signal"]["enabled"]


def test_schedules_reports_a_managed_interval_instead_of_losing_the_edit(schedules: TestClient) -> None:
    before = _jobs()
    db.kv_set("forven:settings", {"throughput_auto_scheduler_control": True, "scanner_signal_interval_minutes": 5})
    with schedules as client:
        response = client.patch("/api/scheduler/forven-scanner-signal", json={"schedule_expr": "420000"})
        assert response.status_code == 409
        assert "throughput" in response.json()["detail"].lower()
        assert _jobs() == before
        db.kv_set("forven:settings", {"throughput_auto_scheduler_control": False})
        response = client.patch("/api/scheduler/forven-scanner-signal", json={"schedule_expr": "420000"})
        assert response.status_code == 200
        assert scheduler.apply_runtime_scheduler_overrides() == 0
    assert _jobs()["forven-scanner-signal"]["schedule_expr"] == "420000"


@pytest.mark.parametrize("replacement", [False, True])
def test_edit_during_a_run_releases_only_the_original_lock(
    schedules: TestClient, monkeypatch: pytest.MonkeyPatch, replacement: bool,
) -> None:
    job_id = "forven-scanner-signal"
    monkeypatch.setattr(scheduler, "run_job", AsyncMock(return_value=("ok", None)))
    monkeypatch.setattr(scheduler, "is_autonomy_paused", lambda: False)
    db.kv_set("forven:settings", {"throughput_auto_scheduler_control": False})
    with db.get_db() as conn:
        conn.execute("UPDATE scheduler_jobs SET next_run_at=datetime('now','-1 minute')")
    assert scheduler._try_mark_job_running(job_id, datetime.now(timezone.utc))
    active = _jobs()[job_id]
    with schedules as client:
        assert client.patch(f"/api/scheduler/{job_id}", json={"enabled": True}).status_code == 200
        assert _jobs()[job_id] == active
        assert client.patch(f"/api/scheduler/{job_id}", json={"schedule_expr": "420000"}).status_code == 200
    edited = _jobs()[job_id]
    assert edited["running_since"] == active["running_since"]
    if replacement:
        edited["running_since"] = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
        with db.get_db() as conn:
            conn.execute("UPDATE scheduler_jobs SET running_since=?", (edited["running_since"],))
    else:
        edited["running_since"] = None
    assert not asyncio.run(scheduler._execute_claimed_scheduler_job({**active, "_scheduled_due": active["next_run_at"]}))
    assert _jobs()[job_id] == edited
