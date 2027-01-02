"""Independent P0-10 review probes. All work is synthetic and local."""
from __future__ import annotations

from pathlib import Path

from fastapi import HTTPException
import pytest

from forven import brain, db
from forven.control_plane.models import ApprovalDecisionBody
from forven.routers import agents, approvals
from tests.test_phase0_agent_context import _agent


def _callbacks() -> list[tuple]:
    with db.get_db() as conn:
        return [tuple(row) for row in conn.execute("SELECT id,type,status,source FROM tasks WHERE type='brain_invoke'")]


@pytest.mark.parametrize("deleted", [False, True])
def test_orphaned_approval_cannot_create_work(forven_db: Path, deleted: bool) -> None:
    agent = "custom-research"
    _agent(agent)
    task = brain.assign_task_direct(agent, "config_change", "Inspect config", "Inspect only", source="user")
    [review] = db.list_approvals(approval_type="task_approval")
    assert review["payload"]["task_id"] == task
    assert review["status"] == "pending_approval"
    if deleted:
        assert agents.delete_agent(agent)["ok"]
        with db.get_db() as conn:
            assert not conn.execute("SELECT 1 FROM agent_tasks WHERE id=?", (task,)).fetchone()
    before = _callbacks()
    try:
        reply = approvals.user_complete_approval(review["id"], ApprovalDecisionBody())
        code = 200
    except HTTPException as exc:
        code = exc.status_code
        reply = None
    after = _callbacks()
    observed = (code, db.get_approval(review["id"])["status"], len(after) - len(before))
    print("deleted", deleted, "observed", observed, "reply", reply, "callbacks", after)
    if deleted:
        assert code in (404, 409) and after == before
    else:
        assert observed == (200, "approved", 1)
        with pytest.raises(HTTPException) as duplicate:
            approvals.user_complete_approval(review["id"], ApprovalDecisionBody())
        assert duplicate.value.status_code == 409 and _callbacks() == after


@pytest.mark.parametrize("worker", ["headless", "bot"])
@pytest.mark.parametrize("disabled", [False, True])
def test_previously_accepted_cycle_respects_pause(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, worker: str, disabled: bool,
) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from fastapi.testclient import TestClient
    from forven import model_selection, runtime_worker
    from forven.agents import providers, runner
    from forven.api import app
    from forven.auth import store
    from forven.bot import ForvenBot

    _agent("brain")
    calls: list[str] = []

    class LocalRecordingProvider:
        def append_assistant(self, messages: list[dict], response: providers.ProviderResponse) -> None:
            messages.append(response.raw_assistant_message)

        async def call(self, model_id: str, messages: list[dict], system: str, tools: list[dict], token: str) -> providers.ProviderResponse:
            calls.append(model_id)
            return providers.ProviderResponse(
                text="Synthetic local answer", tool_calls=[], stop=True,
                raw_assistant_message={"role": "assistant", "content": "Synthetic local answer"},
                usage={"input_tokens": 50, "output_tokens": 8},
            )

    monkeypatch.setattr(providers, "get_provider", lambda *_: LocalRecordingProvider())
    monkeypatch.setattr(store, "get_token", lambda *_: "fixture")
    monkeypatch.setattr(runner, "_provider_has_credentials", lambda *_: True)
    model_selection.mark_provider_connected("openai")
    db.kv_set("forven:settings", {"agent_model_keys": ["openai:gpt-4o-mini"]})
    model_selection.enable_enforcement()
    client = TestClient(app)
    queued = client.post("/api/brain/run-now", json={"message": "Check status"})
    assert queued.status_code == 200 and queued.json()["queued"]
    task_id = queued.json()["task_id"]
    [task] = db.claim_pending_tasks("brain_invoke")
    assert task["id"] == task_id
    if disabled:
        assert client.patch("/api/agents/brain", json={"enabled": False}).status_code == 200
        assert client.get("/api/brain/overview").json()["status"]["enabled"] is False
        assert client.post("/api/brain/run-now", json={"message": "Check status"}).status_code == 409
    assert model_selection.is_callable("openai", "gpt-4o-mini")
    assert db.recover_dangling_runtime_tasks()["brain_requeued"] == 1
    assert db.recover_dangling_runtime_tasks()["brain_requeued"] == 0
    if worker == "headless":
        asyncio.run(runtime_worker.process_brain_tasks_once())
    else:
        gateway = ForvenBot(agent_id=None)
        monkeypatch.setattr(gateway, "_maybe_recover_stale_tasks", AsyncMock())
        asyncio.run(gateway._process_pending_tasks())
    with db.get_db() as conn:
        status = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()["status"]
        receipts = conn.execute("SELECT COUNT(*) FROM agent_model_calls WHERE task_id=?", (-task_id,)).fetchone()[0]
    print("worker", worker, "disabled", disabled, "calls", calls, "status", status, "receipts", receipts)
    if disabled:
        assert not calls and receipts == 0 and status != "done"
    else:
        assert calls and set(calls) == {"gpt-4o-mini"} and receipts == len(calls) and status == "done"


