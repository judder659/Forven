"""Clock-bound local checks for retention and default-read consistency."""

from __future__ import annotations

import socket
from typing import NoReturn

import pytest

from forven import policy, probation, readiness_checks
from forven.dataeng import jobs
from forven.db import get_db, kv_get, kv_set
from forven.routers.probation import read_probation_automation
from forven.routers.system import get_settings

pytestmark = [pytest.mark.dsr_gate_default, pytest.mark.gate_plan_defaults]


@pytest.fixture(autouse=True)
def deny_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("Unexpected network call")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)


def test_terminal_clock(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    now = "2026-04-01T00:00:00Z"
    old = "2025-12-31T23:59:59Z"
    boundary = "2026-01-01T00:00:00Z"
    monkeypatch.setattr(jobs, "_now_iso", lambda: now)
    with get_db() as conn:
        conn.executemany(
            """INSERT INTO data_jobs(id, kind, title, status, routine, created_at, updated_at, finished_at)
               VALUES (?, 'download', 'fake', ?, ?, ?, ?, ?)""",
            [
                ("interrupted", "running", 0, old, old, None),
                ("expired", "succeeded", 0, old, now, old),
                ("boundary", "failed", 0, old, now, boundary),
                ("legacy", "cancelled", 0, old, boundary, None),
                ("legacy_expired", "cancelled", 0, old, "bad", None),
                ("routine_earlier", "failed", 1, old, boundary, boundary),
                ("routine_new", "succeeded", 1, old, now, now),
                ("active", "queued", 1, old, old, None),
            ],
        )
    kv_set("internal:data-job-owner:active", {"host": "other"})
    assert jobs.recover_interrupted() == 1
    assert jobs.get_job("interrupted")["finished_at"] == now
    assert jobs.prune_jobs(keep_days=90, keep_routine=1) == 3
    assert jobs.recover_interrupted() == jobs.prune_jobs(keep_days=90, keep_routine=1) == 0
    with get_db() as conn:
        assert {row[0] for row in conn.execute("SELECT id FROM data_jobs")} == {
            "interrupted", "boundary", "legacy", "routine_new", "active",
        }
    now = "2026-04-01T00:00:01Z"
    assert jobs.prune_jobs(keep_days=90, keep_routine=1) == 2
    assert jobs.get_job("active")["status"] == "queued"
    assert jobs.get_job("interrupted")["status"] == "interrupted"


@pytest.mark.parametrize("read_first", [False, True])
@pytest.mark.parametrize("profile", ["fresh", "partial", "migrated"])
def test_reading_missing_defaults_does_not_change_migration(
    forven_db: object, read_first: bool, profile: str,
) -> None:
    if profile != "fresh":
        kv_set("forven:pipeline_thresholds", {"robustness_thresholds": {"min_deflated_sharpe": 0.95}})
        kv_set(probation.AUTOMATION_KV_KEY, {"auto_entry": False})
    if profile == "migrated":
        kv_set(readiness_checks.READINESS_CHECKS_MIGRATION_KEY, {"applied_at": "2026-10-02"})
    if read_first:
        assert get_settings()["robustness_thresholds"]["deflated_sharpe_gate_enabled"] is False
    for _ in range(2):
        readiness_checks.apply_readiness_checks(kv_get, kv_set)
        assert read_probation_automation()["auto_demote"] is False
        assert policy.load_pipeline_config()["robustness_thresholds"]["deflated_sharpe_gate_enabled"] is False
