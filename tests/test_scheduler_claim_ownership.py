"""Repeat a stale scheduler read against real SQLite rows and fake job effects."""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from forven import db, scheduler, system_pause


def _row() -> dict:
    with db.get_db() as conn:
        return dict(conn.execute("SELECT * FROM scheduler_jobs WHERE id='slot'").fetchone())


@pytest.fixture
def due_slot(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[datetime, dict]:
    now = datetime.now(timezone.utc)
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO scheduler_jobs
               (id, name, enabled, schedule_type, schedule_expr, timezone, command, payload, next_run_at)
               VALUES ('slot','slot',1,'interval','60000','UTC','noop','{"kind":"risk_audit"}',?)""",
            ((now - timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),),
        )
    monkeypatch.setattr(scheduler, "is_user_active", lambda: False)
    monkeypatch.setattr(scheduler, "is_autonomy_paused", lambda: False)
    monkeypatch.setattr(scheduler, "_ZOMBIE_JOB_THREADS", {})
    monkeypatch.setattr(scheduler, "_ZOMBIE_LOCKED_JOB_IDS", {})
    return now, _row()


@pytest.mark.parametrize("change", ["completed", "disabled", "rescheduled"])
def test_delayed_dispatch_cannot_reuse_a_superseded_due_slot(
    due_slot: tuple[datetime, dict], monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    now, slot = due_slot
    first, second = dict(slot), dict(slot)
    run = AsyncMock(return_value=("ok", None))
    monkeypatch.setattr(scheduler, "run_job", run)
    if change == "completed":
        asyncio.run(scheduler._dispatch_due_jobs([first], now))
        run.assert_awaited_once()
        assert _row()["last_status"] == "ok" and _row()["running_since"] is None
    else:
        with db.get_db() as conn:
            if change == "disabled":
                conn.execute("UPDATE scheduler_jobs SET enabled=0 WHERE id='slot'")
            else:
                conn.execute(
                    "UPDATE scheduler_jobs SET next_run_at=? WHERE id='slot'",
                    ((now + timedelta(hours=1)).isoformat(),),
                )
    saved = _row()
    run.reset_mock()
    asyncio.run(scheduler._dispatch_due_jobs([second], now + timedelta(seconds=1)))
    run.assert_not_awaited()
    assert _row() == saved


@pytest.mark.parametrize("bad_schedule", [False, True])
def test_a_paused_dispatch_cannot_release_another_workers_claim(
    due_slot: tuple[datetime, dict], monkeypatch: pytest.MonkeyPatch, bad_schedule: bool,
) -> None:
    now, slot = due_slot
    assert scheduler._try_mark_job_running("slot", now)
    saved = _row()
    monkeypatch.setattr(scheduler, "is_autonomy_paused", lambda: True)
    if bad_schedule:
        slot["schedule_expr"] = "invalid"
    run = AsyncMock()
    monkeypatch.setattr(scheduler, "run_job", run)
    asyncio.run(scheduler._dispatch_due_jobs([slot], now))
    run.assert_not_awaited()
    assert _row() == saved


@pytest.mark.parametrize("outcome", ["ok", "bad_schedule", "timeout"])
def test_late_job_completion_and_thread_cleanup_preserve_a_new_claim(
    due_slot: tuple[datetime, dict], monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    now, slot = due_slot
    late_thread: Future[None] = Future()
    replacement = now + timedelta(hours=1)

    async def superseded(job: dict) -> tuple[str, str | None]:
        assert scheduler._try_mark_job_running("slot", replacement)
        if outcome == "timeout":
            scheduler._register_zombie_sync_job_thread(late_thread)
            return "error", "timed out"
        if outcome == "bad_schedule":
            job["schedule_expr"] = "invalid"
        return "ok", None

    monkeypatch.setattr(scheduler, "run_job", superseded)
    asyncio.run(scheduler._dispatch_due_jobs([slot], now))
    expected = {**slot, "running_since": replacement.isoformat()}
    assert _row() == expected
    late_thread.set_result(None)
    assert _row() == expected


def _queued_brain_jobs() -> list[dict]:
    with db.get_db() as conn:
        rows = conn.execute("SELECT payload FROM tasks WHERE type='brain_invoke' ORDER BY id").fetchall()
    return [json.loads(row["payload"]) for row in rows]


@pytest.mark.parametrize("recovery", ["stale_lock", "startup"])
def test_brain_slot_receipt_survives_interruption_and_allows_later_runs(
    due_slot: tuple[datetime, dict], monkeypatch: pytest.MonkeyPatch, recovery: str,
) -> None:
    class Stopped(BaseException):
        pass

    def interrupt(*args: object, **kwargs: object) -> None:
        raise Stopped()

    now, snapshot = due_slot
    system_pause.set_system_mode("auto")
    with db.get_db() as conn:
        conn.execute(
            "UPDATE scheduler_jobs SET schedule_expr='3600000',payload=? WHERE id='slot'",
            (json.dumps({"kind": "brain_invoke", "message": "Review"}),),
        )
    with monkeypatch.context() as interrupted:
        interrupted.setattr(scheduler, "_update_job_state", interrupt)
        with pytest.raises(Stopped):
            asyncio.run(scheduler._dispatch_due_jobs([_row()], now))
    first, = _queued_brain_jobs()
    assert first["job_id"] == "slot"
    assert datetime.fromisoformat(first["due_at"]) == datetime.fromisoformat(snapshot["next_run_at"])

    restart = now + timedelta(minutes=12)
    if recovery == "startup":
        assert scheduler.reset_scheduler_job_locks() == 1
        assert scheduler.apply_startup_catchup(now=restart)["fast_forwarded"] == 0
        assert _row()["next_run_at"] == snapshot["next_run_at"]
    else:
        assert scheduler.recover_stale_scheduler_job_locks(restart) == 1
        with db.get_db() as conn:
            # Equivalent UTC formatting must resolve to the very same due instant.
            conn.execute("UPDATE scheduler_jobs SET next_run_at=? WHERE id='slot'", (first["due_at"],))
    asyncio.run(scheduler._dispatch_due_jobs([_row()], restart))
    assert _queued_brain_jobs() == [first]
    later = _row()
    assert later["last_status"] == "ok" and not later["running_since"]
    asyncio.run(scheduler._dispatch_due_jobs([later], datetime.fromisoformat(later["next_run_at"])))
    one, two = _queued_brain_jobs()
    assert one == first and two["due_at"] != first["due_at"]
    assert two["message"] == first["message"]
    # Identical explicit invocations remain independent of the schedule.
    for _ in range(2):
        assert asyncio.run(scheduler.run_job(later)) == ("ok", None)
    assert len(_queued_brain_jobs()) == 4


def test_uncommitted_overdue_brain_job_runs_once_after_restart(due_slot: tuple[datetime, dict]) -> None:
    now, snapshot = due_slot
    system_pause.set_system_mode("auto")
    with db.get_db() as conn:
        conn.execute(
            "UPDATE scheduler_jobs SET schedule_expr='3600000',payload=? WHERE id='slot'",
            (json.dumps({"kind": "brain_invoke", "message": "Review"}),),
        )
    assert scheduler._try_mark_job_running("slot", now, expected_due=snapshot["next_run_at"])
    assert scheduler.reset_scheduler_job_locks() == 1
    restart = now + timedelta(minutes=12)
    scheduler.apply_startup_catchup(now=restart)
    job = _row()
    asyncio.run(scheduler._dispatch_due_jobs([job], restart))
    asyncio.run(scheduler._dispatch_due_jobs([job], restart))
    only, = _queued_brain_jobs()
    assert datetime.fromisoformat(only["due_at"]) == datetime.fromisoformat(snapshot["next_run_at"])
    assert datetime.fromisoformat(_row()["next_run_at"]) > restart


@pytest.mark.parametrize("change", ["claimed", "rescheduled", "disabled", "converted"])
def test_startup_catchup_respects_a_concurrent_edit(
    due_slot: tuple[datetime, dict], monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    now, snapshot = due_slot
    mutation = {
        "claimed": ("running_since", now.isoformat()),
        "rescheduled": ("next_run_at", (now + timedelta(hours=2)).isoformat()),
        "disabled": ("enabled", 0),
        "converted": ("payload", json.dumps({"kind": "brain_invoke"})),
    }
    field, value = mutation[change]
    with db.get_db() as conn:
        conn.execute(f"UPDATE scheduler_jobs SET {field}=? WHERE id='slot'", (value,))
    original = _row()
    monkeypatch.setattr(scheduler, "get_enabled_jobs", lambda: [snapshot])
    assert scheduler.apply_startup_catchup(now=now + timedelta(minutes=5))["fast_forwarded"] == 0
    assert _row() == original


def test_brain_receipt_and_enqueue_rollback_together(
    due_slot: tuple[datetime, dict], monkeypatch: pytest.MonkeyPatch,
) -> None:
    now, job = due_slot
    assert scheduler._try_mark_job_running(job["id"], now, expected_due=job["next_run_at"])
    claimed = {**_row(), "_scheduled_due": job["next_run_at"]}
    payload = {"kind": "brain_invoke"}
    with monkeypatch.context() as broken:
        def fail(key: str, value: object) -> None:
            raise RuntimeError("cannot save receipt")

        broken.setattr(scheduler, "kv_set", fail)
        with pytest.raises(RuntimeError, match="cannot save receipt"):
            scheduler._enqueue_brain_job(claimed, payload)
    assert not _queued_brain_jobs()
    assert scheduler._enqueue_brain_job(claimed, payload) == ("ok", None)
    assert len(_queued_brain_jobs()) == 1


def test_stale_completion_cannot_advance_edited_brain_schedule(
    due_slot: tuple[datetime, dict],
) -> None:
    now, slot = due_slot
    assert scheduler._try_mark_job_running(slot["id"], now, expected_due=slot["next_run_at"])
    stale = {**_row(), "_scheduled_due": slot["next_run_at"]}
    with db.get_db() as conn:
        conn.execute("UPDATE scheduler_jobs SET next_run_at=? WHERE id='slot'", ((now + timedelta(days=1)).isoformat(),))
    edited = _row()
    assert scheduler._enqueue_brain_job(stale, {})[0] == "error"
    assert not scheduler._update_job_state(
        slot["id"], "ok", claimed_at=stale["running_since"], claimed_due=slot["next_run_at"],
    )
    assert not _queued_brain_jobs() and _row() == edited


def test_mode_is_rechecked_between_dispatches(
    due_slot: tuple[datetime, dict], monkeypatch: pytest.MonkeyPatch,
) -> None:
    now, _ = due_slot
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO scheduler_jobs
               (id,name,enabled,schedule_type,schedule_expr,timezone,command,payload,next_run_at)
               SELECT 'second',name,enabled,schedule_type,schedule_expr,timezone,command,payload,next_run_at
               FROM scheduler_jobs WHERE id='slot'"""
        )
        jobs = [dict(row) for row in conn.execute("SELECT * FROM scheduler_jobs ORDER BY id")]
    called: list[str] = []

    async def pause(job: dict) -> tuple[str, None]:
        called.append(job["id"])
        return "ok", None

    monkeypatch.setattr(scheduler, "is_autonomy_paused", lambda: bool(called))
    monkeypatch.setattr(scheduler, "run_job", pause)
    asyncio.run(scheduler._dispatch_due_jobs(jobs, now))
    with db.get_db() as conn:
        outcomes = dict(conn.execute("SELECT id,last_status FROM scheduler_jobs"))
    assert len(called) == 1 and outcomes[called[0]] == "ok"
    assert sorted(outcomes.values()) == ["ok", "paused"]
