"""Paper-service flags and the shared scanner must change as a unit."""

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from forven import api_core as core
from forven import db
from forven.api_domains import paper
from forven.control_plane import ops

SETTINGS = "forven:settings"
STATE = "paper_service_state"
BACKUP = "paper_service:test_mode_backup"
JOBS = ("forven-scanner-signal", "forven-scanner-hourly")


@pytest.fixture
def service(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr("forven.config.get_execution_mode", lambda: "paper")
    monkeypatch.setattr("forven.scheduler.apply_runtime_scheduler_overrides", lambda: 0)
    run = Mock(return_value={})
    monkeypatch.setattr("forven.scanner.run_scan", run)
    ops.get_scheduler()
    return run


def _flags() -> tuple:
    with db.get_db() as conn:
        jobs = [tuple(row) for row in conn.execute(
            "SELECT id, enabled FROM scheduler_jobs WHERE id IN (?, ?) ORDER BY id", JOBS,
        )]
    return jobs, *(db.kv_get(key) for key in (STATE, SETTINGS, BACKUP, "scanner_state"))


def _expire() -> str:
    state = db.kv_get(STATE)
    deadline = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    state["high_activity_test_expires_at"] = deadline
    db.kv_set(STATE, state)
    return deadline


@pytest.mark.parametrize("section", ["bot-operations", "risk"])
@pytest.mark.parametrize("unsafe", [False, "false", 0])
def test_settings_refuse_to_route_tests_elsewhere(forven_db: Path, section: str, unsafe: object) -> None:
    before = db.kv_get(SETTINGS)
    with pytest.raises(HTTPException) as failure:
        core.put_settings_section(section, {"paper_test_mode_enabled": True, "paper_test_local_execution_only": unsafe})
    assert failure.value.status_code == 422
    assert "local" in str(failure.value.detail).lower()
    assert db.kv_get(SETTINGS) == before


def test_stale_test_flags_cannot_arm_a_future_session_or_expose_a_false_default(forven_db: Path) -> None:
    assert core.get_settings()["paper_test_local_execution_only"] is True
    legacy = {"paper_test_local_execution_only": False, "paper_test_bypass_gates_enabled": True,
              "paper_test_high_activity_enabled": True}
    db.kv_set(SETTINGS, legacy)
    display = core.get_settings()
    assert display["paper_test_local_execution_only"] is True
    assert display["paper_test_bypass_gates_enabled"] is False
    assert display["paper_test_high_activity_enabled"] is False
    assert db.kv_get(SETTINGS) == legacy
    core.put_settings_section("risk", {"paper_test_mode_enabled": True})
    saved = db.kv_get(SETTINGS)
    assert saved["paper_test_local_execution_only"] is True
    assert saved["paper_test_bypass_gates_enabled"] is False
    assert saved["paper_test_high_activity_enabled"] is False


@pytest.mark.parametrize("field", ["paper_test_bypass_gates_enabled", "paper_test_high_activity_enabled"])
def test_test_only_settings_require_an_active_simulation(forven_db: Path, field: str) -> None:
    with pytest.raises(HTTPException) as failure:
        core.put_settings_section("risk", {field: True})
    assert failure.value.status_code == 422
    assert not db.kv_get(SETTINGS, {}).get(field)


def test_general_settings_cannot_detach_active_test_from_its_backup(service: Mock) -> None:
    paper.start_paper_service(high_activity_test=True, run_scan_now=False)
    before = _flags()
    with pytest.raises(HTTPException) as failure:
        core.put_settings_section("risk", {"paper_test_mode_enabled": False})
    assert failure.value.status_code == 409
    assert "stop" in str(failure.value.detail).lower()
    assert _flags() == before


@pytest.mark.parametrize("operation", ["start", "stop"])
def test_paper_controls_cannot_toggle_shared_live_jobs_or_launch_a_live_scan(
    service: Mock, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    monkeypatch.setattr("forven.config.get_execution_mode", lambda: "live")
    before = _flags()
    with pytest.raises(HTTPException) as failure:
        if operation == "start":
            paper.start_paper_service()
        else:
            paper.stop_paper_service()
    assert failure.value.status_code == 409
    assert "paper" in str(failure.value.detail).lower()
    assert _flags() == before
    service.assert_not_called()


@pytest.mark.parametrize("operation", ["start", "stop", "expire"])
def test_failure_in_last_write_leaves_jobs_settings_and_backup_intact(service: Mock, operation: str) -> None:
    if operation != "start":
        paper.start_paper_service(high_activity_test=True, run_scan_now=False)
    deadline = _expire() if operation == "expire" else ""
    before = _flags()
    with db.get_db() as conn:
        conn.execute("""CREATE TRIGGER reject_paper_state BEFORE INSERT ON kv
            WHEN NEW.key='scanner_state' BEGIN SELECT RAISE(ABORT, 'write failed'); END""")
    with pytest.raises((sqlite3.IntegrityError, HTTPException)):
        if operation == "start":
            paper.start_paper_service(high_activity_test=True)
        elif operation == "stop":
            paper.stop_paper_service()
        else:
            paper._expire_paper_test_settings(deadline)
    assert _flags() == before
    service.assert_not_called()


def test_expiry_checks_deadline_and_cannot_undo_a_renewal(service: Mock) -> None:
    paper.start_paper_service(high_activity_test=True, run_scan_now=False)
    deadline = _expire()
    renewed = paper.start_paper_service(high_activity_test=True, run_scan_now=False)
    before = _flags()
    assert not paper._expire_paper_test_settings(deadline)
    assert not paper._expire_paper_test_settings(renewed["high_activity_test_expires_at"])
    assert _flags() == before


def test_expiry_restores_settings_once_and_preserves_later_risk_edits(service: Mock) -> None:
    core.put_settings_section("risk", {"strict_regime_gating": False, "max_drawdown_pct": 20})
    paper.start_paper_service(high_activity_test=True, run_scan_now=False)
    core.put_settings_section("risk", {"strict_regime_gating": True, "max_drawdown_pct": 12})
    deadline = _expire()
    assert paper._expire_paper_test_settings(deadline)
    assert not paper._expire_paper_test_settings(deadline)
    restored = db.kv_get(SETTINGS)
    assert restored["paper_test_mode_enabled"] is False
    assert restored["paper_test_bypass_gates_enabled"] is False
    assert restored["paper_test_high_activity_enabled"] is False
    assert restored["paper_test_local_execution_only"] is True
    assert restored["max_drawdown_pct"] == 12
    assert restored["strict_regime_gating"] is True
    assert db.kv_get(STATE)["high_activity_test_expired_at"]
    assert db.kv_get(STATE)["running"] is True
    assert not db.kv_get(BACKUP)
    assert db.kv_get("scanner_state")["paper_test_warning"] is None


def test_service_stop_without_disabling_the_test_keeps_the_simulation_warning(service: Mock) -> None:
    paper.start_paper_service(high_activity_test=True, run_scan_now=False)
    paper.stop_paper_service(disable_test_mode=False)
    assert db.kv_get(SETTINGS)["paper_test_mode_enabled"]
    assert db.kv_get(STATE)["high_activity_test"]
    assert db.kv_get("scanner_state")["paper_test_mode"] is True
    assert db.kv_get("scanner_state")["paper_test_warning"]


def test_missing_scanner_job_is_an_actionable_failure_before_activation(service: Mock) -> None:
    with db.get_db() as conn:
        conn.execute("DELETE FROM scheduler_jobs WHERE id=?", (JOBS[1],))
    before = _flags()
    with pytest.raises(HTTPException) as failure:
        paper.start_paper_service(high_activity_test=True)
    assert failure.value.status_code == 503
    assert "scheduler" in str(failure.value.detail).lower()
    assert _flags() == before
    service.assert_not_called()


def test_timed_scan_cadence_respects_manual_schedules_and_restores_on_expiry(service: Mock) -> None:
    core.put_settings_section("bot-operations", {"throughput_auto_scheduler_control": False})
    with db.get_db() as conn:
        conn.execute("UPDATE scheduler_jobs SET schedule_expr='900000' WHERE id IN (?, ?)", JOBS)
        conn.execute("UPDATE scheduler_jobs SET schedule_expr='1800000' WHERE id='forven-testing-cycle'")

    def intervals() -> dict[str, str]:
        with db.get_db() as conn:
            return dict(conn.execute(
                "SELECT id, schedule_expr FROM scheduler_jobs WHERE id IN (?, ?, 'forven-testing-cycle')", JOBS,
            ).fetchall())

    previous = intervals()
    paper.start_paper_service(high_activity_test=True, run_scan_now=False)
    assert intervals() == {**previous, JOBS[0]: "60000", JOBS[1]: "60000"}
    assert db.kv_get(SETTINGS)["throughput_auto_scheduler_control"] is False
    assert paper._expire_paper_test_settings(_expire())
    assert intervals() == previous


def test_renewal_preserves_tighter_filters_and_manual_job_changes(service: Mock) -> None:
    paper.start_paper_service(high_activity_test=True, run_scan_now=False)
    core.put_settings_section("risk", {"strict_regime_gating": True})
    with db.get_db() as conn:
        conn.execute("UPDATE scheduler_jobs SET schedule_expr='300000' WHERE id=?", (JOBS[0],))
    paper.start_paper_service(high_activity_test=True, run_scan_now=False)
    assert db.kv_get(SETTINGS)["strict_regime_gating"] is True
    assert paper._expire_paper_test_settings(_expire())
    with db.get_db() as conn:
        assert conn.execute("SELECT schedule_expr FROM scheduler_jobs WHERE id=?", (JOBS[0],)).fetchone()[0] == "300000"
