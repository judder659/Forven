"""Clean and abrupt restarts honor the same evidence and retry budget."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from forven import db, lifecycle, task_progress

_ROUND = {
    "has_tools": True,
    "provider": "lmstudio",
    "model_id": "example",
    "messages": [{"role": "user", "content": "private task context"}],
    "inflight": False,
    "intent": None,
}


def _insert(status: str, saved: dict | None = None, kind: str = "generate_strategies") -> int:
    with db.get_db() as conn:
        cursor = conn.execute(
            """INSERT INTO agent_tasks (agent_id, type, title, status, started_at, retry_at, output_data)
               VALUES ('strategy-developer', ?, 'Create', ?, datetime('now'), '2099-01-01', '{"prior":42}')""",
            (kind, status),
        )
        assert cursor.lastrowid is not None
        tid = cursor.lastrowid
    if saved is not None:
        db.kv_set(db.agent_checkpoint_key(tid), saved)
    return tid


def _read(tid: int) -> dict:
    with db.get_db() as conn:
        return dict(conn.execute("SELECT * FROM agent_tasks WHERE id=?", (tid,)).fetchone())


def _resume(status: str) -> int:
    if status == "interrupted":
        return lifecycle.resume_interrupted_tasks_on_startup()
    return db.recover_dangling_runtime_tasks()["agent_requeued"]


def test_worker_progress_counts_without_disclosing_context(forven_db: Path) -> None:
    tid = _insert("interrupted", _ROUND)
    task, = task_progress.list_resumable_tasks(include_payload=False)
    assert task["checkpoint_count"] == 1 and task["latest_checkpoint"]["key"] == "agent_checkpoint"
    assert "private task context" not in json.dumps(task)
    assert task["latest_checkpoint"]["payload"] is None
    assert not task["review_receipt"]
    task_progress.checkpoint(tid, "phase", {"progress": 1})
    assert task_progress.list_resumable_tasks()[0]["checkpoint_count"] == 2


@pytest.mark.parametrize("status", ["running", "interrupted"])
def test_complete_worker_round_can_resume_once_without_losing_work(forven_db: Path, status: str) -> None:
    tid = _insert(status, _ROUND)
    assert _resume(status) == 1 and _resume(status) == 0
    task = _read(tid)
    assert task["status"] == "pending"
    assert task["started_at"] is task["completed_at"] is task["retry_at"] is None
    assert json.loads(task["output_data"]) == {"prior": 42, "restart_requeues": 1}
    assert db.kv_get(db.agent_checkpoint_key(tid)) == _ROUND


def test_clean_and_crash_restarts_share_a_retry_budget(forven_db: Path) -> None:
    tid = _insert("interrupted", _ROUND)
    for status, count in [("interrupted", 1), ("running", 1), ("interrupted", 0)]:
        with db.get_db() as conn:
            conn.execute("UPDATE agent_tasks SET status=? WHERE id=?", (status, tid))
        assert _resume(status) == count
    assert _read(tid)["status"] == "interrupted"
    assert json.loads(_read(tid)["output_data"])["restart_requeues"] == 2


@pytest.mark.parametrize("status", ["running", "interrupted"])
def test_restart_does_not_replay_unconfirmed_effects_or_incomplete_rounds(forven_db: Path, status: str) -> None:
    ids = [
        _insert(status, None),
        _insert(status, _ROUND, "trade_execution"),
        _insert(status, {**_ROUND, "messages": []}, "research"),
        _insert(status, {**_ROUND, "intent": {"name": "write_file"}}, "general"),
        _insert(status, {**_ROUND, "inflight": True}, "analysis"),
        _insert(status, {**_ROUND, "provider": ""}),
        _insert(status, {**_ROUND, "messages": ["malformed"]}),
        _insert(status, _ROUND, "research"),
        _insert(status, _ROUND, "research"),
        _insert(status, _ROUND, "research"),
    ]
    db.insert_approval("task_approval", target_type="task", target_id=str(ids[-1]))
    with db.get_db() as conn:
        conn.execute("UPDATE agent_tasks SET dismissed_at=datetime('now') WHERE id=?", (ids[-2],))
        conn.execute("UPDATE kv SET value='bad' WHERE key=?", (db.agent_checkpoint_key(ids[-3]),))
    assert _resume(status) == 0
    assert all(_read(t)["status"] != "pending" for t in ids)
    if status == "interrupted":
        for tid in [ids[2], ids[3], ids[4], *ids[-3:]]:
            assert not task_progress.resume_task(tid)
        assert ids[-2] not in {row["id"] for row in task_progress.list_resumable_tasks()}


@pytest.mark.parametrize("status", ["running", "interrupted"])
def test_restart_respects_provider_receipts_and_free_routes(forven_db: Path, status: str) -> None:
    uncertain, held, free = [_insert(status, _ROUND) for _ in range(3)]
    with db.get_db() as conn:
        conn.executemany(
            """INSERT INTO agent_call_reservations
               (id, task_id, agent_id, provider, model_id, requested_at, max_cost_microusd, capped, state, updated_at)
               VALUES (?, ?, 'strategy-developer', ?, 'example', datetime('now'), ?, ?, ?, datetime('now'))""",
            [
                ("1", uncertain, "remote", None, 0, "unverified"),
                ("2", held, "remote", 100, 1, "held"),
                ("3", free, "lmstudio", 0, 1, "pending"),
            ],
        )
    if status == "interrupted":
        assert not task_progress.resume_task(held)
    assert _resume(status) == 1
    assert _read(free)["status"] == "pending"
    assert _read(held)["status"] == "blocked"
    assert _read(uncertain)["status"] != "pending"
    if status == "interrupted":
        task, = task_progress.list_resumable_tasks(include_payload=False)
        assert task["id"] == uncertain and task["review_receipt"]


def test_run_lists_distinguish_receipt_holds_from_review_only_receipts(forven_db: Path) -> None:
    from forven.api_domains.tasks import get_task_containers

    unverified, held = [_insert("interrupted", kind="research") for _ in range(2)]
    with db.get_db() as conn:
        conn.executemany(
            """INSERT INTO agent_call_reservations
               (id, task_id, agent_id, provider, model_id, requested_at, max_cost_microusd, capped, state, updated_at)
               VALUES (?, ?, 'strategy-developer', 'remote', 'example', datetime('now'), ?, ?, ?, datetime('now'))""",
            [
                ("review-only", unverified, None, 0, "unverified"),
                ("held", held, 100, 1, "held"),
            ],
        )
    interrupted = {task["id"]: task for task in task_progress.list_resumable_tasks(include_payload=False)}
    assert interrupted[unverified]["checkpoint_count"] == 0 and interrupted[unverified]["review_receipt"]
    assert not interrupted[unverified]["provider_receipt_hold"]
    assert interrupted[held]["provider_receipt_hold"]
    assert not task_progress.resume_task(held)
    assert _resume("interrupted") == 0

    blocked, = get_task_containers(status="blocked")["tasks"]
    assert blocked["id"] == held and blocked["provider_receipt_hold"]
    with db.get_db() as conn:
        conn.execute("UPDATE agent_call_reservations SET state='settled' WHERE id='held'")
    blocked, = get_task_containers(status="blocked")["tasks"]
    assert not blocked["provider_receipt_hold"]
    assert task_progress.resume_task(unverified)


@pytest.mark.parametrize("status", ["running", "interrupted"])
def test_unlimited_profile_releases_only_verified_free_calls(forven_db: Path, status: str) -> None:
    from forven.agent_billing import reserve_call

    db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": 0})
    free, unknown, paid, tool = [_insert(status, _ROUND) for _ in range(4)]
    db.kv_set(db.agent_checkpoint_key(tool), {**_ROUND, "inflight": True})
    for tid in (free, unknown, paid, tool):
        call = reserve_call(
            "openrouter", "vendor/model:free", task_id=tid, agent_id="strategy-developer", token="",
        )
        assert call and not call.capped and call.max_cost_microusd == 0
    with db.get_db() as conn:
        conn.executemany(
            """INSERT INTO agent_call_reservations
               (id, task_id, agent_id, provider, model_id, requested_at, max_cost_microusd, capped, state, updated_at)
               VALUES (?, ?, 'strategy-developer', 'remote', 'model', datetime('now'), ?, 0, ?, datetime('now'))""",
            [("uncertain", unknown, None, "pending"), ("paid", paid, 100, "held")],
        )
    assert _resume(status) == 1
    assert _read(free)["status"] == "pending"
    assert _read(unknown)["status"] == "blocked"
    assert _read(paid)["status"] == _read(tool)["status"] == "blocked"
    with db.get_db() as conn:
        assert dict(conn.execute("SELECT id,state FROM agent_call_reservations WHERE provider='remote'")) == {
            "uncertain": "pending", "paid": "held",
        }
        assert conn.execute(
            "SELECT COUNT(*) FROM agent_call_reservations WHERE state='released' AND reason='interrupted_free_route'",
        ).fetchone()[0] == 4


@pytest.mark.parametrize("recovery", ["crash", "stale", "claim"])
def test_uncapped_hosted_request_cannot_be_replayed_without_a_receipt(
    forven_db: Path, recovery: str,
) -> None:
    from forven.agent_billing import BillingHold, reserve_call, settle_call

    db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": 0})
    status = "pending" if recovery == "claim" else "running"
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO agent_tasks(id,type,agent_id,status,source,started_at) "
            "VALUES(77,'research','reader',?,'user',datetime('now','-20 minutes'))", (status,),
        )
        conn.execute(
            "INSERT INTO tasks(id,type,payload,status,source,claimed_at) "
            "VALUES(77,'brain_invoke','{}',?,'user',datetime('now','-20 minutes'))", (status,),
        )
    calls = []
    for task_id, agent in ((77, "reader"), (-77, "brain")):
        call = reserve_call("openai", "gpt-4o-mini", task_id=task_id, agent_id=agent, token="")
        assert call and call.max_cost_microusd is None
        calls.append(call)
    if recovery != "claim":
        result = db.recover_dangling_runtime_tasks() if recovery == "crash" else db.recover_stale_running_tasks()
        assert result["agent_requeued"] == result["brain_requeued"] == 0
        assert result["agent_blocked"] == result["brain_blocked"] == 1
    assert not db.claim_pending_agent_tasks("reader")
    assert not db.claim_pending_tasks("brain_invoke")
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=77").fetchone()[0] == "blocked"
        assert conn.execute("SELECT status FROM tasks WHERE id=77").fetchone()[0] == "blocked"
    for call in calls:
        with pytest.raises(BillingHold, match="receipt"):
            reserve_call("openai", call.model_id, task_id=call.task_id, agent_id=call.agent_id, token="")
        settle_call(call.id, {"input_tokens": 80, "output_tokens": 8})
        with db.get_db() as conn:
            assert not db.unresolved_agent_call(conn, call.task_id)
    # A late receipt resolves the billing hold without starting another run.
    assert not db.claim_pending_agent_tasks("reader")
    assert not db.claim_pending_tasks("brain_invoke")


@pytest.mark.parametrize("reentry", ["crash", "shutdown", "resume", "checkpoint"])
def test_first_scheduler_tick_after_resume_gives_work_a_fresh_pending_lifetime(
    forven_db: Path, reentry: str,
) -> None:
    from forven import scheduler
    from forven.agents.execution_state import resume_checkpoint

    status = {"crash": "running", "checkpoint": "blocked"}.get(reentry, "interrupted")
    tid = _insert(status, _ROUND)
    with db.get_db() as conn:
        conn.execute("UPDATE agent_tasks SET created_at='2020-01-01', retry_at=NULL WHERE id=?", (tid,))
        # The Brain queue has independent IDs. An old unclaimed item should
        # still expire, even if its ID happens to match the restored task.
        conn.execute("INSERT INTO tasks(id,type,created_at) VALUES(?,'brain_invoke','2020-01-01')", (tid,))
    if reentry == "resume":
        assert task_progress.resume_task(tid)
    elif reentry == "checkpoint":
        assert resume_checkpoint(tid)["ok"]
    else:
        assert _resume(status) == 1
    scheduler._expire_old_pending_tasks()
    row = _read(tid)
    assert row["status"] == "pending" and row["created_at"] == "2020-01-01" and row["retry_at"] is None
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0] == "cancelled"
        marker = f"{db.QUEUE_REENTRY_PREFIX}{tid}"
        assert conn.execute("UPDATE kv SET updated_at='2020-01-02' WHERE key=?", (marker,)).rowcount == 1
    scheduler._expire_old_pending_tasks()
    assert _read(tid)["status"] == "cancelled"
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM kv WHERE key=?", (marker,)).fetchone()


def test_graceful_exit_after_registration_does_not_generate_twice(forven_db: Path) -> None:
    from forven.hypotheses import create_hypothesis

    idea = create_hypothesis(
        title="Basis fade", market_thesis="t", mechanism="m", disproof="d",
        lane="research", source_type="test", target_assets=["BTC/USDT"], target_timeframes=["1h"],
    )
    tid = _insert("interrupted", _ROUND)
    with db.get_db() as conn:
        conn.execute("INSERT INTO strategies(id, name, hypothesis_id) VALUES ('S-TEST', 'test', ?)", (idea["id"],))
        conn.execute("UPDATE agent_tasks SET strategy_id='S-TEST' WHERE id=?", (tid,))
    assert lifecycle.resume_interrupted_tasks_on_startup() == 0
    assert _read(tid)["status"] == "done"
    assert not task_progress.resume_task(tid)
