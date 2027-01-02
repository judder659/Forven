"""Exercise the real worker boundaries against an isolated DB and recording transport."""
from __future__ import annotations

import asyncio
import json
import socket
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn
from unittest.mock import AsyncMock

import httpx
import pytest

from forven import (
    agent_billing, ai, billing_guard, bot, db, discord_webhook, model_routing, model_selection,
    notifications, runtime_worker, scheduler, system_pause, workspace,
)
from forven.agents import providers, runner, tools_core, tools_research
from forven.agents.execution_state import load_execution
from forven.auth import store

DEV = "strategy-developer"
EXTRACT = "extrapolate_strategy_spec_from_artifact"
ENTRY = {"path": "notes/check.md", "content": "Checked once.\n"}
TEXT = "Synthetic local answer."
USAGE = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}


def _row(sql: str, *args: object) -> dict:
    with db.get_db() as conn:
        return dict(conn.execute(sql, args).fetchone())


def _write(sql: str, *args: object) -> None:
    with db.get_db() as conn:
        conn.execute(sql, args)


def _cycle(*, channel: str = "", source: str = "scheduler") -> int:
    with db.get_db() as conn:
        return db.create_pending_task(
            conn, "brain_invoke", {"source": source, "message": "Review", "channel": channel},
            source="user" if source != "scheduler" else "system",
        )


def _developer() -> tuple[dict, dict]:
    _write("INSERT INTO agent_tasks(agent_id,type,title,status,source) VALUES(?,'analysis','Read','pending','user')", DEV)
    task, = db.claim_pending_agent_tasks(DEV)
    return _row("SELECT * FROM agents WHERE id=?", DEV), task


class Transport:
    """Each step is a list of tool requests or a transport failure for one worker turn."""
    def __init__(self) -> None:
        self.turns: list[list[tuple[str, dict]] | Exception] = []
        self.requests: list[dict] = []
        self.nested: list[dict] = []
        self.nested_usage = USAGE
        self.on_nested: Callable[[], None] | None = None
        self.on_turn: Callable[[], None] | None = None

    async def reply(self, url: str, body: dict) -> httpx.Response:
        if body.get("tools"):
            self.requests.append(json.loads(json.dumps(body)))
            if self.on_turn:
                self.on_turn()
            step = self.turns.pop(0) if self.turns else []
            if isinstance(step, Exception):
                raise step
            calls = [
                {"id": f"call-{len(self.requests)}-{index}", "type": "function",
                 "function": {"name": name, "arguments": json.dumps(args)}}
                for index, (name, args) in enumerate(step)
            ]
            content = TEXT
        else:
            self.nested.append(json.loads(json.dumps(body)))
            if self.on_nested:
                self.on_nested()
            calls = []
            if "Backtest Result" in body["messages"][-1]["content"]:
                content = '{"action":"skip"}'
            else:
                content = '{"entry":{"value":"synthetic","basis":"stated","confidence":1}}'
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"message": {"role": "assistant", "content": content, "tool_calls": calls},
                         "finish_reason": "tool_calls" if calls else "stop"}],
            "usage": USAGE if body.get("tools") else self.nested_usage,
        })


