"""Exercise guidance, current tool grants and retry boundaries with synthetic profiles."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from forven import config, db, runtime_worker, workspace
from forven.agents import context, runner, tool_definitions, tool_registry
from forven.agents.execution_state import load_execution
from forven.agents.providers import ProviderResponse, ToolCall


def _agent(agent_id: str, *, enabled: bool = True) -> dict:
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO agents(id,name,role,instructions,model,model_id,enabled,created_at)
               VALUES (?,?,'reviewer','DATABASE_ROLE','openai','gpt-4o-mini',?,datetime('now'))""",
            (agent_id, agent_id, int(enabled)),
        )
        return dict(conn.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone())


def _task(agent_id: str, kind: str = "analysis") -> dict:
    with db.get_db() as conn:
        cursor = conn.execute(
            """INSERT INTO agent_tasks(agent_id,type,title,description,status,created_at,source)
               VALUES (?,?,'Original question','Use the saved measurements','pending',datetime('now'),'user')""",
            (agent_id, kind),
        )
        return dict(conn.execute("SELECT * FROM agent_tasks WHERE id=?", (cursor.lastrowid,)).fetchone())


def _current(task: dict) -> dict:
    with db.get_db() as conn:
        return dict(conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task["id"],)).fetchone())


def _guidance(agent_id: str) -> None:
    from forven.bot_factory.memory import BotMemory

    workspace.write_workspace("IDENTITY.md", "SHARED_GUIDANCE")
    workspace.write_workspace("memory/MEMORY.md", "BRAIN_WORKING_NOTES")
    workspace.write_workspace(f"agents/{agent_id}/ROLE.md", "SHORT_ROLE")
    workspace.write_workspace(f"agents/{agent_id}/SOUL.md", "PERSONAL_SOUL")
    workspace.write_workspace(f"agents/{agent_id}/AGENTS.md", "PERSONAL_GUIDE")
    role = config.LEGACY_WORKSPACE_DIR / "agents" / agent_id / "ROLE.md"
    role.parent.mkdir(exist_ok=True, parents=True)
    role.write_text("LONGER_LEGACY_GUIDANCE", encoding="utf-8")
    BotMemory(agent_id).store("PRIVATE_BOT_OBSERVATION")


def _check_guidance(system: str, agent_id: str) -> None:
    from forven.api_core import _build_agent_documents
    from forven.bot_factory.memory import BotMemory

    for marker in ("SHARED_GUIDANCE", "LONGER_LEGACY_GUIDANCE", "PERSONAL_SOUL", "PERSONAL_GUIDE"):
        assert system.count(marker) == 1
    for marker in ("DATABASE_ROLE", "SHORT_ROLE", "PRIVATE_BOT_OBSERVATION"):
        assert marker not in system
    assert _build_agent_documents(agent_id)["role"] == "LONGER_LEGACY_GUIDANCE"
    assert [row["text"] for row in BotMemory(agent_id).list_recent()] == ["PRIVATE_BOT_OBSERVATION"]
    assert workspace.read_workspace("memory/MEMORY.md") == "BRAIN_WORKING_NOTES"
    assert (config.WORKSPACE_DIR / "agents" / agent_id / "ROLE.md").read_text() == "SHORT_ROLE"


def _disable(agent_id: str, tools_context: str, *names: str) -> None:
    with db.get_db() as conn:
        conn.executemany(
            """INSERT INTO agent_toolset_overrides(agent_id,context,tool_name,enabled,updated_at)
               VALUES (?,?,?,0,datetime('now'))""",
            [(agent_id, tools_context, name) for name in names],
        )


