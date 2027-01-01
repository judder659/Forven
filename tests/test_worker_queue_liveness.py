"""Exercise the timer, queue owner and restart recovery together on an isolated profile."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from forven import db, runtime_worker, scheduler, system_pause
from forven.task_timeouts import AGENT_TASK_PROGRESS_KV_PREFIX


def _old_stamp() -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=40)).isoformat()


def _running_agent(conn: sqlite3.Connection, *, output: str | None = None) -> int:
    conn.execute(
        "INSERT OR IGNORE INTO agents(id,name,role) VALUES ('quant-researcher','Research','quant-researcher')"
    )
    return int(conn.execute(
        """INSERT INTO agent_tasks (agent_id,type,title,status,started_at,output_data)
           VALUES ('quant-researcher','research','Long-running question','running',?,?)""",
        (_old_stamp(), output),
    ).lastrowid)


def test_approval_holds_do_not_starve_an_unrelated_pending_task(forven_db: Path) -> None:
    system_pause.set_system_mode("auto")
    with db.get_db() as conn:
        waiting = [_running_agent(conn) for _ in range(6)]
        ready = _running_agent(conn)
        conn.execute("UPDATE agent_tasks SET status='pending', started_at=NULL")
        conn.executemany(
            """INSERT INTO approvals(approval_type, target_type, target_id, status, created_at, updated_at)
               VALUES('task_approval','task',?,?,datetime('now'),datetime('now'))""",
            [(str(task_id), "pending_approval" if i % 2 else "denied") for i, task_id in enumerate(waiting)],
        )
    assert [row["id"] for row in db.claim_pending_agent_tasks("quant-researcher", limit=1)] == [ready]
    assert db.claim_pending_agent_tasks("quant-researcher") == []
    with db.get_db() as conn:
        assert [r[0] for r in conn.execute("SELECT id FROM agent_tasks WHERE status='pending' ORDER BY id")] == waiting


def test_scheduler_does_not_reclaim_a_working_agent_after_the_reaper_spared_it(forven_db: Path) -> None:
    with db.get_db() as conn:
        task_id = _running_agent(conn)
    db.kv_set(f"{AGENT_TASK_PROGRESS_KV_PREFIX}{task_id}", datetime.now(timezone.utc).isoformat())
    # The scheduler calls both sweeps, in this order, every tick.
    assert db.reap_long_running_agent_tasks(timeout_minutes=31) == 0
    assert db.recover_stale_running_tasks(stale_minutes=36)["agent_requeued"] == 0
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()[0] == "running"
        conn.execute(
            "UPDATE kv SET updated_at=? WHERE key=?", (_old_stamp(), f"{AGENT_TASK_PROGRESS_KV_PREFIX}{task_id}"),
        )
    assert db.recover_stale_running_tasks(stale_minutes=36)["agent_requeued"] == 1


@pytest.mark.parametrize("change", ["new_claim", "fresh_progress"])
def test_reaper_rechecks_ownership_and_progress_before_failure(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    with db.get_db() as conn:
        task_id = _running_agent(conn)
    now = datetime.now(timezone.utc).isoformat()

    def interleave(conn: sqlite3.Connection, agent_id: object, task_type: object) -> bool:
        # The sweep has read the old claim and hasn't started its write yet.
        if change == "new_claim":
            with db.get_db() as other:
                other.execute("UPDATE agent_tasks SET started_at=? WHERE id=?", (now, task_id))
        else:
            db.kv_set(f"{AGENT_TASK_PROGRESS_KV_PREFIX}{task_id}", now)
        return False

    monkeypatch.setattr(db, "agent_task_is_retired", interleave)
    assert db.reap_long_running_agent_tasks(timeout_minutes=31) == 0
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()[0] == "running"


@pytest.mark.parametrize("brain", [False, True])
def test_retry_backoff_preserves_legacy_sqlite_timestamps(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, brain: bool,
) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz: timezone | None = None) -> datetime:
            return cls(2026, 1, 10, 12, 0, tzinfo=tz)

    system_pause.set_system_mode("auto")
    with db.get_db_immediate() as conn:
        if brain:
            task_id = db.create_pending_task(conn, "brain_invoke", {}, source="system")
            table = "tasks"
        else:
            task_id = _running_agent(conn)
            table = "agent_tasks"
        conn.execute(
            f"UPDATE {table} SET status='pending', retry_at='2026-01-10 12:15:00' WHERE id=?", (task_id,),
        )
    monkeypatch.setattr(db, "datetime", Clock)

    def claim() -> list[dict]:
        return db.claim_pending_tasks("brain_invoke") if brain else db.claim_pending_agent_tasks("quant-researcher")

    assert claim() == []
    with db.get_db_immediate() as conn:
        conn.execute(f"UPDATE {table} SET retry_at='2026-01-10 11:59:59' WHERE id=?", (task_id,))
    assert [row["id"] for row in claim()] == [task_id]


def test_stale_recovery_honors_real_brain_progress_and_legacy_utc_claims(forven_db: Path) -> None:
    with db.get_db() as conn:
        for claimed in (_old_stamp(), _old_stamp(), datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")):
            conn.execute(
                "INSERT INTO tasks (type,status,payload,claimed_at) VALUES ('brain_invoke','running','{}',?)",
                (claimed,),
            )
        working, abandoned, fresh = [r[0] for r in conn.execute("SELECT id FROM tasks ORDER BY id")]
    db.kv_set(db.agent_checkpoint_key(-working), {"messages": [{"role": "tool", "content": "Measured."}]})
    assert db.recover_stale_running_tasks(stale_minutes=36)["brain_requeued"] == 1
    with db.get_db() as conn:
        assert dict(conn.execute("SELECT id,status FROM tasks")) == {
            working: "running", abandoned: "pending", fresh: "running",
        }
        conn.execute("UPDATE kv SET updated_at=? WHERE key=?", (_old_stamp(), db.agent_checkpoint_key(-working)))
    assert db.recover_stale_running_tasks(stale_minutes=36)["brain_requeued"] == 1


def test_stale_recovery_leaves_dismissed_and_exhausted_tasks_terminal(forven_db: Path) -> None:
    with db.get_db() as conn:
        for error, dismissed in (
            ("Rate-limit retries exhausted (3/3): 429", None),
            ("Provider retries exhausted (3/3): ConnectTimeout", None),
            ("Provider unavailable", _old_stamp()),
        ):
            task = _running_agent(conn)
            conn.execute(
                """UPDATE agent_tasks SET status='failed', error=?, dismissed_at=?, retry_count=3,
                       created_at=?, completed_at=? WHERE id=?""",
                (error, dismissed, _old_stamp(), _old_stamp(), task),
            )
            conn.execute(
                """INSERT INTO tasks (type,status,payload,error,dismissed_at,retry_count,created_at,completed_at)
                   VALUES ('brain_invoke','failed','{}',?,?,3,?,?)""",
                (error, dismissed, _old_stamp(), _old_stamp()),
            )
    assert not any(db.recover_stale_running_tasks(stale_minutes=36).values())
    with db.get_db() as conn:
        assert [r[0] for r in conn.execute("SELECT status FROM tasks")] == ["failed"] * 3
        assert [r[0] for r in conn.execute("SELECT status FROM agent_tasks")] == ["failed"] * 3


def test_restart_preserves_a_bad_retry_counter_without_blocking_other_work(forven_db: Path) -> None:
    original = json.dumps({"restart_requeues": "unknown", "summary": "legacy record"})
    with db.get_db() as conn:
        bad = _running_agent(conn, output=original)
        good = _running_agent(conn)
    result = db.recover_dangling_runtime_tasks()
    assert result["agent_requeued"] == result["agent_failed"] == 1
    with db.get_db() as conn:
        assert tuple(conn.execute(
            "SELECT status, output_data FROM agent_tasks WHERE id=?", (bad,),
        ).fetchone()) == ("failed", original)
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=?", (good,)).fetchone()[0] == "pending"


@pytest.mark.parametrize("counter", ["unknown", -8])
def test_malformed_brain_retry_counter_cannot_abort_the_rest_of_the_poll(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, counter: object,
) -> None:
    system_pause.set_system_mode("auto")
    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    with db.get_db_immediate() as conn:
        bad = db.create_pending_task(conn, "brain_invoke", {}, priority=5, source="user")
        good = db.create_pending_task(conn, "brain_invoke", {}, source="user")
        conn.execute("UPDATE tasks SET retry_count=? WHERE id=?", (counter, bad))

    async def process(task: dict) -> None:
        if task["id"] == bad:
            raise asyncio.TimeoutError("local provider stalled")
        with db.get_db() as conn:
            conn.execute("UPDATE tasks SET status='done' WHERE id=?", (task["id"],))

    monkeypatch.setattr(runtime_worker, "_run_brain_task", process)
    assert asyncio.run(runtime_worker.process_brain_tasks_once(limit=2)) == 2
    with db.get_db() as conn:
        assert dict(conn.execute("SELECT id,status FROM tasks")) == {bad: "failed", good: "done"}


@pytest.mark.parametrize("counter", ["unknown", -8, 1000])
def test_worker_timeout_ends_once_without_losing_the_failure_or_restarting_the_budget(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, counter: object,
) -> None:
    from forven.agents import runner

    system_pause.set_system_mode("auto")
    with db.get_db_immediate() as conn:
        task_id = _running_agent(conn)
        conn.execute(
            "UPDATE agent_tasks SET status='pending', retry_count=?, retry_at=?, started_at=NULL WHERE id=?",
            (counter, _old_stamp(), task_id),
        )

    async def timeout(*args: object, **kwargs: object) -> None:
        raise asyncio.TimeoutError("No response")

    monkeypatch.setattr(runner, "_run_agent_task_inner", timeout)
    task, = db.claim_pending_agent_tasks("quant-researcher")
    result = asyncio.run(runner.run_agent_task({"id": "quant-researcher"}, task))
    assert result.get("error") and not result.get("stale_claim")
    with db.get_db() as conn:
        row = conn.execute("SELECT status, retry_at, error FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        assert row["status"] == "failed" and row["retry_at"] is None
        assert "retries exhausted" in row["error"]


def test_outer_worker_transient_limit_survives_the_next_stale_sweep(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    system_pause.set_system_mode("auto")
    with db.get_db_immediate() as conn:
        task_id = _running_agent(conn)
        conn.execute(
            "UPDATE agent_tasks SET status='pending', retry_count=3, created_at=?, started_at=NULL WHERE id=?",
            (_old_stamp(), task_id),
        )

    async def locked(agent: dict, task: dict) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(runtime_worker, "_run_agent_task", locked)
    task, = db.claim_pending_agent_tasks("quant-researcher")
    asyncio.run(runtime_worker.run_claimed_agent_task({"id": "quant-researcher"}, task))
    with db.get_db() as conn:
        conn.execute("UPDATE agent_tasks SET completed_at=? WHERE id=?", (_old_stamp(), task_id))
    assert db.recover_stale_running_tasks(stale_minutes=36)["agent_requeued"] == 0
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()[0] == "failed"


def test_brain_waits_to_claim_next_cycle_until_a_worker_is_available(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    system_pause.set_system_mode("auto")
    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    with db.get_db() as conn:
        first, second = [
            db.create_pending_task(conn, "brain_invoke", {"message": m}, priority=p, source="system")
            for p, m in ((3, "First"), (1, "Second"))
        ]
    seen = []

    async def process(task: dict) -> None:
        with db.get_db() as conn:
            seen.append((task["id"], dict(conn.execute("SELECT id,status FROM tasks"))))
            conn.execute("UPDATE tasks SET status='done' WHERE id=?", (task["id"],))

    monkeypatch.setattr(runtime_worker, "_run_brain_task", process)
    assert asyncio.run(runtime_worker.process_brain_tasks_once(limit=2)) == 2
    assert seen == [
        (first, {first: "running", second: "pending"}),
        (second, {first: "done", second: "running"}),
    ]


def test_gateway_waits_for_capacity_and_closes_only_its_own_failed_claims(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import bot
    from forven.agents import runner

    system_pause.set_system_mode("auto")
    monkeypatch.setattr(runtime_worker, "_mission_handlers", None)
    monkeypatch.setattr(runner, "agent_provider_paused", lambda _: False)
    gateway = SimpleNamespace(
        _maybe_recover_stale_tasks=AsyncMock(), _active_agent_task_ids=set(), _send_worker_failure=AsyncMock(),
    )
    with db.get_db_immediate() as conn:
        for index in range(5):
            agent = f"researcher-{index}"
            conn.execute("INSERT INTO agents(id,name,role) VALUES (?,?,?)", (agent, agent, "quant-researcher"))
            db.create_task_container(conn, agent, "manual", f"Review {index}", "", {"_channel": "chat"}, source="user")

    release, at_capacity = asyncio.Event(), asyncio.Event()
    seen: list[int] = []

    async def run(agent: dict, task: dict) -> dict:
        seen.append(task["id"])
        if len(seen) == 3:
            at_capacity.set()
        await release.wait()
        if agent["id"] == "researcher-1":
            raise RuntimeError("unexpected worker failure")
        if agent["id"] == "researcher-2":
            with db.get_db() as conn:
                conn.execute("UPDATE agent_tasks SET started_at='replacement' WHERE id=?", (task["id"],))
            raise RuntimeError("late failure from old claim")
        if agent["id"] == "researcher-3":
            with db.get_db() as conn:
                conn.execute("UPDATE agent_tasks SET status='pending',started_at=NULL WHERE id=?", (task["id"],))
            return {"error": "Provider paused, waiting to retry"}
        with db.get_db() as conn:
            conn.execute("UPDATE agent_tasks SET status='done' WHERE id=?", (task["id"],))
        return {}

    async def poll() -> tuple[set[int], set[int]]:
        work = asyncio.create_task(bot.ForvenBot._process_agent_tasks(gateway))
        try:
            await asyncio.wait_for(at_capacity.wait(), 10)
            with db.get_db() as conn:
                running = {r[0] for r in conn.execute("SELECT id FROM agent_tasks WHERE status='running'")}
            return running, set(gateway._active_agent_task_ids)
        finally:
            release.set()
            await work

    monkeypatch.setattr(runner, "run_agent_task", run)
    running, tracked = asyncio.run(poll())
    assert running == tracked == set(seen[:3])
    assert len(seen) == len(set(seen)) == 5 and not gateway._active_agent_task_ids
    gateway._send_worker_failure.assert_awaited_once()
    assert gateway._send_worker_failure.await_args.args[1]["agent_id"] == "researcher-1"
    with db.get_db() as conn:
        assert dict(conn.execute("SELECT agent_id,status FROM agent_tasks")) == {
            "researcher-0": "done", "researcher-1": "failed", "researcher-2": "running",
            "researcher-3": "pending", "researcher-4": "done",
        }


@pytest.mark.parametrize("owner", ["gateway_agent", "gateway_brain", "api_brain"])
def test_real_task_progress_refreshes_only_its_own_worker(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, owner: str,
) -> None:
    from forven import bot
    from forven.agents import progress, runner

    system_pause.set_system_mode("auto")
    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "_mission_handlers", None)
    monkeypatch.setattr(runner, "agent_provider_paused", lambda _: False)
    beats: list[str] = []
    observed: list[list[str]] = []
    monkeypatch.setattr(
        runtime_worker, "_write_api_task_worker_heartbeat",
        lambda loop, **kwargs: beats.append(f"api_{loop}"),
    )
    gateway = SimpleNamespace(
        _maybe_recover_stale_tasks=AsyncMock(), _active_agent_task_ids=set(), _active_brain_task_ids=set(),
        _record_task_worker_heartbeat=lambda loop: beats.append(f"gateway_{loop}"),
    )
    with db.get_db_immediate() as conn:
        if owner == "gateway_agent":
            conn.execute("INSERT INTO agents(id,name,role) VALUES ('researcher','Research','quant-researcher')")
            db.create_task_container(conn, "researcher", "manual", "Review", "", {}, source="user")
        else:
            db.create_pending_task(conn, "brain_invoke", {}, source="user")

    async def process(task: dict) -> None:
        # The tracker only emits heartbeats for work that advances.
        observed.append(list(beats))
        monkeypatch.setattr(progress, "_HEARTBEAT_EVERY_SECONDS", 0)
        progress.note_progress()
        observed.append(list(beats))
        monkeypatch.setattr(progress, "_HEARTBEAT_EVERY_SECONDS", 30)

    async def process_agent(agent: dict, task: dict) -> None:
        await progress.run_with_progress_watchdog(
            process(task), stall_seconds=5, max_seconds=10, label="agent", heartbeat=lambda: beats.append("task"),
        )

    monkeypatch.setattr(runner, "run_agent_task", process_agent)
    monkeypatch.setattr(runtime_worker, "_run_brain_task", process)
    if owner == "gateway_agent":
        asyncio.run(bot.ForvenBot._process_agent_tasks(gateway))
    else:
        asyncio.run(runtime_worker.process_brain_tasks_once(gateway=gateway if owner == "gateway_brain" else None))
    expected = ["task", owner] if owner == "gateway_agent" else [owner]
    assert observed == [[], expected]


def test_soft_queue_limit_only_discards_redundant_pings(forven_db: Path) -> None:
    system_pause.set_system_mode("auto")
    db.kv_set("forven:settings", {"brain_queue_max_pending": 1})
    assert scheduler._enqueue_brain_job(
        {"id": "daily-review", "name": "Daily review", "command": "Review evidence"}, {},
    ) == ("ok", None)
    with db.get_db() as conn:
        conn.execute("UPDATE tasks SET created_at=? WHERE type='brain_invoke'", (_old_stamp(),))
        for source, kind, retry in (
            ("user", "operator_ui", None), ("system", "skeptic_feedback", None),
            ("system", "agent_callback", None), ("system", "keepalive", _old_stamp()),
            ("system", "keepalive", None),
        ):
            conn.execute(
                """INSERT INTO tasks(type, payload, source, created_at, retry_at)
                   VALUES ('brain_invoke', ?, ?, ?, ?)""", (json.dumps({"source": kind}), source, _old_stamp(), retry),
            )
    scheduler._expire_old_pending_tasks()
    with db.get_db() as conn:
        assert [row[0] for row in conn.execute("SELECT status FROM tasks ORDER BY id")] == [
            "pending", "pending", "pending", "pending", "pending", "cancelled",
        ]