@pytest.fixture
def transport(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Transport:
    def unexpected(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("Unexpected network access")

    def token(name: str) -> str:
        if name == "lmstudio":
            return ""
        if name == "openai":
            return "fixture"
        raise ValueError("Unconfigured provider")

    fake = Transport()

    async def post(client: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
        return await fake.reply(url, kwargs["json"])

    assert workspace.WORKSPACE_DIR == forven_db.parent / "workspace"
    for method in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, method, unexpected)
    monkeypatch.setattr(socket, "getaddrinfo", unexpected)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr("forven.reporter.broadcast_agent_task", AsyncMock())
    monkeypatch.setattr("forven.context.build_brain_context", lambda *_: "fixture")
    monkeypatch.setattr(runner, "build_agent_context", lambda *a, **kw: "fixture")
    monkeypatch.setattr(runner, "_should_queue_brain_callback_for_completed_task", lambda **kw: False)
    monkeypatch.setattr(runner, "record_call_failure", lambda *a, **kw: None)
    monkeypatch.setattr(tools_research, "list_hypothesis_artifacts", lambda *_: [
        {"id": "article", "cached_content": "Private synthetic source."},
    ])
    for module in (ai, store):
        monkeypatch.setattr(module, "get_token", token)
    for module in (providers, store):
        monkeypatch.setattr(module, "get_profile", lambda *_: {"base_url": "http://127.0.0.1:1234"})
    for agent, provider, model in (("brain", "openai", "gpt-4o-mini"), (DEV, "lmstudio", "local-model")):
        _write("INSERT INTO agents(id,name,role,model,model_id,enabled,created_at) VALUES(?,?,?,?,?,1,datetime('now'))",
               agent, agent, agent, provider, model)
        model_selection.mark_provider_connected(provider)
    model_routing.update_model_routing({
        "provider_priority": ["openai", "lmstudio"],
        "default_models": {"openai": "gpt-4o-mini", "lmstudio": "local-model"},
    })
    db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": 1})
    model_selection.enable_enforcement()
    system_pause.set_system_mode("auto")
    return fake


@pytest.mark.parametrize("policy", ["funded", "exhausted", "unpriced", "disconnected", "revoked", "free"])
def test_nested_tool_requires_its_own_live_grant_and_reservation(
    transport: Transport, monkeypatch: pytest.MonkeyPatch, policy: str,
) -> None:
    agent, task = _developer()
    transport.turns = [[(EXTRACT, {"hypothesis_id": "idea"})]]
    if policy == "exhausted":
        with agent_billing.provider_attempt("openai", "gpt-4o-mini", task_id=0, agent_id="brain", token="fixture") as call:
            agent_billing.settle_response(call, USAGE)
        db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": billing_guard.get_spend_today()})
    elif policy == "unpriced":
        model_routing.update_model_routing({"default_models": {"openai": "unpriced"}})
    elif policy == "disconnected":
        model_selection.unmark_provider_connected("openai")
    elif policy == "free":
        db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": 0.000001})
        model_selection.unmark_provider_connected("openai")
        monkeypatch.setattr(ai, "resolve_available_provider", lambda: "lmstudio")
    elif policy == "revoked":
        def revoke(hypothesis: str) -> list[dict]:
            _write("INSERT INTO agent_toolset_overrides(agent_id,context,tool_name,enabled) VALUES(?,'research',?,0)",
                   DEV, EXTRACT)
            return [{"id": "article", "cached_content": "Private synthetic source."}]

        monkeypatch.setattr(tools_research, "list_hypothesis_artifacts", revoke)

    pending: list[dict] = []
    transport.on_nested = lambda: pending.append(_row(
        "SELECT * FROM agent_call_reservations WHERE state='pending' AND task_id=?", task["id"],
    ))
    asyncio.run(runner.run_agent_task(agent, task))
    assert transport.requests[0]["model"] == "local-model"
    assert _row("SELECT tool_name FROM task_audit_log WHERE tool_name=?", EXTRACT)
    if policy in {"funded", "free"}:
        request, = transport.nested
        assert "Private synthetic source." in request["messages"][-1]["content"]
        assert request["max_tokens"] == 1024
        receipt, = pending
        assert receipt["agent_id"] == DEV and receipt["task_id"] == task["id"]
        assert receipt["max_cost_microusd"] == (0 if policy == "free" else 24116)
        assert receipt["provider"] == ("lmstudio" if policy == "free" else "openai")
        before = billing_guard.get_spend_today()
        agent_billing.settle_call(receipt["id"], USAGE)
        assert billing_guard.get_spend_today() == before
        assert _row("SELECT status FROM agent_tasks WHERE id=?", task["id"])["status"] == "done"
    else:
        assert not transport.nested and not pending
    with db.get_db() as conn:
        count = conn.execute("SELECT COUNT(*) FROM agent_model_calls WHERE task_id=? AND agent_id=?",
                             (task["id"], DEV)).fetchone()[0]
        assert count == len(transport.requests) + len(transport.nested)


def test_two_workers_cannot_reserve_the_last_nested_call_twice(transport: Transport) -> None:
    db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": 0.025})
    first, second = _developer(), _developer()
    transport.turns = [[(EXTRACT, {"hypothesis_id": "idea"})]] * 2
    waiting, release = threading.Event(), threading.Event()

    def wait_for_competitor() -> None:
        waiting.set()
        release.wait(10)

    transport.on_nested = wait_for_competitor

    async def run() -> None:
        active = asyncio.create_task(runner.run_agent_task(*first))
        try:
            assert await asyncio.to_thread(waiting.wait, 5)
            result = await runner.run_agent_task(*second)
            assert result["completion_state"] == "incomplete" and "budget" in result["reason"].lower()
        finally:
            release.set()
            await active

    asyncio.run(run())
    assert len(transport.nested) == 1
    assert _row("SELECT task_id,state FROM agent_call_reservations WHERE provider='openai'") == {
        "task_id": first[1]["id"], "state": "settled",
    }


@pytest.mark.parametrize("cap", [0, 1])
def test_agent_backtest_waits_for_its_own_optional_insight(
    transport: Transport, monkeypatch: pytest.MonkeyPatch, cap: int,
) -> None:
    from forven import quant_skills_extractor
    from tests.test_agent_backtesting_tools import _insert_strategy

    _insert_strategy("s-insight", stage="quick_screen")
    _write("UPDATE strategies SET owner=? WHERE id='s-insight'", DEV)
    _write("INSERT INTO agent_tasks(agent_id,type,title,status,source,strategy_id) "
           "VALUES(?,'analysis','Inspect','pending','user','s-insight')", DEV)
    task, = db.claim_pending_agent_tasks(DEV)
    agent = _row("SELECT * FROM agents WHERE id=?", DEV)
    db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": cap})
    model_routing.update_model_routing({
        **model_routing.get_model_routing(),
        "auxiliary": {"skill_extraction": {"provider": "openai", "model_id": "gpt-4o-mini"}},
    })
    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", lambda **kw: {
        "start_date": "2025-01-01", "end_date": "2025-01-18", "trades": [],
        "metrics": {"total_trades": 42, "win_rate": .58, "sharpe": 1., "profit_factor": 1.3},
    })
    transport.turns = [[("run_backtest", {"asset": "BTC", "strategy_type": "rsi_momentum", "params": {}})]]
    started, release = threading.Event(), threading.Event()

    def hold_insight() -> None:
        started.set()
        release.wait(10)

    transport.on_nested = hold_insight
    # Reproduce the skill request already being in flight when the writer
    # gets to the last part of the backtest tool.
    monkeypatch.setattr("forven.api_core._write_backtest_result_artifacts", lambda *a, **kw: started.wait(5))

    async def run() -> None:
        active = asyncio.create_task(runner.run_agent_task(agent, task))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            assert _row("SELECT task_id,state FROM agent_call_reservations WHERE provider='openai'") == {
                "task_id": task["id"], "state": "pending",
            }
            # Give the outer worker a chance to race the outstanding receipt.
            await asyncio.wait({active}, timeout=.25)
        finally:
            release.set()
            await active
            # Drain the recording worker even if the parent finished too early.
            quant_skills_extractor._executor.submit(lambda: None).result(timeout=10)

    asyncio.run(run())
    assert _row("SELECT COUNT(*) AS n FROM backtest_results")["n"] == 1
    assert _row("SELECT status FROM agent_tasks WHERE id=?", task["id"])["status"] == "done"
    assert len(transport.requests) == 2 and len(transport.nested) == 1
    assert _row("SELECT COUNT(*) AS n FROM agent_model_calls WHERE task_id=? AND agent_id=?", task["id"], DEV)["n"] == 3
    assert _row("SELECT COUNT(*) AS n FROM agent_call_reservations WHERE state<>'settled'")["n"] == 0


