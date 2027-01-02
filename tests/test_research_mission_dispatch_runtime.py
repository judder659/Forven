"""Exercise existing owners and a recorded unlinked idea with no provider or venue access."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from forven import bot, db, runtime_worker, strategy_creation, system_pause
from forven.agents import runner
from forven.agents.execution_state import ExecutionState, load_execution
from tests.test_agent_dispatch_safety import DEV, Transport, transport as transport


@pytest.fixture
def owners(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A real task, a busy comparison handler and the shared Simulation Agent."""
    events: list[str] = []
    thread = threading.get_ident()

    def ready() -> bool:
        assert threading.get_ident() != thread
        return True

    def process() -> bool:
        assert threading.get_ident() != thread
        events.append("mission")
        return True

    async def generic(agent: dict, task: dict) -> dict:
        assert task["type"] == "manual"
        events.append("legacy")
        return {}

    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "_mission_handlers", None)
    monkeypatch.setattr(runtime_worker, "_mission_turn", True)
    monkeypatch.setattr(runtime_worker, "_active_agent_tasks", set())
    monkeypatch.setattr(runtime_worker, "_agent_claim_lock", None)
    monkeypatch.setattr(runtime_worker, "_run_agent_task", generic)
    monkeypatch.setattr(runner, "run_agent_task", generic)
    monkeypatch.setattr(runner, "agent_provider_paused", lambda agent: False)
    with db.get_db_immediate() as conn:
        conn.execute(
            "INSERT INTO agents(id,name,role) VALUES ('simulation-agent','Simulation Agent','simulation-agent')"
        )
        db.create_task_container(conn, "simulation-agent", "manual", "Ordinary task", "", {}, source="user")
    runtime_worker.on_research_missions(ready, process)
    return events


@pytest.mark.parametrize("gateway", [False, True])
def test_both_existing_workers_share_the_slot_fairly(owners: list[str], gateway: bool) -> None:
    system_pause.set_system_mode("auto")
    client = SimpleNamespace(_maybe_recover_stale_tasks=AsyncMock(), _active_agent_task_ids=set())

    async def rounds() -> None:
        for _ in range(3):
            if gateway:
                await bot.ForvenBot._process_agent_tasks(client)
            else:
                assert await runtime_worker.process_agent_tasks_once(concurrency=1) == 1

    asyncio.run(rounds())
    assert owners == ["mission", "legacy", "mission"]


def test_manual_work_never_revives_the_headless_legacy_queue_or_duplicates_a_gateway(
    owners: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    system_pause.set_system_mode("manual")
    assert asyncio.run(runtime_worker.process_agent_tasks_once(concurrency=0)) == 0
    assert asyncio.run(runtime_worker.process_agent_tasks_once()) == 1
    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: True)
    assert asyncio.run(runtime_worker.process_agent_tasks_once()) == 0
    assert owners == ["mission"]
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM agent_tasks").fetchone()[0] == "pending"


