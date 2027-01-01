"""Exercise startup catch-up against persisted schedules and queue receipts."""

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path

import pytest

from forven import db, scheduler, system_pause


@pytest.mark.parametrize("previous_task", ["unstarted", "in_doubt", "cancelled"])
def test_annual_brain_slot_survives_restart_only_when_unstarted(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, previous_task: str,
) -> None:
    due = datetime(2026, 12, 31, 20, 0, tzinfo=timezone.utc)
    resumed = datetime(2027, 1, 1, 0, 15, tzinfo=timezone.utc)
    payload = {"kind": "brain_invoke", "message": "Review annual evidence."}
    scheduler.add_job("annual-review", "Annual review", "cron", "0 20 31 12 *", "brain-annual", payload=payload)
    system_pause.set_system_mode("auto")
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE scheduler_jobs SET next_run_at=? WHERE id='annual-review'", (due.isoformat(),))
    assert scheduler._try_mark_job_running("annual-review", due, expected_due=due.isoformat())
    claimed = {**scheduler.get_jobs()[0], "_scheduled_due": due.isoformat()}
    assert scheduler._enqueue_brain_job(claimed, payload) == ("ok", None)
    with db.get_db_immediate() as conn:
        task = conn.execute("SELECT id FROM tasks WHERE type='brain_invoke'").fetchone()[0]
        conn.execute("UPDATE tasks SET created_at=? WHERE id=?", (due.isoformat(), task))
        if previous_task == "in_doubt":
            conn.execute("INSERT INTO kv(key,value,updated_at) VALUES(?,?,?)",
                         (db.agent_checkpoint_key(-task), '{"messages":[]}', due.isoformat()))
        elif previous_task == "cancelled":
            conn.execute("UPDATE tasks SET status='cancelled',error='Cancelled by operator' WHERE id=?", (task,))

    class StartupClock(datetime):
        @classmethod
        def now(cls, tz: timezone | None = None) -> datetime:
            return resumed.astimezone(tz) if tz else resumed.replace(tzinfo=None)

    monkeypatch.setattr(scheduler, "datetime", StartupClock)
    monkeypatch.setattr(db, "_now", resumed.isoformat)
    db.recover_dangling_runtime_tasks()
    assert scheduler.reset_scheduler_job_locks() == 1
    assert scheduler.apply_startup_catchup(now=resumed)["fast_forwarded"] == 0
    scheduler._expire_old_pending_tasks()
    asyncio.run(scheduler._dispatch_due_jobs(scheduler.get_enabled_jobs(), resumed))

    with db.get_db() as conn:
        rows = conn.execute("SELECT id,status,payload FROM tasks WHERE type='brain_invoke'").fetchall()
    expected_status = "pending" if previous_task == "unstarted" else "cancelled"
    assert [(row["id"], row["status"], json.loads(row["payload"])["due_at"]) for row in rows] == [
        (task, expected_status, due.isoformat()),
    ]
    assert scheduler.get_jobs()[0]["next_run_at"] == "2027-12-31T20:00:00+00:00"


def test_scheduler_repairs_invalid_timer_after_inherited_lock_is_cleared(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler.seed_forven_jobs()
    with db.get_db_immediate() as conn:
        conn.execute(
            "UPDATE scheduler_jobs SET next_run_at='old format',running_since='2026-12-31 23:45:00' "
            "WHERE id='forven-weekly-review'",
        )
    scheduler.reconcile_forven_jobs()
    assert scheduler.reset_scheduler_job_locks() == 1

    class ReachedFirstTick(BaseException):
        pass

    async def tick(*, scanner_poll_seconds: float) -> None:
        row = next(job for job in scheduler.get_jobs() if job["id"] == "forven-weekly-review")
        assert scheduler._parse_job_next_run(row) is not None
        assert row["running_since"] is None
        raise ReachedFirstTick()

    monkeypatch.setattr(scheduler, "tick", tick)
    with pytest.raises(ReachedFirstTick):
        asyncio.run(scheduler.run_scheduler_loop())


def test_reconciliation_preserves_custom_ids_and_removes_named_retired_defaults(forven_db: Path) -> None:
    scheduler.seed_forven_jobs()
    custom = ("forven-annual-export", "forven-annual-reconcile", "juddex-annual-extension")
    retired = ("forven-ideation-daily", "juddex-testing-cycle")
    for job_id in (*custom, *retired):
        scheduler.add_job(job_id, job_id, "cron", "0 20 31 12 *", "brain-annual", payload={
            "kind": "brain_invoke", "message": "Review annual evidence.",
        })
    scheduler.enable_job("forven-annual-reconcile", False)
    before = {job["id"]: job for job in scheduler.get_jobs()}

    assert scheduler.reconcile_forven_jobs() == {"removed": len(retired), "added": 0}
    after = {job["id"]: job for job in scheduler.get_jobs()}
    assert after == {job_id: job for job_id, job in before.items() if job_id not in retired}