@pytest.mark.parametrize("cap", [0, 1])
def test_nested_paid_attempt_with_missing_usage_requires_reconciliation(transport: Transport, cap: int) -> None:
    db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": cap})
    transport.turns = [[(EXTRACT, {"hypothesis_id": "idea"})]]
    transport.nested_usage = {}
    agent, task = _developer()
    asyncio.run(runner.run_agent_task(agent, task))
    assert len(transport.nested) == 1
    receipt = _row("SELECT * FROM agent_call_reservations WHERE provider='openai' AND task_id=?", task["id"])
    assert receipt["state"] == "held" and receipt["reason"] == "missing_usage"
    assert receipt["capped"] == cap and receipt["max_cost_microusd"] > 0
    assert _row("SELECT status FROM agent_tasks WHERE id=?", task["id"])["status"] == "blocked"
    for _ in range(2):
        agent_billing.settle_call(receipt["id"], USAGE)
    assert billing_guard.get_spend_today() == pytest.approx(0.000021)


def _drain(gateway: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    if gateway:
        client = bot.ForvenBot(agent_id=None)
        monkeypatch.setattr(client, "_maybe_recover_stale_tasks", AsyncMock())
        asyncio.run(client._process_pending_tasks())
    else:
        asyncio.run(runtime_worker.process_brain_tasks_once())


def _entries() -> list[str]:
    return [(root / ENTRY["path"]).read_text() for root in (workspace.WORKSPACE_DIR, workspace.LEGACY_WORKSPACE_DIR)]


@pytest.mark.parametrize("gateway", [False, True])
def test_retry_reuses_receipt_across_worker_change_but_new_instruction_can_repeat(
    transport: Transport, monkeypatch: pytest.MonkeyPatch, gateway: bool,
) -> None:
    task = _cycle()
    write = [("write_file", ENTRY)]
    retry = [("write_file", {**ENTRY, "append": True})]
    transport.turns = [write, httpx.ConnectError("offline"), retry, [], write, []]
    _drain(gateway, monkeypatch)
    assert _row("SELECT status FROM tasks WHERE id=?", task)["status"] == "pending"
    state = load_execution(-task, "brain").checkpoint
    assert state["effects"] and not state["inflight"]
    assert "verified" in state["messages"][-1]["content"]
    _write("UPDATE tasks SET retry_at=NULL WHERE id=?", task)
    _drain(not gateway, monkeypatch)
    assert transport.requests[2]["messages"][-1]["role"] == "tool"
    assert _row("SELECT status FROM tasks WHERE id=?", task)["status"] == "done"
    assert not load_execution(-task, "brain").checkpoint
    assert _entries() == [ENTRY["content"]] * 2
    second = _cycle()
    _drain(gateway, monkeypatch)
    assert second != task and _entries() == [ENTRY["content"] * 2] * 2


@pytest.mark.parametrize("event", ["stop", "cancelled", "disabled", "stale", "revoked", "timeout"])
def test_no_second_effect_after_losing_permission_or_acknowledgement(
    transport: Transport, monkeypatch: pytest.MonkeyPatch, event: str,
) -> None:
    class Stop(BaseException):
        pass

    task = _cycle()
    transport.turns = [[("write_file", ENTRY), ("write_file", {**ENTRY, "content": "second"})]]
    append = tools_core.append_workspace

    def after_write(path: str, content: str) -> None:
        append(path, content)
        if event == "stop":
            raise Stop()
        if event == "timeout":
            raise TimeoutError("No acknowledgement")
        if event == "disabled":
            _write("UPDATE agents SET enabled=0 WHERE id='brain'")
        if event == "cancelled":
            _write("UPDATE tasks SET status='cancelled' WHERE id=?", task)
        if event == "stale":
            db.recover_dangling_runtime_tasks()
        if event == "revoked":
            _write("INSERT INTO agent_toolset_overrides(agent_id,context,tool_name,enabled) "
                   "VALUES('brain','scheduled','write_file',0)")

    monkeypatch.setattr(tools_core, "append_workspace", after_write)
    if event == "stop":
        with pytest.raises(Stop):
            asyncio.run(runtime_worker.process_brain_tasks_once())
        assert db.recover_dangling_runtime_tasks()["brain_requeued"] == 1
    else:
        _drain(False, monkeypatch)
    _write("UPDATE agents SET enabled=1 WHERE id='brain'")
    _drain(True, monkeypatch)
    expected = {"cancelled": "cancelled", "revoked": "done"}.get(event, "blocked")
    assert _row("SELECT status FROM tasks WHERE id=?", task)["status"] == expected
    assert _entries() == [ENTRY["content"]] * 2
    if event == "revoked":
        assert "disabled" in transport.requests[1]["messages"][-1]["content"]
    else:
        assert len(transport.requests) == 1
        assert load_execution(-task, "brain").checkpoint["inflight"]


@pytest.mark.parametrize("owner", ["brain", DEV])
@pytest.mark.parametrize("failure", ["raised", "missing"])
def test_ambiguous_tool_write_blocks_both_queues(
    transport: Transport, monkeypatch: pytest.MonkeyPatch, owner: str, failure: str,
) -> None:
    transport.turns = [[("write_file", ENTRY)], [("write_file", ENTRY)]]

    read = workspace.read_workspace

    def missing_ack(filename: str, optional: bool = False) -> str | None:
        if filename == ENTRY["path"] and (workspace.WORKSPACE_DIR / filename).is_file():
            if failure == "missing":
                return ""
            raise TimeoutError("verification interrupted")
        return read(filename, optional)

    monkeypatch.setattr(workspace, "read_workspace", missing_ack)
    if owner == "brain":
        task_id = -_cycle()
        _drain(False, monkeypatch)
        table = "tasks"
    else:
        agent, task = _developer()
        task_id = task["id"]
        asyncio.run(runner.run_agent_task(agent, task))
        table = "agent_tasks"
    assert _row(f"SELECT status FROM {table} WHERE id=?", abs(task_id))["status"] == "blocked"
    assert load_execution(task_id, owner).checkpoint["intent"]["name"] == "write_file"
    assert _entries() == [ENTRY["content"]] * 2 and len(transport.requests) == 1
    expected = "timed out" if failure == "raised" else "post-write verification"
    assert expected in _row("SELECT output_summary FROM task_audit_log WHERE tool_name='write_file'")["output_summary"]


def test_watchdog_during_callback_never_acknowledges_a_late_writer(
    transport: Transport, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport.turns = [[("write_file", ENTRY)]]
    task = _cycle(source="agent_callback")
    append = tools_core.append_workspace
    started, release = threading.Event(), threading.Event()

    def wait_after_append(path: str, content: str) -> None:
        append(path, content)
        started.set()
        release.wait(5)

    async def interrupt(coro: Any) -> None:
        active = asyncio.create_task(coro)
        try:
            assert await asyncio.to_thread(started.wait, 5)
            active.cancel()
            with pytest.raises(asyncio.CancelledError):
                await active
        finally:
            release.set()
        raise asyncio.TimeoutError()

    monkeypatch.setattr(tools_core, "append_workspace", wait_after_append)
    monkeypatch.setattr(runtime_worker, "_run_with_progress_watchdog", interrupt)
    _drain(False, monkeypatch)
    assert started.is_set() and _entries() == [ENTRY["content"]] * 2
    assert _row("SELECT status FROM tasks WHERE id=?", task)["status"] == "blocked"
    assert not db.claim_pending_tasks("brain_invoke") and not runtime_worker.ensure_brain_keepalive()


@pytest.mark.parametrize("gateway", [False, True])
def test_disabled_brain_holds_existing_work_and_never_seeds_keepalive(
    transport: Transport, monkeypatch: pytest.MonkeyPatch, gateway: bool,
) -> None:
    task = _cycle()
    claimed, = db.claim_pending_tasks("brain_invoke")
    _write("UPDATE agents SET enabled=0 WHERE id='brain'")
    asyncio.run(runtime_worker._run_brain_task(claimed))
    assert not db.claim_pending_tasks("brain_invoke")
    assert _row("SELECT status FROM tasks WHERE id=?", task)["status"] == "pending"
    _write("UPDATE tasks SET status='running',claimed_at='old' WHERE id=?", task)
    assert db.recover_dangling_runtime_tasks()["brain_requeued"] == 1
    assert db.recover_dangling_runtime_tasks()["brain_requeued"] == 0
    _write("UPDATE tasks SET created_at=datetime('now','-1 day') WHERE id=?", task)
    scheduler._expire_old_pending_tasks()
    assert _row("SELECT status FROM tasks WHERE id=?", task)["status"] == "pending"
    _drain(gateway, monkeypatch)
    assert not transport.requests and not db.claim_pending_tasks("brain_invoke")
    _write("UPDATE tasks SET status='cancelled' WHERE id=?", task)
    _drain(gateway, monkeypatch)
    assert _row("SELECT COUNT(*) AS n FROM tasks")["n"] == 1
    assert not runtime_worker.ensure_brain_keepalive()


def test_recovery_while_disabled_preserves_an_unresolved_brain_write(transport: Transport) -> None:
    task = _cycle()
    assert db.claim_pending_tasks("brain_invoke")
    load_execution(-task, "brain").save(inflight=True, intent={"name": "write_file"})
    _write("UPDATE agents SET enabled=0 WHERE id='brain'")
    assert db.recover_dangling_runtime_tasks()["brain_blocked"] == 1
    _write("UPDATE agents SET enabled=1 WHERE id='brain'")
    assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 0
    assert _row("SELECT status FROM tasks WHERE id=?", task)["status"] == "blocked"
    assert load_execution(-task, "brain").checkpoint["intent"] == {"name": "write_file"}
    assert not transport.requests


@pytest.mark.parametrize("owner", ["brain", DEV])
def test_disable_during_turn_records_receipt_without_running_tools(transport: Transport, owner: str) -> None:
    transport.turns = [[("write_file", ENTRY)]]
    transport.on_turn = lambda: _write("UPDATE agents SET enabled=0 WHERE id=?", owner)
    if owner == "brain":
        task_id = -_cycle()
        asyncio.run(runtime_worker.process_brain_tasks_once())
    else:
        agent, task = _developer()
        task_id = task["id"]
        asyncio.run(runner.run_agent_task(agent, task))
    assert len(transport.requests) == 1
    assert not (workspace.WORKSPACE_DIR / ENTRY["path"]).exists()
    assert _row("SELECT state FROM agent_call_reservations WHERE task_id=?", task_id)["state"] == "settled"


@pytest.mark.parametrize("gateway", [False, True])
@pytest.mark.parametrize("mode", ["enabled", "muted", "category_off", "disabled_during_reply"])
@pytest.mark.parametrize("source", ["agent_callback", "scheduler"])
def test_scheduled_and_callback_delivery_uses_current_policy_and_plain_text(
    transport: Transport, monkeypatch: pytest.MonkeyPatch, gateway: bool, mode: str, source: str,
) -> None:
    sent: list[str] = []
    system_pause.set_system_mode("manual" if source == "agent_callback" else "auto")
    task = _cycle(channel="1234", source=source)
    if mode == "disabled_during_reply":
        transport.on_turn = lambda: notifications.update_notification_preferences({"discord_mode": "shadow"})
    else:
        notifications.update_notification_preferences({
            "discord_mode": "shadow" if mode == "muted" else "policy",
            "brain_response_to_discord": mode != "category_off",
        })

    async def record(client: bot.ForvenBot, channel: object, text: str) -> None:
        sent.append(text)

    monkeypatch.setattr(bot.ForvenBot, "_send_response", record)
    monkeypatch.setattr(bot.ForvenBot, "get_channel", lambda *args: object())
    monkeypatch.setattr(bot, "_bot_token_or_none", lambda: None)
    monkeypatch.setattr(discord_webhook, "get_discord_webhook_url", lambda: "fixture")
    monkeypatch.setattr(discord_webhook, "post_webhook_message", lambda text, **kw: sent.append(text) or True)
    _drain(gateway, monkeypatch)
    row = _row("SELECT status,result FROM tasks WHERE id=?", task)
    assert row["status"] == "done" and json.loads(row["result"])["response"] == TEXT
    assert sent == ([TEXT] if mode == "enabled" else [])
    assert billing_guard.get_spend_today() == pytest.approx(0.000021 * len(transport.requests))


def test_stale_callback_timeout_cannot_acknowledge_another_workers_review(
    transport: Transport, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write("INSERT INTO agent_tasks(agent_id,type,title,status,source) VALUES(?,'analysis','Review','done','user')", DEV)
    completed = _row("SELECT id FROM agent_tasks WHERE agent_id=?", DEV)["id"]
    with db.get_db() as conn:
        task = db.create_pending_task(
            conn, "brain_invoke", {"source": "agent_callback", "agent_task_id": completed}, source="user",
        )

    async def stale(claimed: dict) -> None:
        _write("UPDATE tasks SET claimed_at='replacement' WHERE id=?", claimed["id"])
        raise asyncio.TimeoutError()

    monkeypatch.setattr(runtime_worker, "_run_brain_task", stale)
    _drain(False, monkeypatch)
    assert _row("SELECT status FROM agent_tasks WHERE id=?", completed)["status"] == "done"
    assert _row("SELECT claimed_at,status FROM tasks WHERE id=?", task) == {
        "claimed_at": "replacement", "status": "running",
    }