@pytest.mark.parametrize("muted", [False, True])
@pytest.mark.parametrize("worker", ["headless", "bot"])
def test_saved_discord_master_switch_gates_scheduled_delivery(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, worker: str, muted: bool,
) -> None:
    import asyncio
    import json
    from unittest.mock import AsyncMock

    from fastapi.testclient import TestClient
    from forven import bot, discord_webhook, notifications, runtime_worker, scheduler, system_pause
    from forven.agents import runner
    from forven.api import app

    _agent("brain")
    system_pause.set_system_mode("semi_auto")
    sent: list[str] = []

    def record(content: str, **kwargs: object) -> bool:
        sent.append(content)
        return True

    monkeypatch.setattr(bot, "_bot_token_or_none", lambda: None)
    monkeypatch.setattr(discord_webhook, "get_discord_webhook_url", lambda: "fixture")
    monkeypatch.setattr(discord_webhook, "post_webhook_message", record)
    monkeypatch.setattr(notifications, "_discord_configured", lambda: True)
    response = ("Local synthetic summary", {"input_tokens": 10, "output_tokens": 3, "total_tokens": 13})
    monkeypatch.setattr(runner, "_call_with_tools", AsyncMock(return_value=response))
    job = {"id": "local-test", "name": "Local review", "command": "Report status",
           "payload": json.dumps({"kind": "brain_invoke", "channel": "1234"})}
    assert asyncio.run(scheduler.run_job(job)) == ("ok", None)
    client = TestClient(app)
    level = "none" if muted else "all"
    saved = client.put("/api/settings/notifications", json={"notification_level": level})
    assert saved.status_code == 200
    assert client.get("/api/settings").json()["notification_level"] == level
    assert notifications.get_notification_preferences()["discord_mode"] == ("shadow" if muted else "policy")
    if muted:
        control = notifications.emit_notification("brain_response", title="Synthetic", channel_name="1234")
        assert control["delivery_mode"] == "app_only" and not sent
    if worker == "headless":
        assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 1
    else:
        gateway = bot.ForvenBot(agent_id=None)
        monkeypatch.setattr(gateway, "_maybe_recover_stale_tasks", AsyncMock())
        monkeypatch.setattr(gateway, "get_channel", lambda *_: object())

        async def capture(channel: object, content: str) -> None:
            sent.append(content)

        monkeypatch.setattr(gateway, "_send_response", capture)
        asyncio.run(gateway._process_pending_tasks())
    with db.get_db() as conn:
        [row] = conn.execute("SELECT status,result FROM tasks WHERE type='brain_invoke'").fetchall()
    stored = json.loads(row["result"])["response"]
    print("worker", worker, "muted", muted, "sends", sent, "saved type", type(stored).__name__)
    assert row["status"] == "done"
    assert sent == ([] if muted else [response[0]])
    assert stored == response[0]


