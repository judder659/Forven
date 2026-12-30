"""Phase 0 agent and scheduler invariants. Run in tests/ with the isolated forven_db fixture."""

from __future__ import annotations

import asyncio
import json
import socket
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NoReturn
from unittest.mock import AsyncMock

import httpx
import pytest

from forven import (
    ai,
    db,
    model_routing,
    model_selection,
    runtime_worker,
    scheduler,
    system_pause,
)
from forven.agent_billing import BillingHold, agent_text_sync
from forven.agents import providers, runner, tools_core, tools_research
from forven.auth import store
from forven.strategy_creation import submit_idea


@pytest.fixture(autouse=True)
def isolated(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow only synthetic data, fake credentials and in-process recording transports."""

    def deny(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("Unexpected network access")

    for method in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, method, deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr("forven.reporter.broadcast_agent_task", AsyncMock())
    monkeypatch.setattr(
        runner, "_should_queue_brain_callback_for_completed_task", lambda **kw: False
    )
    monkeypatch.setattr(runner, "append_workspace", lambda *a, **kw: None)
    monkeypatch.setattr(runner, "build_agent_context", lambda *a, **kw: "fixture")
    monkeypatch.setattr("forven.context.build_brain_context", lambda *a: "fixture")
    monkeypatch.setattr(runner, "record_call_failure", lambda *a, **kw: None)
    assert db.FORVEN_DB == forven_db
    system_pause.set_system_mode("auto")


def _rows(sql: str) -> list[dict[str, Any]]:
    with db.get_db() as conn:
        return [dict(row) for row in conn.execute(sql)]


def _brain_tasks() -> list[dict[str, Any]]:
    return _rows("SELECT * FROM tasks WHERE type='brain_invoke' ORDER BY id")


def _jobs() -> list[dict[str, Any]]:
    return _rows("SELECT * FROM scheduler_jobs WHERE id LIKE 'probe-%' ORDER BY id")


def _schedule(now: datetime, name: str = "probe-1") -> None:
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO scheduler_jobs
               (id,name,enabled,schedule_type,schedule_expr,timezone,command,payload,next_run_at)
               VALUES (?, 'fixture', 1, 'interval', '3600000', 'UTC', 'noop', ?, ?)""",
            (
                name,
                json.dumps({"kind": "brain_invoke", "message": "example"}),
                (now - timedelta(seconds=5)).isoformat(),
            ),
        )


class SimulatedStop(BaseException):
    """Stop at a durable boundary without invoking normal failure handlers."""


def _interrupt(*args: object, **kwargs: object) -> NoReturn:
    raise SimulatedStop()


@pytest.mark.parametrize("interrupted", [False, True], ids=["clean", "interrupted"])
def test_one_enqueue_per_due_slot(
    monkeypatch: pytest.MonkeyPatch, interrupted: bool
) -> None:
    now = datetime.now(timezone.utc)
    _schedule(now)
    snapshot = _jobs()
    if interrupted:
        with monkeypatch.context() as crash:
            crash.setattr(scheduler, "_update_job_state", _interrupt)
            with pytest.raises(SimulatedStop):
                asyncio.run(scheduler._dispatch_due_jobs(snapshot, now))
    else:
        asyncio.run(scheduler._dispatch_due_jobs(snapshot, now))
    assert len(_brain_tasks()) == 1
    later = now + timedelta(minutes=12)
    scheduler.recover_stale_scheduler_job_locks(later)
    asyncio.run(
        scheduler._dispatch_due_jobs(_jobs() if interrupted else snapshot, later)
    )
    assert [row["id"] for row in _brain_tasks()] == [1]


def test_manual_mode_stops_unclaimed_jobs_in_current_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(timezone.utc)
    _schedule(now)
    _schedule(now, "probe-2")
    started: list[str] = []

    async def record(job: dict[str, Any]) -> tuple[str, None]:
        started.append(system_pause.get_system_mode())
        system_pause.set_system_mode("manual")
        return "ok", None

    monkeypatch.setattr(scheduler, "run_job", record)
    asyncio.run(scheduler._dispatch_due_jobs(_jobs(), now))
    assert started == ["auto"]


