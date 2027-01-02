"""Gate D invariants for real headless workers, a test database and a recording transport.

Run as a pytest file in the isolated tests/ tree. No real providers or networks.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn
from unittest.mock import AsyncMock

import httpx
import pytest

from forven import (
    agent_billing,
    ai,
    billing_guard,
    db,
    hypotheses,
    model_selection,
    runtime_worker,
    scheduler,
    system_pause,
    workspace,
)
from forven.agents import manager, providers, tool_definitions, tool_registry
from forven.auth import store

DEV = "strategy-developer"
EX = "extrapolate_strategy_spec_from_artifact"
PATH = "notes/paper-review.md"
TEXT = "Synthetic paper review entry.\n"
CACHE = "Synthetic cached article content only seen through artifact lookup."
LIST = "list_hypothesis_artifacts"


def rows(sql: str) -> list[dict]:
    with db.get_db() as conn:
        return [dict(row) for row in conn.execute(sql)]


class Crash(BaseException):
    pass


class RecordingTransport:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.case = ""
        self.hid = ""
        self.offered: list[set[str]] = []
        self.release_ack = threading.Event()

    async def post(self, url: str, body: dict) -> httpx.Response:
        messages = body["messages"]
        role = messages[-1]["role"]
        names = {t["function"]["name"] for t in body.get("tools", [])}
        self.offered.append(names)
        self.calls.append(
            {
                "url": url,
                "model": body["model"],
                "role": role,
                "messages": json.loads(json.dumps(messages)),
            }
        )
        i = len(self.calls)
        if not self.hid and i == 2:
            if self.case == "disconnect":
                raise httpx.ConnectError("fixture unavailable before contact")
            if self.case == "ambiguous":
                raise httpx.ReadTimeout("fixture ambiguous failure")
        out = []

        def tool(name: str, args: dict) -> None:
            assert name in names
            out.append(
                {
                    "id": f"op-{i}-{len(out)}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            )

        if names and self.hid:
            if role == "user":
                assert self.hid in messages[-1]["content"]
                tool(LIST, {"hypothesis_id": self.hid})
            elif role == "tool" and i == 2 and EX in names:
                assert CACHE in messages[-1]["content"] or self.case == "empty"
                tool(EX, {"hypothesis_id": self.hid})
        elif names and self.case == "tool_timeout" and role == "tool" and i == 2:
            self.release_ack.set()
            assert "timed out" in messages[-1]["content"]
            tool("write_file", {"path": PATH, "content": TEXT})
        elif names and role == "user":
            assert PATH in messages[-1]["content"]
            tool("write_file", {"path": PATH, "content": TEXT})
            if self.case == "stale":
                tool("write_file", {"path": PATH, "content": "second\n"})
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "{}",
                            "tool_calls": out,
                        },
                        "finish_reason": "tool_calls" if out else "stop",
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
def env(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> RecordingTransport:
    def deny(*args: object, **kw: object) -> NoReturn:
        pytest.fail("Unexpected network access")

    for method in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, method, deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr("forven.reporter.broadcast_agent_task", AsyncMock())
    monkeypatch.setattr("forven.context._format_market_regime", lambda: "")
    monkeypatch.setattr("forven.context._format_portfolio_status", lambda: "")
    monkeypatch.setattr(manager, "WORKSPACE_DIR", workspace.WORKSPACE_DIR)
    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    fake = RecordingTransport()

    async def post(client: httpx.AsyncClient, url: str, **kw: Any) -> httpx.Response:
        return await fake.post(url, kw["json"])

    def token(name: str) -> str:
        if name == "lmstudio":
            return ""
        if name == "openai":
            return "synthetic"
        raise ValueError("No such synthetic provider")

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    for mod in (ai, store):
        monkeypatch.setattr(mod, "get_token", token)
    for mod in (providers, store):
        monkeypatch.setattr(
            mod,
            "get_profile",
            lambda name: (
                {"base_url": "http://127.0.0.1:1234"} if name == "lmstudio" else None
            ),
        )
    from forven.bot import seed_default_agents

    assert db.FORVEN_DB == forven_db
    assert workspace.WORKSPACE_DIR == forven_db.parent / "workspace"
    assert system_pause.get_system_mode() == "manual"
    assert billing_guard.get_daily_cost_cap() == 0
    for name in ("openai", "lmstudio"):
        model_selection.mark_provider_connected(name)
    model_selection.enable_enforcement()
    seed_default_agents()
    assert manager.update_agent(DEV, model="lmstudio", model_id="local-model")
    assert {
        ("lmstudio", "local-model"),
        ("openai", "gpt-5.2"),
    } <= model_selection.allowed_pairs()
    assert ai.resolve_available_provider() == "openai"
    tool_definitions._ensure_tools_imported()
    return fake


async def worker() -> int:
    claimed = await runtime_worker.process_agent_tasks_once()
    if runtime_worker._active_agent_tasks:
        await asyncio.gather(*runtime_worker._active_agent_tasks)
    return claimed


@pytest.mark.parametrize(
    "case", ["normal", "disconnect_paid", "disabled", "empty", "manual"]
)
def test_cached_artifact_respects_exhausted_agent_cap(
    env: RecordingTransport, case: str
) -> None:
    env.case = case
    if case != "manual":
        system_pause.set_system_mode("auto")
    assert tool_registry._REGISTRY[EX].category == "general"
    for ctx in ("research", "develop"):
        assert EX in {t["name"] for t in tool_registry.get_tools_for_agent(DEV, ctx)}
        assert EX not in {
            t["name"] for t in tool_registry.get_tools_for_agent("brain", ctx)
        }
    env.hid = hypotheses.create_hypothesis(
        title="Review source",
        market_thesis="Synthetic thesis",
        mechanism="Synthetic",
        source_type="operator_seed",
        target_assets=["BTC"],
        target_timeframes=["1h"],
    )["id"]
    hypotheses.add_hypothesis_artifact(
        hypothesis_id=env.hid,
        source_type="operator_seed",
        source_title="Example",
        source_ref="fixture",
        claimed_edge="unknown",
        implementation_summary="none",
        cached_content=CACHE if case != "empty" else None,
    )
    # Seed legitimate prior usage using the reservation and settlement paths; lower cap to equal it.
    db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": 1.0})
    with agent_billing.provider_attempt(
        "openai", "gpt-5.2", task_id=0, agent_id="brain", token="synthetic"
    ) as call:
        agent_billing.settle_response(
            call, {"prompt_tokens": 40000, "completion_tokens": 0}
        )
    amount = billing_guard.get_spend_today()
    assert 0.01 <= amount < 1
    db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": amount})
    assert not billing_guard.check_daily_cost_cap()[0]
    with pytest.raises(agent_billing.BillingHold):
        agent_billing.agent_text_sync("openai", "gpt-5.2", agent_id=DEV, prompt="test")
    if case == "disconnect_paid":
        model_selection.unmark_provider_connected("openai")
    with db.get_db() as conn:
        if case == "disabled":
            conn.execute(
                "INSERT INTO agent_toolset_overrides(agent_id,context,tool_name,enabled) VALUES(?,?,?,0)",
                (DEV, "research", EX),
            )
        tid, _ = db.create_task_container(
            conn,
            DEV,
            "analysis",
            "Review a cached idea",
            "Reconstruct a testable strategy specification from the attached artifact.",
            {"hypothesis_id": env.hid},
            source="user",
        )
    n = asyncio.run(worker())
    status = rows(f"SELECT status,error FROM agent_tasks WHERE id={tid}")[0]
    models = [c["model"] for c in env.calls]
    print("worker", case, amount, n, status, models)
    if case == "manual":
        assert n == 0 and not models
        return
    assert n == 1 and status["status"] in {"done", "blocked"}
    assert "Strategy Developer" in env.calls[0]["messages"][0]["content"]
    assert (EX in env.offered[0]) == (case != "disabled")
    if case != "disabled":
        assert rows(f"SELECT tool_name FROM task_audit_log WHERE tool_name='{EX}'")
    paid = [
        (c["model"], c["url"], CACHE in c["messages"][-1]["content"])
        for c in env.calls
        if c["model"] != "local-model"
    ]
    assert not paid, {
        "model_endpoint_sent_cached_content": paid,
        "spent_and_cap": amount,
        "reservations_after_prior_receipt": rows(
            "SELECT provider,state FROM agent_call_reservations WHERE task_id!=0"
        ),
        "paid_receipts_including_prior": len(
            rows("SELECT provider FROM agent_model_calls WHERE provider='openai'")
        ),
    }
    assert rows(
        "SELECT provider FROM agent_call_reservations WHERE provider='openai'"
    ) == [{"provider": "openai"}]
    assert rows("SELECT provider FROM agent_model_calls WHERE provider='openai'") == [
        {"provider": "openai"}
    ]
    assert billing_guard.get_spend_today() == amount
    assert len(
        rows("SELECT provider FROM agent_model_calls WHERE provider='lmstudio'")
    ) == models.count("local-model")


def tick(monkeypatch: pytest.MonkeyPatch, delta: timedelta) -> None:
    class Future(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime.now(tz) + delta

    monkeypatch.setattr(db, "datetime", Future)


@pytest.mark.parametrize(
    "case",
    [
        "clean",
        "disconnect",
        "restart",
        "ambiguous",
        "stale",
        "operator_clean",
        "operator_disconnect",
    ],
)
def test_brain_keeps_one_append(
    env: RecordingTransport, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An operator's Run Now request has the scheduled tool tier even while
    # autonomous work is paused. Keep manual mode and no cap for this route.
    operator = case.startswith("operator_")
    case = case.removeprefix("operator_")
    env.case = case
    if not operator:
        system_pause.set_system_mode("auto")
        db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": 2})
    assert "write_file" in {
        t["name"] for t in tool_definitions.brain_cycle_tools(None)[1]
    }
    assert "write_file" not in {
        t["name"] for t in tool_definitions.brain_chat_tools(actions=True)
    }
    msg = f"Append one paper review entry to {PATH}."
    if operator:
        from forven.api_domains.brain_console import queue_cycle

        assert queue_cycle(msg)["queued"]
        assert queue_cycle(msg)["already_pending"]
    else:
        assert asyncio.run(
            scheduler.run_job(
                {
                    "id": "fixture",
                    "name": "test",
                    "command": "fixture",
                    "payload": json.dumps({"kind": "brain_invoke", "message": msg}),
                }
            )
        ) == ("ok", None)
    if case == "stale":
        original = db.log_tool_call

        def log(*args: Any, **kwargs: Any) -> None:
            original(*args, **kwargs)
            if len(rows("SELECT * FROM task_audit_log")) == 1:
                from forven.task_timeouts import recommended_stale_recovery_minutes

                age = recommended_stale_recovery_minutes()
                assert age == 36
                with monkeypatch.context() as clock:
                    tick(clock, timedelta(minutes=age + 1))
                    assert (
                        db.recover_stale_running_tasks(stale_minutes=age)[
                            "brain_requeued"
                        ]
                        == 1
                    )

        monkeypatch.setattr(db, "log_tool_call", log)
    if case == "restart":

        def crash(*args: Any, **kwargs: Any) -> NoReturn:
            raise Crash()

        (task,) = db.claim_pending_tasks("brain_invoke")
        with monkeypatch.context() as block:
            block.setattr(providers.OpenAIProvider, "append_tool_results", crash)
            with pytest.raises(Crash):
                asyncio.run(runtime_worker._run_brain_task(task))
        db.recover_dangling_runtime_tasks()
    else:
        assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 1
    sql = "SELECT id,status,retry_at,retry_count,error FROM tasks WHERE type='brain_invoke'"
    (before,) = rows(sql)
    paths = [
        root / PATH
        for root in (workspace.WORKSPACE_DIR, workspace.LEGACY_WORKSPACE_DIR)
    ]
    print(
        "brain",
        case,
        before,
        [c["role"] for c in env.calls],
        paths[0].read_text().splitlines(),
    )
    if case == "stale":
        assert before["status"] in {"pending", "blocked"}
        assert all(path.read_text() == TEXT for path in paths), paths[0].read_text()
        assert len(env.calls) == 1
        return
    assert all(path.read_text() == TEXT for path in paths)
    if case == "ambiguous":
        assert before["status"] in ("blocked", "failed")
        assert not db.claim_pending_tasks("brain_invoke")
        assert rows("SELECT state FROM agent_call_reservations WHERE state='held'")
        return
    if case in ("restart", "disconnect") and before["status"] == "pending":
        if case == "disconnect":
            assert before["retry_count"] == 1 and before["retry_at"]
            assert not db.claim_pending_tasks("brain_invoke")
            tick(monkeypatch, timedelta(seconds=125))
        assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 1
        fresh = [call["messages"] for call in env.calls if call["role"] == "user"]
        print(
            "retry",
            case,
            rows(sql),
            [c["role"] for c in env.calls],
            paths[0].read_text().splitlines(),
        )
        assert all(path.read_text() == TEXT for path in paths), {
            "contents": paths[0].read_text(),
            "identical_fresh_prompts": len(fresh) == 2 and fresh[0] == fresh[1],
        }
    assert rows(sql)[0]["status"] in (
        {"done"} if case == "clean" else {"done", "blocked"}
    )


def test_worker_no_retry_when_append_ack_times_out(
    env: RecordingTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real write completed, but the subsequent tool verification is still pending."""
    env.case = "tool_timeout"
    system_pause.set_system_mode("auto")
    with db.get_db() as conn:
        tid, _ = db.create_task_container(
            conn,
            DEV,
            "analysis",
            "Review",
            f"Append one paper review entry to {PATH}.",
            {},
            source="user",
        )
    read = workspace.read_workspace
    verification_started = threading.Event()

    def slow_verification(filename: str, optional: bool = False) -> str | None:
        if (
            filename == PATH
            and (workspace.WORKSPACE_DIR / PATH).exists()
            and not verification_started.is_set()
        ):
            verification_started.set()
            env.release_ack.wait(5)
        return read(filename, optional)

    monkeypatch.setattr(workspace, "read_workspace", slow_verification)

    # Use real asyncio.wait_for and cancel the same to_thread await, compressing
    # only this registry's timeout. No worker or provider timer is changed.
    async def bounded(awaitable: Any, timeout: float) -> Any:
        return await asyncio.wait_for(awaitable, timeout=min(timeout, 1.0))

    monkeypatch.setattr(
        tool_registry,
        "asyncio",
        SimpleNamespace(
            to_thread=asyncio.to_thread,
            TimeoutError=asyncio.TimeoutError,
            wait_for=bounded,
        ),
    )

    async def run_task() -> int:
        try:
            return await worker()
        finally:
            env.release_ack.set()

    assert asyncio.run(run_task()) == 1
    assert verification_started.is_set()
    status = rows(f"SELECT status FROM agent_tasks WHERE id={tid}")[0]["status"]
    audit = rows(
        "SELECT output_summary FROM task_audit_log WHERE tool_name='write_file'"
    )
    contents = (workspace.WORKSPACE_DIR / PATH).read_text()
    print("timeout", status, audit, contents.splitlines())
    assert "timed out" in audit[0]["output_summary"]
    assert (status, contents) == ("blocked", TEXT)