@pytest.mark.parametrize("mode,supervised", [("manual", False), ("semi_auto", True), ("semi_auto", False)])
def test_disabled_brain_does_not_seed_and_dispatch_new_work(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, mode: str, supervised: bool,
) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from fastapi.testclient import TestClient
    from forven import runtime_worker, system_pause
    from forven.agents import runner
    from forven.api import app

    _agent("brain")
    if supervised:
        monkeypatch.setenv("FORVEN_SUPERVISED_PAPER", "1")
    system_pause.set_system_mode(mode)
    client = TestClient(app)
    assert client.patch("/api/agents/brain", json={"enabled": False}).status_code == 200
    assert client.get("/api/brain/overview").json()["status"]["enabled"] is False
    assert client.post("/api/brain/run-now", json={"message": "Check status"}).status_code == 409
    assert not _callbacks()
    calls = AsyncMock(return_value=("Synthetic answer", {}))
    monkeypatch.setattr(runner, "_call_with_tools", calls)
    first = asyncio.run(runtime_worker.process_brain_tasks_once())
    second = asyncio.run(runtime_worker.process_brain_tasks_once())
    print("disabled", mode, "supervised", supervised, "ticks", first, second, "calls", calls.await_count, "queue", _callbacks())
    assert not calls.await_count and not _callbacks()


def test_disabled_provider_and_operator_pause_survive_bot_recovery(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import model_selection
    from tests.test_bot_restart_survivors import _setup

    manager, spawns = _setup(monkeypatch, set())
    model_selection.enable_enforcement()
    assert not model_selection.list_connected_providers()
    ai = db.create_bot({"name": "Disconnected provider", "model": "openai:gpt-4o-mini"})
    grid = db.create_bot({"name": "Operator paused", "bot_type": "grid",
                          "rule_params": {"pair": "BTC", "lower": 10, "upper": 11, "levels": 3}})
    db.set_bot_run_id(ai, "old-ai")
    db.set_bot_status(ai, "running", pid=1111)
    db.set_bot_run_id(grid, "old-grid")
    db.set_bot_status(grid, "paused", pid=2222, error_message="Operator pause")
    for _ in range(2):
        assert manager.BotManager().recover_bots()["recovered"] == 0
        assert not spawns
        assert "connected" in db.get_bot_status(ai)["error_message"]
        assert db.get_bot_status(grid)["status"] == "paused"
        assert db.get_bot_status(grid)["error_message"] == "Operator pause"


@pytest.mark.parametrize("muted", [False, True])
def test_manual_approval_callback_obeys_discord_master_setting(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, muted: bool,
) -> None:
    import asyncio
    import json
    from unittest.mock import AsyncMock

    from fastapi.testclient import TestClient
    from forven import bot, discord_webhook, notifications, runtime_worker, system_pause
    from forven.agents import runner
    from forven.api import app

    _agent("brain")
    _agent("custom-research")
    assert system_pause.get_system_mode() == "manual"
    sent: list[tuple[str, str]] = []

    def record(content: str, *, channel_label: str, url: str) -> bool:
        sent.append((channel_label, content))
        return True

    monkeypatch.setattr(bot, "_bot_token_or_none", lambda: None)
    monkeypatch.setattr(discord_webhook, "get_discord_webhook_url", lambda: "fixture")
    monkeypatch.setattr(discord_webhook, "post_webhook_message", record)
    monkeypatch.setattr(notifications, "_discord_configured", lambda: True)
    monkeypatch.setattr(runner, "_call_with_tools", AsyncMock(return_value=("Local review result", {})))
    client = TestClient(app)
    level = "none" if muted else "all"
    assert client.put("/api/settings/notifications", json={"notification_level": level}).status_code == 200
    assert client.get("/api/settings").json()["notification_level"] == level
    assert notifications.get_notification_preferences()["discord_mode"] == ("shadow" if muted else "policy")
    task = brain.assign_task_direct("custom-research", "config_change", "Inspect config", "Inspect only", source="user")
    [review] = db.list_approvals(approval_type="task_approval")
    assert review["payload"]["task_id"] == task
    result = client.post(f"/api/approvals/{review['id']}/user-complete", json={"feedback": "Completed locally"})
    assert result.status_code == 200
    with db.get_db() as conn:
        [row] = conn.execute("SELECT payload,source FROM tasks WHERE type='brain_invoke'").fetchall()
    assert row["source"] == "user" and json.loads(row["payload"])["channel"] == "general"
    assert not sent
    assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 1
    print("manual approval", level, "webhook", sent)
    assert sent == ([] if muted else [("general", "Local review result")])
