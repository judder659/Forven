"""Writer-level handoff exercise on a disposable, disarmed profile only."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import sqlite3
from threading import Barrier, Event

from click.testing import CliRunner
import pytest

from forven import brain, cli, db, scheduler, strategy_creation
from forven.research_missions import (
    creation_owner as owner,
    research_pilot,
    research_policy,
    worker,
)
from forven.research_missions.models import MissionError
from tests.mission_helpers import enable
from tests.test_research_policy import _change, auto as auto, rehearsal as rehearsal

_JOB = "forven-strategy-creation"
_OPT_IN = "FORVEN_RESEARCH_CREATION_REHEARSAL"


@pytest.fixture
def ready(auto: list[int], monkeypatch: pytest.MonkeyPatch) -> dict:
    enable(monkeypatch)
    monkeypatch.setenv(_OPT_IN, "1")
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
    monkeypatch.setattr("forven.creation_markets.liquid_universe", lambda: [])
    monkeypatch.setattr(
        "forven.gauntlet.portfolio_fit.live_portfolio_coverage_brief",
        lambda **kwargs: {},
    )
    db.kv_set("forven:settings", {"research_settings": {"strategy_creation_max_in_flight": 1}})
    scheduler.add_job(
        _JOB,
        "Generation",
        "interval",
        "900000",
        "strategy-creation",
        payload={"kind": "strategy_creation"},
    )
    scheduler.add_job("independent", "Other", "interval", "3600000", "other")
    with db.get_db_immediate() as conn:
        owner.install_schema(conn)
        research_policy.change(conn, _change(scopes=["synthetic"]))
        return dict(conn.execute("SELECT * FROM scheduler_jobs WHERE id=?", (_JOB,)).fetchone())


def _transfer(version: int = 0) -> dict:
    with db.get_db_immediate() as conn:
        return owner.transfer(conn, expected_version=version, policy_version=1)


def _restore(version: int = 1) -> dict:
    with db.get_db_immediate() as conn:
        return owner.handback(conn, expected_version=version)


def _current() -> dict:
    with db.get_db() as conn:
        return owner.status(conn)


def test_scheduler_upgrade_and_tuning_respect_the_disabled_owner(ready: dict) -> None:
    _transfer()
    scheduler.reconcile_forven_jobs()
    before = {job["id"]: job for job in scheduler.get_jobs()}
    assert not before[_JOB]["enabled"]
    db.kv_set("forven:settings", {
        **db.kv_get("forven:settings", {}),
        "throughput_auto_scheduler_control": True,
        "ideation_interval_minutes": 17,
        "testing_interval_minutes": 8,
    })
    scheduler.apply_runtime_scheduler_overrides()
    after = {job["id"]: job for job in scheduler.get_jobs()}
    assert after[_JOB] == before[_JOB]
    assert after["forven-testing-cycle"]["schedule_expr"] == str(8 * 60 * 1000)
    _restore()


def test_opt_in_exact_profile_and_drain(ready: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _current() == {
        "owner": "legacy",
        "version": 0,
        "enabled": True,
        "policy_version": None,
    }
    with db.get_db_immediate() as conn, pytest.raises(MissionError):
        owner.transfer(conn, expected_version=0, policy_version=0)
    with sqlite3.connect(":memory:") as other, pytest.raises(MissionError):
        other.execute("BEGIN IMMEDIATE")
        owner.transfer(other, expected_version=0, policy_version=1)
    for key, value in (
        (_OPT_IN, "0"),
        ("FORVEN_ALLOW_MAINNET", "1"),
        ("FORVEN_RESEARCH_PHASE4", "0"),
    ):
        with monkeypatch.context() as changed, pytest.raises(MissionError):
            changed.setenv(key, value)
            _transfer()
    assert _current()["version"] == 0
    assert scheduler._try_mark_job_running(_JOB, datetime.now(timezone.utc), expected_due=ready["next_run_at"])
    with pytest.raises(MissionError):
        _transfer()
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE scheduler_jobs SET running_since=NULL WHERE id=?", (_JOB,))
    created = brain.assign_research_cycle()
    assert created["status"] == "queued"
    with pytest.raises(MissionError, match="Drain"):
        _transfer()
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agent_tasks SET status='done' WHERE id=?", (created["task_id"],))
    db.kv_set(db.agent_checkpoint_key(created["task_id"]), {"intent": {"tool": "pending"}})
    with pytest.raises(MissionError, match="Drain"):
        _transfer()
    assert _current()["enabled"]


@pytest.mark.parametrize("enabled", [False, True])
def test_restarts_keep_fences_and_handback_restores_one_job(
    ready: dict,
    enabled: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler.enable_job(_JOB, enabled)
    assert _transfer() == {
        "owner": "missions",
        "version": 1,
        "enabled": False,
        "policy_version": 1,
    }
    assert not scheduler._try_mark_job_running(_JOB, datetime.now(timezone.utc), expected_due=ready["next_run_at"])
    with pytest.raises(sqlite3.IntegrityError, match="rehearsal owns"):
        scheduler.enable_job(_JOB)
    with pytest.raises(sqlite3.IntegrityError, match="rehearsal owns"):
        scheduler.add_job(
            "duplicate",
            "Other",
            "interval",
            "60000",
            "other",
            payload={"kind": "strategy_creation"},
        )
    scheduler.enable_job("independent", False)
    db.init_db()
    with db.get_db_immediate() as conn:
        owner.require_current(conn, version=1, policy_version=1)
        with pytest.raises(MissionError):
            owner.require_current(conn, version=0, policy_version=1)
        research_policy.change(conn, _change(1, "stopped"))
        with pytest.raises(MissionError):
            owner.require_current(conn, version=1, policy_version=1)
    monkeypatch.delenv(_OPT_IN)
    monkeypatch.delenv("FORVEN_RESEARCH_PHASE4")
    monkeypatch.delenv("FORVEN_RESEARCH_MISSIONS")
    assert _restore() == {
        "owner": "legacy",
        "version": 2,
        "enabled": enabled,
        "policy_version": None,
    }
    with db.get_db() as conn:
        assert not conn.execute("SELECT enabled FROM scheduler_jobs WHERE id='independent'").fetchone()[0]
        job = dict(conn.execute("SELECT * FROM scheduler_jobs WHERE id=?", (_JOB,)).fetchone())
        assert job["next_run_at"] != ready["next_run_at"]
        assert job == {**ready, "next_run_at": job["next_run_at"], "enabled": enabled}
    assert not scheduler._try_mark_job_running(_JOB, datetime.now(timezone.utc), expected_due=ready["next_run_at"])
    with pytest.raises(MissionError):
        _restore()


def test_both_directions_roll_back_and_reject_old_epochs(ready: dict) -> None:
    with pytest.raises(RuntimeError, match="crash"), db.get_db_immediate() as conn:
        owner.transfer(conn, expected_version=0, policy_version=1)
        raise RuntimeError("crash")
    assert _current()["enabled"] and _current()["version"] == 0
    _transfer()
    with pytest.raises(RuntimeError, match="crash"), db.get_db_immediate() as conn:
        owner.handback(conn, expected_version=1)
        raise RuntimeError("crash")
    assert not _current()["enabled"] and _current()["version"] == 1
    with pytest.raises(sqlite3.IntegrityError, match="rehearsal owns"):
        brain.assign_research_cycle()
    _restore()
    _transfer(2)
    with db.get_db_immediate() as conn:
        with pytest.raises(MissionError):
            owner.require_current(conn, version=1, policy_version=1)
        owner.require_current(conn, version=3, policy_version=1)
    _restore(3)
    assert brain.assign_research_cycle()["status"] == "queued"


def test_transfer_after_planning_fences_all_three_legacy_entry_points(
    ready: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    planned, release = Event(), Event()

    def pause(**kwargs: object) -> dict:
        planned.set()
        assert release.wait(timeout=15)
        return {}

    monkeypatch.setattr("forven.gauntlet.portfolio_fit.live_portfolio_coverage_brief", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(brain.assign_research_cycle)
        try:
            assert planned.wait(timeout=10)
            _transfer()
        finally:
            release.set()
        with pytest.raises(sqlite3.IntegrityError, match="rehearsal owns"):
            task.result(timeout=15)
    result = CliRunner().invoke(cli.evolution_ideate)
    assert isinstance(result.exception, sqlite3.IntegrityError) and "rehearsal owns" in str(result.exception)
    status, message = asyncio.run(scheduler.run_job(ready))
    assert status == "error" and "rehearsal owns" in message
    assert strategy_creation.creation_task_counts() == {
        "created_today": 0,
        "in_flight": 0,
    }
    item = research_pilot.cycle(research_pilot.Cycle(expected_version=1))
    assert item["id"] and strategy_creation.creation_task_counts() == {
        "created_today": 0,
        "in_flight": 1,
    }
    with pytest.raises(MissionError, match="Drain"):
        _restore()
    assert worker.process_one(delegated_only=True)
    research_pilot.cycle(research_pilot.Cycle(expected_version=1))
    assert strategy_creation.creation_task_counts()["in_flight"] == 0
    assert _restore()["enabled"]


def test_last_slot_across_real_scheduler_brain_cli_and_two_mission_consumers(
    ready: dict,
) -> None:
    barrier = Barrier(5)

    def race(action: str) -> object:
        barrier.wait(timeout=10)
        if action == "scheduler":
            return asyncio.run(scheduler.run_job(ready))
        if action == "cli":
            return cli.evolution_ideate.callback()
        if action == "brain":
            return brain.assign_research_cycle()
        return research_pilot.cycle(research_pilot.Cycle(expected_version=1))

    with ThreadPoolExecutor(max_workers=5) as pool:
        scheduled, _, _, first, second = pool.map(race, ("scheduler", "cli", "brain", "mission", "mission"))
    assert scheduled == ("ok", None)
    assert strategy_creation.creation_task_counts()["in_flight"] == 1
    assert sum(bool(row["id"]) for row in (first, second)) <= 1
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM agent_model_calls").fetchone()[0] == 0


def test_handback_failure_preserves_origin_even_if_caller_commits(ready: dict) -> None:
    with db.get_db_immediate() as conn:
        conn.execute("""CREATE TEMP TRIGGER abort_handoff BEFORE INSERT ON research_creation_handoffs
                      BEGIN SELECT RAISE(ABORT,'Interruption'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="Interruption"):
            owner.transfer(conn, expected_version=0, policy_version=1)
    assert _current()["version"] == 0 and _current()["enabled"]
    _transfer()
    with db.get_db_immediate() as conn:
        conn.execute("""CREATE TEMP TRIGGER abort_handback BEFORE INSERT ON research_creation_handoffs
                      BEGIN SELECT RAISE(ABORT,'Interruption'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="Interruption"):
            owner.handback(conn, expected_version=1)
        owner.require_current(conn, version=1, policy_version=1)
    assert _current()["version"] == 1 and not _current()["enabled"]
    with pytest.raises(sqlite3.IntegrityError, match="rehearsal owns"):
        brain.assign_research_cycle()


def test_ownership_writers_cannot_apply_the_same_version_twice(ready: dict) -> None:
    def race(target: str) -> int | None:
        try:
            return (_transfer() if target == "missions" else _restore())["version"]
        except MissionError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        for choice, version in (("missions", 1), ("legacy", 2)):
            assert set(pool.map(race, (choice, choice))) == {version, None}
            assert _current()["owner"] == choice
            with db.get_db() as conn:
                assert research_policy.status(conn)["legacy"]["owner"] == choice


def test_new_schedule_or_missing_fence_blocks_transfer_or_admission(ready: dict) -> None:
    scheduler.add_job("extra", "duplicate", "interval", "60000", "other", payload={"kind": "strategy_creation"})
    with pytest.raises(MissionError):
        _transfer()
    with db.get_db_immediate() as conn:
        conn.execute("DELETE FROM scheduler_jobs WHERE id='extra'")
        owner.transfer(conn, expected_version=0, policy_version=1)
        conn.execute("DROP TRIGGER research_creation_fence_resume")
        with pytest.raises(MissionError):
            owner.require_current(conn, version=1, policy_version=1)
    assert _restore()["enabled"]


def test_legacy_plan_expires_after_full_ownership_round_trip(
    ready: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    planned, release = Event(), Event()

    def pause(**kwargs: object) -> dict:
        planned.set()
        assert release.wait(timeout=20)
        return {}

    monkeypatch.setattr(
        "forven.gauntlet.portfolio_fit.live_portfolio_coverage_brief", pause
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(brain.assign_research_cycle)
        try:
            assert planned.wait(timeout=20)
            assert _transfer()["owner"] == "missions"
            assert _restore()["owner"] == "legacy"
            assert _current()["version"] == 2
            assert strategy_creation.creation_task_counts()["in_flight"] == 0
        finally:
            release.set()
        assert task.result(timeout=20)["status"] == "skipped"
    assert strategy_creation.creation_task_counts()["in_flight"] == 0
    assert brain.assign_research_cycle()["status"] == "queued"
