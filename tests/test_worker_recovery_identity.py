"""Recovery, approvals and dispatch must agree on the historical execution worker."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from forven import db, lifecycle, task_progress
from forven.agents import manager
from forven.api_domains import trading
from tests.test_retired_agent_history import _insert_agent, _insert_task, _records


def _old_task(agent: str, kind: str, *, status: str = "running") -> int:
    task = _insert_task(agent, status, kind)
    stamp = "2020-01-01T00:00:00+00:00"
    with db.get_db() as conn:
        conn.execute(
            "UPDATE agent_tasks SET source='user', retry_at=NULL, created_at=?, started_at=?, completed_at=? WHERE id=?",
            (stamp, stamp, stamp if status == "failed" else None, task),
        )
    return task


def test_disabling_after_selection_blocks_claim_until_reenabled(forven_db: Path) -> None:
    _insert_agent("researcher", role="strategy-developer")
    task = _old_task("researcher", "research", status="pending")
    # The headless worker selected this worker before the operator disabled it.
    [picked] = db.get_agents(enabled_only=True)
    manager.update_agent("researcher", enabled=False)
    assert db.claim_pending_agent_tasks(picked["id"]) == []
    assert _records("researcher")[1][task]["status"] == "pending"
    manager.update_agent("researcher", enabled=True)
    assert [row["id"] for row in db.claim_pending_agent_tasks("researcher")] == [task]


@pytest.mark.parametrize("role", ["executor", "strategy-developer"])
@pytest.mark.parametrize("recovery", ["stale", "restart", "checkpoint", "reaper", "interrupt"])
def test_recovery_retains_unresolved_fills_without_replaying_a_retired_order(
    forven_db: Path, role: str, recovery: str,
) -> None:
    agent = "execution-trader"
    _insert_agent(agent, role=role, enabled=int(role == "strategy-developer"))
    task = _old_task(agent, "execution")
    before = _records(agent)[1][task]
    assert trading._pending_execution_trade_ids() == {"order-running"}
    if recovery in {"checkpoint", "interrupt"}:
        task_progress.checkpoint(task, "decision", {"state": "unconfirmed"})
    if recovery == "stale":
        db.recover_stale_running_tasks(stale_minutes=1)
    elif recovery == "reaper":
        assert db.reap_long_running_agent_tasks() == 1
    elif recovery == "interrupt":
        assert task_progress.mark_interrupted([task]) == 1
        assert lifecycle.resume_interrupted_tasks_on_startup() == 0
        assert not task_progress.resume_task(task)
    else:
        db.recover_dangling_runtime_tasks()
    row = _records(agent)[1][task]
    assert row["status"] == ("interrupted" if recovery == "interrupt" else "failed")
    assert trading._pending_execution_trade_ids() == {"order-running"}
    for key in ("input_data", "output_data", "audit_log", "feedback", "error"):
        assert row[key] == before[key]
    assert not db.claim_pending_agent_tasks(agent)
    if recovery in {"checkpoint", "interrupt"}:
        assert task_progress.read_checkpoint(task, "decision") == {"state": "unconfirmed"}


def test_genuine_legacy_research_recovers_without_retrying_a_failed_order(forven_db: Path) -> None:
    agent = "execution-trader"
    _insert_agent(agent, role="strategy-developer")
    research = _old_task(agent, "research")
    failed = _old_task(agent, "execution", status="failed")
    with db.get_db() as conn:
        conn.execute("UPDATE agent_tasks SET error='HTTP 429 rate limit' WHERE id=?", (failed,))
    before = _records(agent)[1][failed]
    recovered = db.recover_stale_running_tasks(stale_minutes=1)
    tasks = _records(agent)[1]
    assert tasks[research]["status"] == "pending"
    assert tasks[failed] == before
    assert recovered == {"agent_requeued": 1, "agent_failed": 0, "brain_requeued": 0}
    assert trading._pending_execution_trade_ids() == set()


@pytest.mark.parametrize("recover", [db.recover_stale_running_tasks, db.recover_dangling_runtime_tasks, db.reap_long_running_agent_tasks])
def test_execution_recovery_cannot_drop_protection_if_the_audit_fails(
    forven_db: Path, recover: Callable[[], object],
) -> None:
    import sqlite3

    _insert_agent("execution-trader", role="executor", enabled=0)
    _old_task("execution-trader", "execution")
    before = _records("execution-trader")
    with db.get_db() as conn:
        conn.execute("""CREATE TRIGGER refuse_recovery_audit BEFORE INSERT ON task_audit_log
                        WHEN NEW.tool_name='execution_recovery_pending'
                        BEGIN SELECT raise(ABORT, 'audit unavailable'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="audit unavailable"):
        recover()
    assert _records("execution-trader") == before
    assert trading._pending_execution_trade_ids() == {"order-running"}


def test_execution_type_normalization_matches_the_claim_guard(forven_db: Path) -> None:
    _insert_agent("execution-trader", role="strategy-developer")
    _old_task("execution-trader", " EXECUTION ")
    assert trading._pending_execution_trade_ids() == {"order-running"}
    assert db.recover_stale_running_tasks()["agent_failed"] == 1
    assert trading._pending_execution_trade_ids() == {"order-running"}
    assert not db.claim_pending_agent_tasks("execution-trader")
