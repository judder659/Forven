import asyncio

import pytest

from forven.async_utils import contain_process_exit
from forven.scheduler import _run_sync_job


@pytest.mark.usefixtures("forven_db")
def test_agent_exit_is_persisted_and_next_task_can_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timezone
    from forven import runtime_worker as worker
    from forven.db import get_db

    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        conn.execute("INSERT INTO agents (id, name, role, enabled, created_at, updated_at) "
                     "VALUES ('exit-test', 'Exit test', 'test', 1, ?, ?)", (now, now))
        for task_id in (99901, 99902):
            conn.execute("INSERT INTO agent_tasks (id, agent_id, type, title, status, source, created_at) "
                         "VALUES (?, 'exit-test', 'research', 'Test exit', 'pending', 'user', ?)", (task_id, now))
    monkeypatch.setattr(worker, "_active_agent_tasks", set())
    monkeypatch.setattr(worker, "_agent_claim_lock", None)
    monkeypatch.setattr(worker, "_headless_task_processing_allowed", lambda: True)
    monkeypatch.setattr(worker, "_recover_durable_completed_creation_tasks", lambda: 0)
    monkeypatch.setattr(worker, "_preempt_research_for_waiting_creation_tasks", lambda: set())

    async def run_task(agent: dict, task: dict) -> None:
        if task["id"] == 99901:
            raise SystemExit(0)
        with get_db() as conn:
            conn.execute("UPDATE agent_tasks SET status='done' WHERE id=?", (task["id"],))

    monkeypatch.setattr(worker, "_run_agent_task", run_task)

    async def scenario() -> None:
        for _ in range(2):
            assert await worker.process_agent_tasks_once(concurrency=1) == 1
            tasks = list(worker._active_agent_tasks)
            if tasks:
                await asyncio.gather(*tasks)

    asyncio.run(scenario())
    with get_db() as conn:
        failed = conn.execute("SELECT status, error FROM agent_tasks WHERE id=99901").fetchone()
        assert failed["status"] == "failed"
        assert "SystemExit" in failed["error"]
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=99902").fetchone()[0] == "done"


@pytest.mark.parametrize("exit_type", [SystemExit, KeyboardInterrupt])
def test_process_exit_from_thread_is_an_ordinary_async_job_failure(exit_type: type[BaseException]) -> None:
    def broken_job() -> None:
        raise exit_type("bad extension")

    async def scenario() -> None:
        # A naked SystemExit in any child Task kills asyncio.run before the
        # parent's exception handler gets a chance to persist the job failure.
        with pytest.raises(RuntimeError, match=exit_type.__name__):
            await asyncio.wait_for(contain_process_exit(asyncio.to_thread(broken_job)), timeout=2)
        with pytest.raises(RuntimeError, match=exit_type.__name__):
            await asyncio.wait_for(_run_sync_job(broken_job), timeout=2)
        assert await asyncio.to_thread(lambda: "next job") == "next job"

    asyncio.run(scenario())


def test_exit_containment_preserves_task_cancellation() -> None:
    async def scenario() -> None:
        task = asyncio.create_task(contain_process_exit(asyncio.sleep(60)))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


@pytest.mark.usefixtures("forven_db")
def test_one_failed_agent_claim_does_not_strand_peers(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timezone

    from forven import runtime_worker as worker
    from forven.db import get_db

    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        for agent in ("worker-a", "worker-b", "worker-c"):
            conn.execute("INSERT INTO agents(id,name,role,enabled,created_at,updated_at) VALUES (?,?,'test',1,?,?)",
                         (agent, agent, now, now))
            conn.execute("INSERT INTO agent_tasks(agent_id,type,title,status,source,created_at) "
                         "VALUES (?,'research','Test claim','pending','user',?)", (agent, now))
        conn.execute("""CREATE TRIGGER fail_one_claim BEFORE UPDATE OF status ON agent_tasks
                        WHEN NEW.agent_id='worker-b' AND NEW.status='running'
                        BEGIN SELECT RAISE(ABORT, 'cannot claim worker-b'); END""")
    monkeypatch.setattr(worker, "_active_agent_tasks", set())
    monkeypatch.setattr(worker, "_agent_claim_lock", None)
    monkeypatch.setattr(worker, "_agent_claim_cursor", 0)
    monkeypatch.setattr(worker, "_mission_handlers", None)
    monkeypatch.setattr(worker, "_headless_task_processing_allowed", lambda: True)
    monkeypatch.setattr(worker, "_recover_durable_completed_creation_tasks", lambda: 0)
    monkeypatch.setattr(worker, "_preempt_research_for_waiting_creation_tasks", lambda: set())
    monkeypatch.setattr("forven.agents.runner.agent_provider_paused", lambda agent: False)
    seen: list[str] = []

    async def complete(agent: dict, task: dict) -> None:
        seen.append(agent["id"])
        with get_db() as conn:
            conn.execute("UPDATE agent_tasks SET status='done' WHERE id=? AND status='running'", (task["id"],))

    monkeypatch.setattr(worker, "run_claimed_agent_task", complete)

    async def scenario() -> None:
        assert await worker.process_agent_tasks_once(concurrency=3) == 2
        await asyncio.gather(*worker._active_agent_tasks)
        with get_db() as conn:
            assert dict(conn.execute("SELECT agent_id,status FROM agent_tasks WHERE agent_id LIKE 'worker-%'")) == {
                "worker-a": "done", "worker-b": "pending", "worker-c": "done",
            }
            conn.execute("DROP TRIGGER fail_one_claim")
        assert await worker.process_agent_tasks_once(concurrency=3) == 1
        await asyncio.gather(*worker._active_agent_tasks)
        assert sorted(seen) == ["worker-a", "worker-b", "worker-c"]

    asyncio.run(scenario())


@pytest.mark.usefixtures("forven_db")
def test_cancelled_brain_dependency_does_not_stop_the_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock

    from forven import runtime_worker as worker
    from forven.db import get_db

    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        conn.executemany(
            """INSERT INTO tasks(id,type,payload,status,priority,source,created_at)
               VALUES (?,'brain_invoke','{}','pending',1,'user',?)""", [(901, now), (902, now)],
        )

    async def run(task: dict) -> None:
        if task["id"] == 901:
            dependency = asyncio.get_running_loop().create_future()
            dependency.cancel()
            await dependency
        with get_db() as conn:
            conn.execute("UPDATE tasks SET status='done' WHERE id=?", (task["id"],))

    monkeypatch.setattr(worker, "_run_brain_task", run)
    monkeypatch.setattr(worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(worker, "_enqueue_skeptic_feedback", lambda: None)
    monkeypatch.setattr(worker, "_dispatch_evidence", lambda: None)
    monkeypatch.setattr("forven.agents.tools_brain.process_pending_skeptic_review", AsyncMock())
    assert asyncio.run(worker.process_brain_tasks_once(limit=2)) == 2
    with get_db() as conn:
        assert dict(conn.execute("SELECT id,status FROM tasks WHERE id IN (901,902)")) == {901: "failed", 902: "done"}


def test_brain_watchdog_preserves_worker_shutdown() -> None:
    from forven import runtime_worker as worker

    async def scenario() -> None:
        started = asyncio.Event()

        async def wait() -> None:
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(worker._run_with_progress_watchdog(wait()))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