@dataclass
class RecordingTransport:
    """Issue one tool invocation on a fresh prompt and finish after its result."""

    tool: str = "write_file"
    count: int = 1
    disconnect_on_second: bool = False
    requests: list[tuple[str, str]] = field(default_factory=list)
    effects: list[str] = field(default_factory=list)

    def reply(self, url: str, body: dict[str, Any]) -> httpx.Response:
        role = body["messages"][-1]["role"]
        self.requests.append((body["model"], role))
        if self.disconnect_on_second and len(self.requests) == 2:
            raise httpx.ConnectError("fixture unavailable before contact")
        calls = []
        if role == "user" and "tools" in body:
            assert self.tool in {t["function"]["name"] for t in body["tools"]}
            for index in range(self.count):
                args = (
                    {"path": "notes/fixture.md", "content": str(index)}
                    if self.tool == "write_file"
                    else {"hypothesis_id": "fixture", "record_gaps": False}
                )
                calls.append(
                    {
                        "id": f"op-{index}",
                        "type": "function",
                        "function": {"name": self.tool, "arguments": json.dumps(args)},
                    }
                )
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "{}",
                            "tool_calls": calls,
                        },
                        "finish_reason": "tool_calls" if calls else "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 10,
                    "total_tokens": 110,
                },
            },
        )


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> RecordingTransport:
    fake = RecordingTransport()

    async def post(
        client: httpx.AsyncClient, url: str, **kwargs: Any
    ) -> httpx.Response:
        return fake.reply(url, kwargs["json"])

    def token(name: str) -> str:
        if name == "lmstudio":
            return ""
        if name == "openai":
            return "synthetic"
        raise ValueError("Unconfigured fixture provider")

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    for module in (ai, store):
        monkeypatch.setattr(module, "get_token", token)
    for module in (providers, store):
        monkeypatch.setattr(
            module, "get_profile", lambda name: {"base_url": "http://127.0.0.1:1234"}
        )
    monkeypatch.setattr(
        tools_core,
        "append_workspace",
        lambda path, content: fake.effects.append(content),
    )
    monkeypatch.setattr(
        "forven.workspace.read_workspace", lambda *a, **kw: "".join(fake.effects)
    )
    db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": 1.0})
    model_routing.update_model_routing(
        {
            "provider_priority": ["openai", "lmstudio"],
            "default_models": {"openai": "gpt-4o-mini", "lmstudio": "local-model"},
        }
    )
    for provider in ("lmstudio", "openai"):
        model_selection.mark_provider_connected(provider)
    model_selection.enable_enforcement()
    assert {
        ("openai", "gpt-4o-mini"),
        ("lmstudio", "local-model"),
    } <= model_selection.allowed_pairs()
    return fake


def _queue_brain() -> int:
    with db.get_db() as conn:
        return db.create_pending_task(
            conn, "brain_invoke", {"source": "scheduler", "message": "append once"}
        )