@pytest.fixture
def effects(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Load builtins before temporarily selecting a known small registry."""
    tool_definitions._ensure_tools_imported()
    for key in ("FORVEN_DISABLE_CHROMA", "FORVEN_DISABLE_CHROMA_IN_PROCESS"):
        monkeypatch.delenv(key, raising=False)
    applied: list[str] = []

    def entry(name: str, permission: str = "*", category: str = "general") -> tool_registry.ToolDef:
        async def record(params: dict) -> str:
            applied.append(name)
            return f"Completed {name}"

        return tool_registry.ToolDef(
            name=name, description=f"Fixture {name}.", input_schema={"type": "object", "properties": {}},
            handler=record, permissions=frozenset({permission}), category=category,
        )

    tools = [
        entry("read_file"), entry("list_local_datasets"), entry("assign_agent_task", "brain"),
        entry("write_file"), entry("mcp_fixture_measure", "mcp:fixture", "mcp"),
        entry("fixture_restricted", "another-agent"), entry("run_code"),
    ]
    monkeypatch.setattr(tool_registry, "_REGISTRY", {tool.name: tool for tool in tools})
    monkeypatch.setattr(runner, "AGENT_TOOLS", [{"name": "fallback_only"}])
    monkeypatch.setattr(runner, "_should_queue_brain_callback_for_completed_task", lambda **kw: False)
    monkeypatch.setattr("forven.brain.resolve_brain_provider_model", lambda *args: ("openai", "gpt-4o-mini"))
    return applied


@pytest.mark.parametrize("kind", ["analysis", "research"])
@pytest.mark.parametrize("empty", [False, True])
def test_worker_reads_resolved_role_and_current_grants(
    effects: list[str], monkeypatch: pytest.MonkeyPatch, kind: str, empty: bool,
) -> None:
    aid = "custom-reader"
    agent, task = _agent(aid), _task(aid, kind)
    _guidance(aid)
    _disable(aid, "research", "write_file", "list_local_datasets", *(["read_file"] if empty else []))
    offered: list[tuple[str, list[str], str]] = []

    async def capture(provider: str, model: str, messages: list, system: str, *, tools: list, **kwargs: object) -> tuple:
        offered.append((system, [tool["name"] for tool in tools], context._current_tools_context_var.get()))
        return "Synthetic review", {}

    monkeypatch.setattr(runner, "_call_with_tools", capture)
    monkeypatch.setattr(runner, "_provider_has_credentials", lambda *_: True)
    asyncio.run(runner.run_agent_task(agent, task))
    assert _current(task)["status"] == "done"
    (system, names, tools_context), = offered
    _check_guidance(system, aid)
    assert "BRAIN_WORKING_NOTES" not in system
    assert tools_context == "research" and names == ([] if empty else ["read_file"])
    assert ("# TOOLS" in system) is not empty
    assert "mcp_fixture_measure" not in system and not effects


def _run_brain(path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if path == "direct":
        from forven import api_core

        result = asyncio.run(api_core.post_brain_chat_direct(api_core.BrainChatBody(message="Local review")))
        assert result["ok"]
        return

    source = "ui_chat" if path.endswith("chat") else "scheduler"
    if source == "scheduler":
        from forven.system_pause import set_system_mode

        set_system_mode("auto")
    payload = json.dumps({"source": source, "message": "Local review"})
    with db.get_db() as conn:
        cursor = conn.execute(
            "INSERT INTO tasks(type,payload,status,claimed_at,source) VALUES('brain_invoke',?,'running',datetime('now'),?)",
            (payload, "user" if source == "ui_chat" else "system"),
        )
        task = dict(conn.execute("SELECT * FROM tasks WHERE id=?", (cursor.lastrowid,)).fetchone())
    if path.startswith("bot"):
        from forven.bot import ForvenBot

        bot = ForvenBot(agent_id=None)
        monkeypatch.setattr(bot, "_maybe_recover_stale_tasks", AsyncMock())
        monkeypatch.setattr(db, "claim_pending_tasks", lambda *a, **kw: [] if task["id"] in kw["exclude_ids"] else [task])
        asyncio.run(bot._process_pending_tasks())
    else:
        asyncio.run(runtime_worker._run_brain_task(task))
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM tasks WHERE id=?", (task["id"],)).fetchone()[0] == "done"


@pytest.mark.parametrize("path", ["direct", "worker_chat", "bot_chat", "worker_cycle", "bot_cycle"])
@pytest.mark.parametrize("empty", [False, True])
def test_brain_resolves_each_tier_against_current_grants(
    effects: list[str], monkeypatch: pytest.MonkeyPatch, path: str, empty: bool,
) -> None:
    _agent("brain")
    _guidance("brain")
    cycle = path.endswith("cycle")
    tools_context = "scheduled" if cycle else "interactive"
    expected = {"read_file"}
    if path != "direct":
        expected.add("assign_agent_task")
    if cycle:
        expected.add("write_file")
    _disable("brain", tools_context, "list_local_datasets", *(expected if empty else []))
    seen: list[tuple[str, set, str, str]] = []

    async def capture(provider: str, model: str, messages: list, system: str, *, tools: list, **kwargs: object) -> tuple:
        seen.append((system, {tool["name"] for tool in tools}, context._current_agent_id_var.get(),
                     context._current_tools_context_var.get()))
        return "Synthetic review", {}

    monkeypatch.setattr(runner, "_call_with_tools", capture)
    _run_brain(path, monkeypatch)
    (system, names, agent, gate), = seen
    _check_guidance(system, "brain")
    assert ("BRAIN_WORKING_NOTES" in system) is cycle
    assert (agent, gate) == ("brain", tools_context)
    assert names == (set() if empty else expected)
    assert "mcp_fixture_measure" not in system and not effects


def test_disabled_custom_agent_and_orphaned_roles_do_not_create_work(
    effects: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _agent("custom-disabled", enabled=False)
    task = _task("custom-disabled")
    workspace.write_workspace("agents/historical-only/ROLE.md", "OLD_ROLE")
    monkeypatch.setattr(runtime_worker, "_headless_task_processing_allowed", lambda: True)
    monkeypatch.setattr(runtime_worker, "_run_agent_task", AsyncMock(side_effect=AssertionError("unexpected worker")))
    assert asyncio.run(runtime_worker.process_agent_tasks_once()) == 0
    assert _current(task)["status"] == "pending"
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM agents WHERE id='historical-only'").fetchone()
    assert not effects


@pytest.mark.parametrize("actions", [False, True])
def test_streaming_chat_only_offers_current_interactive_grants(
    effects: list[str], actions: bool,
) -> None:
    from forven.assistant_session import _build_assistant_tools

    _agent("brain")
    _disable("brain", "interactive", "list_local_datasets")
    expected = {"read_file", "assign_agent_task"} if actions else {"read_file"}
    assert {tool["name"] for tool in _build_assistant_tools(actions)} == expected
    _disable("brain", "interactive", *expected)
    assert _build_assistant_tools(actions) == []


class _Provider:
    """Script one request per turn, including requests from an old conversation."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *script: str | Exception | None) -> None:
        self.script = iter(script)
        self.turns: list[tuple[str, list[dict], str, set[str]]] = []
        monkeypatch.setattr("forven.agents.providers.get_provider", lambda *_: self)
        monkeypatch.setattr("forven.model_selection.assert_callable", lambda *a, **kw: None)
        monkeypatch.setattr("forven.auth.store.get_token", lambda *_: "fake")
        monkeypatch.setattr(runner, "_provider_has_credentials", lambda *_: True)
        monkeypatch.setattr(runner, "_resolve_backup_provider", lambda *_: None)
        monkeypatch.setattr(runner, "_resolve_tool_call_chain", lambda p, m, aid: [(p, m)])

    async def call(self, model_id: str, messages: list[dict], system: str, tools: list[dict], token: str) -> ProviderResponse:
        self.turns.append((model_id, list(messages), system, {t["name"] for t in tools}))
        step = next(self.script)
        if isinstance(step, Exception):
            raise step
        return ProviderResponse(
            text="Complete" if step is None else "Checking",
            tool_calls=[] if step is None else [ToolCall(id=str(len(self.turns)), name=step, input={})],
            stop=step is None, raw_assistant_message={"role": "assistant", "content": "Reviewing"},
            usage={"input_tokens": 100, "output_tokens": 12},
        )

    def append_assistant(self, messages: list[dict], response: ProviderResponse) -> None:
        messages.append(response.raw_assistant_message)

    def append_tool_results(self, messages: list[dict], results: list[tuple[str, str]]) -> None:
        messages.extend({"role": "tool", "tool_call_id": key, "content": result} for key, result in results)


@pytest.mark.parametrize("explicit", [False, True])
def test_empty_toolset_never_turns_into_the_default_catalog(
    effects: list[str], monkeypatch: pytest.MonkeyPatch, explicit: bool,
) -> None:
    fake = _Provider(monkeypatch, "read_file", None)
    monkeypatch.setattr(runner, "AGENT_TOOLS", [{"name": "read_file"}])
    asyncio.run(runner._call_with_tools_single("openai", "gpt-4o-mini", [], "review", tools=[] if explicit else None))
    assert fake.turns[0][3] == (set() if explicit else {"read_file"})
    assert effects == ([] if explicit else ["read_file"])


def test_direct_read_only_request_rejects_an_unoffered_action_and_honors_offered_alias(
    effects: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _agent("brain")
    fake = _Provider(monkeypatch, "assign_agent_task", "forven_list_datasets", None)
    _run_brain("direct", monkeypatch)
    assert fake.turns[0][3] == {"read_file", "list_local_datasets"}
    assert effects == ["list_local_datasets"]


def test_dispatch_rechecks_the_grant_after_the_provider_sees_an_offered_tool(
    effects: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _agent("brain")
    fake = _Provider(monkeypatch, "read_file", None)

    async def revoke_before_dispatch(name: str, arguments: dict) -> str:
        _disable("brain", "interactive", name)
        return await tool_registry.execute_tool(name, arguments)

    monkeypatch.setattr(runner, "_execute_tool", revoke_before_dispatch)
    _run_brain("direct", monkeypatch)
    assert "read_file" in fake.turns[0][3]
    assert "disabled" in fake.turns[1][1][-1]["content"] and not effects


@pytest.mark.parametrize("path", ["analysis", "research", "agent_chat"])
def test_whitespace_only_role_uses_saved_instructions_without_rewriting_either_copy(
    effects: list[str], monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    agent = _agent("custom-reader")
    filename = "agents/custom-reader/ROLE.md"
    workspace.write_workspace(filename, "   \n")
    copies = {
        root / filename: (root / filename).read_bytes()
        for root in (config.WORKSPACE_DIR, config.LEGACY_WORKSPACE_DIR)
    }
    if path == "agent_chat":
        from forven.bot import ForvenBot

        chat = AsyncMock(return_value="Complete")
        monkeypatch.setattr("forven.agent_billing.agent_text", chat)
        bot = ForvenBot(agent_id=agent["id"])
        bot._agent_data = agent
        asyncio.run(bot._generate_agent_response("Review", "local", "fixture"))
        system = chat.await_args.kwargs["system"]
    else:
        task = _task(agent["id"], path)
        fake = _Provider(monkeypatch, None, None)
        asyncio.run(runner.run_agent_task(agent, task))
        assert _current(task)["status"] == "done"
        system = fake.turns[0][2]
    assert system.count("DATABASE_ROLE") == 1
    for document, original in copies.items():
        assert document.read_bytes() == original


def test_retry_preserves_message_history_and_model_but_uses_current_guidance_and_grants(
    effects: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = _agent("custom-reader")
    task = _task(agent["id"])
    _guidance(agent["id"])
    with db.get_db() as conn:
        conn.execute("INSERT INTO mcp_servers(name, transport, command) VALUES('fixture','stdio','unused')")
        conn.execute("INSERT INTO agent_mcp_grants(agent_id, server_name) VALUES('custom-reader','fixture')")
    fake = _Provider(monkeypatch, "mcp_fixture_measure", httpx.ReadTimeout("interrupted"), "mcp_fixture_measure", None)
    asyncio.run(runner.run_agent_task(agent, task))
    assert _current(task)["status"] == "pending"
    saved = load_execution(task["id"], agent["id"]).checkpoint
    assert saved["messages"][-1]["content"] == "Completed mcp_fixture_measure"
    assert saved["has_tools"] and not saved["inflight"]
    assert "LONGER_LEGACY_GUIDANCE" not in json.dumps(saved)
    assert "mcp_fixture_measure" in fake.turns[0][3]

    workspace.write_workspace("agents/custom-reader/ROLE.md", "CURRENT_ROLE")
    with db.get_db() as conn:
        conn.execute("DELETE FROM agent_mcp_grants WHERE agent_id='custom-reader'")
        conn.execute("UPDATE agent_tasks SET title='Different title' WHERE id=?", (task["id"],))
        conn.execute("UPDATE agents SET model_id='gpt-5.2' WHERE id='custom-reader'")
        fresh = dict(conn.execute("SELECT * FROM agents WHERE id='custom-reader'").fetchone())
    asyncio.run(runner.run_agent_task(fresh, _current(task)))
    assert _current(task)["status"] == "done"
    model, messages, system, offered = fake.turns[2]
    assert model == saved["model_id"] == "gpt-4o-mini"
    assert messages == saved["messages"] and "Original question" in messages[0]["content"]
    assert "CURRENT_ROLE" in system and "LONGER_LEGACY_GUIDANCE" not in system
    assert "mcp_fixture_measure" not in offered and "mcp_fixture_measure" not in system
    assert "unavailable" in fake.turns[3][1][-1]["content"]
    assert effects == ["mcp_fixture_measure"]
    assert not load_execution(task["id"], agent["id"]).checkpoint


def test_legacy_agent_alias_resolves_before_assignment(effects: list[str]) -> None:
    from forven.agents.tools_brain import _tool_assign_agent_task

    _agent("simulation-agent")
    workspace.write_workspace("agents/backtest-engineer/ROLE.md", "OLD_SIMULATION_ROLE")
    result = _tool_assign_agent_task({
        "agent_id": "backtest-engineer", "task_type": "analysis", "title": "Check timing",
        "description": "Compare the two simulated observations.",
    })
    assert "simulation-agent" in result
    with db.get_db() as conn:
        tasks = conn.execute("SELECT agent_id FROM agent_tasks").fetchall()
    assert [row[0] for row in tasks] == ["simulation-agent"]