def test_busy_comparison_retains_one_worker_until_its_boundary(
    owners: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    system_pause.set_system_mode("auto")
    monkeypatch.setattr(runtime_worker, "_AGENT_TASK_COMPLETION_GRACE_SECONDS", 0.01)
    started, release = threading.Event(), threading.Event()

    def wait_for_next_poll() -> bool:
        owners.append("mission")
        started.set()
        return release.wait(10)

    runtime_worker.on_research_missions(lambda: True, wait_for_next_poll)

    async def run() -> None:
        try:
            assert await runtime_worker.process_agent_tasks_once(concurrency=2) == 1
            assert await asyncio.to_thread(started.wait, 5)
            assert await runtime_worker.process_agent_tasks_once(concurrency=2) == 0
            assert owners == ["mission"]
        finally:
            release.set()
            await asyncio.gather(*runtime_worker._active_agent_tasks)

    asyncio.run(run())


def test_lost_race_does_not_report_a_second_claim(owners: list[str]) -> None:
    system_pause.set_system_mode("manual")
    runtime_worker.on_research_missions(lambda: True, lambda: False)
    assert asyncio.run(runtime_worker.process_agent_tasks_once()) == 0
    assert not owners


def test_runtime_owner_drains_one_synthetic_comparison_in_manual_mode(
    owners: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import runtime_stack
    from forven.research_missions import commands, queries, worker
    from forven.research_missions.models import Command, CreateMission, Limits

    monkeypatch.setenv("FORVEN_RESEARCH_MISSIONS", "1")
    monkeypatch.setattr("forven.config.get_execution_mode", lambda: "paper")
    monkeypatch.setattr(runtime_stack, "STOPPING", threading.Event())
    monkeypatch.setattr(runtime_worker, "_mission_handlers", None)
    # Restore the pre-test scheduler handlers after exercising the composition root.
    for name in ("on_live_attribution", "on_live_engine_replay", "on_scheduled_backup"):
        monkeypatch.setattr("forven.scheduler." + name, lambda callback: None)
    system_pause.set_system_mode("manual")
    capability = queries.capability()
    draft = commands.create(CreateMission(
        submission_id="runtime-owner", objective="Compare the declared BTC entry filter.",
        market=capability["market"], timeframe=capability["timeframe"], source="synthetic",
        rule_digest=capability["rule_digest"], limits=Limits(
            max_cost_microusd=0, max_experiments=1, max_tokens=capability["fixture_tokens"],
            deadline=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        ),
    ))
    started = commands.execute(draft["id"], Command(
        command_id="start-runtime-owner", expected_version=draft["version"], action="start",
    ))
    assert started["state"] == "active" and worker.has_work()

    async def run() -> None:
        # A control-plane-only process never registers a worker.
        assert await runtime_worker.process_agent_tasks_once() == 0
        runtime_stack.configure_scheduler()
        runtime_stack.STOPPING.set()
        assert await runtime_worker.process_agent_tasks_once() == 0
        runtime_stack.STOPPING.clear()
        assert await runtime_worker.process_agent_tasks_once(concurrency=1) == 1
        await asyncio.gather(*runtime_worker._active_agent_tasks)
        assert await runtime_worker.process_agent_tasks_once() == 0

    asyncio.run(run())
    result = queries.detail(draft["id"])
    assert result["state"] == "completed", result.get("reason")
    assert not owners and not worker.has_work()
    assert result["usage"]["experiments"] == 1
    assert result["usage"]["tokens"] == capability["fixture_tokens"]
    with db.get_db() as conn:
        row = conn.execute("SELECT * FROM agent_tasks WHERE type='research_comparison'").fetchone()
        assert row["status"] == "done" and json.loads(row["output_data"])["verified"]
        assert conn.execute("SELECT status FROM agent_tasks WHERE type='manual'").fetchone()[0] == "pending"
        assert not conn.execute("SELECT 1 FROM tasks WHERE type='brain_invoke'").fetchone()
    db.factory_reset([key for key in db.FACTORY_RESET_CATEGORIES if key != "agent_task_history"])
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM agent_tasks").fetchone()
        assert conn.execute(
            """SELECT COUNT(*) FROM research_reservations r JOIN agent_call_reservations c USING(id)
               JOIN agent_model_calls m USING(id) WHERE r.mission_id=? AND r.state='settled' AND c.state='settled'""",
            (draft["id"],),
        ).fetchone()[0] == 1
    history = queries.detail(draft["id"])
    assert history["usage"] == result["usage"]
    assert history["attempts"][0]["missing_reason"]


def test_unlinked_idea_records_its_first_effect_and_refuses_blind_recovery(
    transport: Transport, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cut execution after hypothesis creation and before the durable effect acknowledgement."""
    monkeypatch.delenv("FORVEN_RESEARCH_MISSIONS", raising=False)
    request = {"text": "Test the BTC funding fade", "submission_id": "recorded-idea"}
    receipt = strategy_creation.submit_idea(**request)
    assert receipt["ok"] and receipt["disposition"] == "created"
    assert strategy_creation.submit_idea(**request)["task_id"] == receipt["task_id"]
    task, = db.claim_pending_agent_tasks(DEV)
    assert task["id"] == receipt["task_id"] and task["source"] == "user"
    assert task["type"] == "generate_strategies" and task["status"] == "running"
    assert json.loads(task["input_data"])["origin_mode"] == "operator_idea"
    with db.get_db() as conn:
        agent = dict(conn.execute("SELECT * FROM agents WHERE id=?", (DEV,)).fetchone())

    def interruption(state: ExecutionState, result: str) -> None:
        assert json.loads(result)["ok"] is True
        assert state.checkpoint["intent"]["name"] == "create_hypothesis"
        raise asyncio.CancelledError

    monkeypatch.setattr(ExecutionState, "finish_effect", interruption)
    transport.turns = [[("create_hypothesis", {
        "title": "Recorded BTC funding fade", "market_thesis": "High positive funding marks crowded longs.",
        "mechanism": "Longs pay to hold and unwind on small shocks.",
        "disproof": "The top funding decile loses money after costs over the stated range.",
        "target_assets": ["BTC/USDT"], "target_timeframes": ["4h"],
    })]]
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runner.run_agent_task(agent, task))
    assert len(transport.requests) == 1
    assert load_execution(task["id"], DEV).checkpoint["inflight"] is True
    with db.get_db() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM hypotheses WHERE title='Recorded BTC funding fade' AND origin_agent_id=?", (DEV,),
        ).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM research_attempts").fetchone()[0] == 0
        assert conn.execute(
            """SELECT COUNT(*) FROM agent_model_calls m JOIN agent_call_reservations r ON r.id=m.id
               WHERE r.task_id=? AND r.state='settled'""", (task["id"],),
        ).fetchone()[0] == 1
    assert db.recover_dangling_runtime_tasks()["agent_blocked"] == 1
    with db.get_db() as conn:
        row = conn.execute("SELECT status, error FROM agent_tasks WHERE id=?", (task["id"],)).fetchone()
        assert row["status"] == "blocked" and "prior tool was interrupted" in row["error"]
    assert load_execution(task["id"], DEV).checkpoint["inflight"] is True
    assert db.claim_pending_agent_tasks(DEV) == []
    assert strategy_creation.submit_idea(**request)["task_id"] == task["id"]
    assert len(transport.requests) == 1