def _run_worker(provider: str, model: str) -> str:
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO agents(id,name,role,instructions,model,model_id,enabled,created_at)
                        VALUES('strategy-developer','Strategy Developer','strategy-developer','fixture',?,?,1,datetime('now'))""",
            (provider, model),
        )
        conn.execute("""INSERT INTO agent_tasks(agent_id,type,title,description,status,created_at,source)
                        VALUES('strategy-developer','analysis','fixture','review','pending',datetime('now'),'user')""")
        agent = dict(
            conn.execute(
                "SELECT * FROM agents WHERE id='strategy-developer'"
            ).fetchone()
        )
    (task,) = db.claim_pending_agent_tasks(agent["id"])
    asyncio.run(runner.run_agent_task(agent, task))
    return _rows("SELECT status FROM agent_tasks WHERE agent_id='strategy-developer'")[
        0
    ]["status"]


@pytest.mark.parametrize("failure", ["none", "disconnect", "restart"])
def test_brain_effect_is_not_replayed(
    transport: RecordingTransport, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    task_id = _queue_brain()
    if failure == "restart":
        (task,) = db.claim_pending_tasks("brain_invoke")
        with monkeypatch.context() as crash:
            crash.setattr(providers.OpenAIProvider, "append_tool_results", _interrupt)
            with pytest.raises(SimulatedStop):
                asyncio.run(runtime_worker._run_brain_task(task))
        assert _rows("SELECT task_id,state,capped FROM agent_call_reservations") == [
            {"task_id": -task_id, "state": "settled", "capped": 1}
        ]
        db.recover_dangling_runtime_tasks()
        db.recover_dangling_runtime_tasks()
    else:
        transport.disconnect_on_second = failure == "disconnect"
        asyncio.run(runtime_worker.process_brain_tasks_once())
        with db.get_db() as conn:
            conn.execute("UPDATE tasks SET retry_at=NULL WHERE id=?", (task_id,))
    assert transport.effects == ["0"]
    if _brain_tasks()[0]["status"] == "pending":
        asyncio.run(runtime_worker.process_brain_tasks_once())
    assert transport.effects == ["0"], transport.requests
    assert _brain_tasks()[0]["status"] in {"done", "blocked"}


def test_brain_checks_ownership_before_each_tool(
    transport: RecordingTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = _queue_brain()
    transport.count = 2

    def cancel_after_append(path: str, content: str) -> None:
        transport.effects.append(content)
        with db.get_db() as conn:
            conn.execute("UPDATE tasks SET status='cancelled' WHERE id=?", (task_id,))

    monkeypatch.setattr(tools_core, "append_workspace", cancel_after_append)
    asyncio.run(runtime_worker.process_brain_tasks_once())
    assert _brain_tasks()[0]["status"] == "cancelled"
    assert transport.effects == ["0"]


def test_worker_holds_uncertain_write(
    transport: RecordingTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    def late_ack(path: str, content: str) -> NoReturn:
        transport.effects.append(content)
        raise asyncio.TimeoutError("fixture lost the acknowledgement")

    monkeypatch.setattr(tools_core, "append_workspace", late_ack)
    status = _run_worker("openai", "gpt-4o-mini")
    assert transport.effects == ["0"]
    assert status == "blocked", transport.requests


def test_free_worker_cannot_dispatch_paid_artifact_tool(
    transport: RecordingTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": 0.000001})
    transport.tool = "extrapolate_strategy_spec_from_artifact"
    monkeypatch.setattr(
        tools_research,
        "list_hypothesis_artifacts",
        lambda _: [{"id": "a", "cached_content": "synthetic source"}],
    )
    with pytest.raises(BillingHold):
        agent_text_sync(
            "openai", "gpt-4o-mini", agent_id="strategy-developer", prompt="fixture"
        )
    assert not transport.requests
    _run_worker("lmstudio", "local-model")
    ledger = _rows("SELECT provider,model_id,cost_usd FROM agent_model_calls")
    assert transport.requests and transport.requests[0] == ("local-model", "user")
    assert all(model == "local-model" for model, _ in transport.requests), (
        transport.requests,
        ledger,
    )


def test_idea_receipt_survives_restart_without_merging_a_new_key() -> None:
    first = submit_idea(text=" synthetic ", submission_id="fixture-a")
    assert first["ok"]
    db.recover_dangling_runtime_tasks()
    retry = submit_idea(text="synthetic", submission_id="fixture-a")
    second = submit_idea(text="synthetic", submission_id="fixture-b")
    assert retry["disposition"] == "reused" and first["task_id"] == retry["task_id"]
    assert second["ok"] and second["task_id"] != first["task_id"]
    assert (
        submit_idea(text="other", submission_id="fixture-a")["error_code"]
        == "submission_conflict"
    )
