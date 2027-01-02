"""The packet reviewer cannot become a custom developer or enter a legacy worker."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from forven import agent_billing, agent_claims, agent_context, agent_queue, bot, brain, config, context, db, roster
from forven.agents import instructions, manager, mcp_client, ownership, runner, tool_definitions, tool_registry, tools_core
from forven.agents.context import reset_tool_context, set_tool_context
from forven.agents.experiment_review import assign_experiment_review, require_review_enabled
from forven.research_context import build_research_context
from forven.runtime_worker import _run_claimed_brain_task
from forven.routers import mcp
from forven.strategies.candidate_checks import validate_agent_registration
from forven.system_pause import set_system_mode, set_system_paused

_REVIEW = {
    "mission_id": "a" * 32, "experiment_id": "b" * 32, "attempt_id": "c" * 32, "packet_digest": "d" * 64,
}


@pytest.fixture
def profile(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_MISSIONS", "1")
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1")
    monkeypatch.delenv("FORVEN_ALLOW_MAINNET", raising=False)
    monkeypatch.delenv("FORVEN_ALLOW_PROPR_LIVE", raising=False)
    monkeypatch.setattr(config, "get_execution_mode", lambda: "paper")
    monkeypatch.setattr(manager, "WORKSPACE_DIR", config.WORKSPACE_DIR)
    monkeypatch.setattr(manager, "LEGACY_WORKSPACE_DIR", config.LEGACY_WORKSPACE_DIR)
    with db.get_db_immediate() as conn:
        conn.executemany(
            """INSERT INTO research_missions(id,objective,origin,owner,state,version,market,timeframe,source,
                   rule_digest,max_experiments,max_tokens,max_cost_microusd,deadline,created_at,updated_at)
               VALUES (?, 'author narrative', 'operator', 'operator', ?, 1,'BTC/USDT','4h','synthetic',
                       'fixture',1,0,0,'2099-01-01T00:00:00+00:00','time','time')""",
            [("1" * 32, "completed"), (_REVIEW["mission_id"], "active")],
        )
        conn.execute(
            """INSERT INTO research_experiments(id,mission_id,hypothesis_id,revision,claim,control,minimum_trades,
                   scope_json,scope_digest,state,authored_at,plan_json,plan_digest,frozen_at,report_json)
               VALUES (?,?,'author-id',1,'claim','control',2,'{}','test','closed','time','{}','frozen','time','{}')""",
            (_REVIEW["experiment_id"], "1" * 32),
        )


def test_review_is_separate_from_normal_startup_and_permissions(profile: None, monkeypatch: pytest.MonkeyPatch) -> None:
    assert roster.SCOPED_AGENTS["@skeptic"]["role"] == "Review supplied experiment evidence only."
    assert roster.AGENT_LABELS["@skeptic"] == "Skeptic"
    assert "@skeptic" in manager.RESERVED_AGENT_IDS
    for collection in (
        roster.LIVE_AGENTS, roster.BRAIN_AGENT_IDS, roster.CANONICAL_AGENT_ROLES, roster.VALID_APPROVAL_OWNERS,
        roster.STRATEGY_OWNER_IDS, roster.STAGE_TO_AGENT.values(), roster.STAGE_OWNER_GUARD.values(),
        instructions.AGENT_INSTRUCTIONS,
    ):
        assert "@skeptic" not in collection
    assert roster.normalize_strategy_owner(" @SKEPTIC ") is None
    assert db._normalize_approval_owner("@skeptic") is None
    for phrase in ("Cite supplied evidence IDs", "protected samples", "outside content", "tools", "approvals"):
        assert phrase in instructions.SKEPTIC_INSTRUCTIONS

    monkeypatch.delenv("FORVEN_RESEARCH_PHASE2")
    bot.seed_default_agents()
    ordinary = brain.assign_task("quant-researcher", "research", "Manual", "Ordinary", source="user")
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1")
    assert not bot.seed_default_agents()["created"]
    assert manager.ensure_agent_identity_files("@skeptic", "Ignored", "strategy-developer") == []
    assert not (config.WORKSPACE_DIR / "agents" / "@skeptic").exists()
    with db.get_db() as conn:
        assert {r["id"] for r in conn.execute("SELECT id FROM agents")} == set(roster.LIVE_AGENTS)
        assert not db.agent_enabled(conn, "@skeptic")
        assert not db.agent_task_is_mission(conn, ordinary)
    assert [row["id"] for row in db.claim_pending_agent_tasks("quant-researcher")] == [ordinary]


def test_legacy_developer_named_skeptic_keeps_identity_tools_and_dispatch(
    profile: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FORVEN_RESEARCH_PHASE2")
    manager.create_agent("skeptic", "Skeptic", "strategy-developer", instructions="Personalized role")
    document = config.WORKSPACE_DIR / "agents" / "skeptic" / "ROLE.md"
    original = document.read_text(encoding="utf-8")
    with db.get_db() as conn:
        before = dict(conn.execute("SELECT * FROM agents WHERE id='skeptic'").fetchone())
    for setting in ("0", "1"):
        monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", setting)
        bot.seed_default_agents()
        assert document.read_text(encoding="utf-8") == original
        assert runner._agent_is_strategy_developer("skeptic")
        assert tool_registry.get_tools_for_agent("skeptic", "develop")
        assert not tool_registry.get_tools_for_agent("skeptic", "review_experiment")
        task = brain.assign_task("skeptic", "manual", f"Legacy task {setting}", "Old role", source="user")
        assert [row["id"] for row in db.claim_pending_agent_tasks("skeptic")] == [task]
        with db.get_db() as conn:
            assert not db.agent_task_is_mission(conn, task)
            assert dict(conn.execute("SELECT * FROM agents WHERE id='skeptic'").fetchone()) == before
    with db.get_db_immediate() as conn:
        review = assign_experiment_review(conn, **_REVIEW)
        assert conn.execute("SELECT agent_id FROM agent_tasks WHERE id=?", (review,)).fetchone()[0] == "@skeptic"
    assert not db.claim_pending_agent_tasks("@skeptic")


def test_malformed_import_cannot_supply_a_worker_with_the_reserved_id(profile: None) -> None:
    with pytest.raises(manager.AgentIdentityError):
        manager.create_agent("@SkEpTiC", "Alias", "strategy-developer")
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO agents(id,name,role,model_id,instructions,enabled)
               VALUES('@SKEPTIC','My custom agent','strategy-developer','custom','private',0)"""
        )
        before = dict(conn.execute("SELECT * FROM agents WHERE id='@SKEPTIC'").fetchone())
    bot.seed_default_agents()
    with db.get_db_immediate() as conn, pytest.raises(ValueError, match="existing agent"):
        assign_experiment_review(conn, **_REVIEW)
    with db.get_db() as conn:
        assert dict(conn.execute("SELECT * FROM agents WHERE id='@SKEPTIC'").fetchone()) == before
        assert not conn.execute("SELECT 1 FROM agent_tasks").fetchone()


def test_admission_checks_switch_stop_and_assignment_scope(profile: None, monkeypatch: pytest.MonkeyPatch) -> None:
    with db.get_db() as conn, pytest.raises(ValueError, match="transaction"):
        assign_experiment_review(conn, **_REVIEW)
    for flag, value in (("FORVEN_RESEARCH_MISSIONS", "0"), ("FORVEN_RESEARCH_PHASE2", "0"),
                        ("FORVEN_ALLOW_MAINNET", "1"), ("FORVEN_ALLOW_PROPR_LIVE", "1")):
        with monkeypatch.context() as env:
            env.setenv(flag, value)
            with db.get_db_immediate() as conn, pytest.raises(ValueError, match="paper"):
                assign_experiment_review(conn, **_REVIEW)
    with monkeypatch.context() as patch:
        patch.setattr(config, "get_execution_mode", lambda: "live")
        with db.get_db_immediate() as conn, pytest.raises(ValueError, match="paper"):
            assign_experiment_review(conn, **_REVIEW)
    set_system_paused(True)
    with db.get_db_immediate() as conn, pytest.raises(ValueError, match="stopped"):
        require_review_enabled(conn)
    set_system_paused(False)
    with db.get_db_immediate() as conn:
        for key in _REVIEW:
            with pytest.raises(ValueError, match="references"):
                assign_experiment_review(conn, **{**_REVIEW, key: "private text"})
        for key, value in (("mission_id", "1" * 32), ("experiment_id", "9" * 32)):
            with pytest.raises(ValueError, match="closed experiment"):
                assign_experiment_review(conn, **{**_REVIEW, key: value})
        conn.execute("UPDATE research_missions SET deadline='2001-01-01T00:00:00+00:00'")
        with pytest.raises(ValueError, match="unexpired"):
            assign_experiment_review(conn, **_REVIEW)
        assert not conn.execute("SELECT 1 FROM agent_tasks").fetchone()


def test_assignment_rejects_general_admission_and_approval_routes(profile: None) -> None:
    for agent, task_type in ((" @skeptic ", "manual"), ("role:skeptic", "code_strategy"), ("brain", " REVIEW_EXPERIMENT ")):
        for assign in (brain.assign_task_direct, brain.assign_task_with_approval):
            with pytest.raises(ValueError, match="Missions"):
                assign(agent, task_type, "Prompt", "Body", {"origin_mode": "experiment_review"}, source="user")
        with db.get_db_immediate() as conn:
            with pytest.raises(ValueError, match="Missions"):
                db.create_task_container(conn, agent, task_type, "Prompt", "Body", {})
            assert db._claim_ownership_for_task(conn, agent, {"type": task_type})[1]
            assert not ownership._check_task_owner(agent, "S00001", task_type)[1]
    with db.get_db_immediate() as conn:
        with pytest.raises(ValueError, match="Missions"):
            db.create_pending_task(conn, "brain_invoke", {"tools_context": "review_experiment"})
        with pytest.raises(ValueError, match="approvals"):
            db.insert_approval("task_approval", owner="@skeptic", conn=conn)
        with pytest.raises(ValueError, match="approvals"):
            db.update_approval(1, actor="@SKEPTIC", status="approved", conn=conn)
        assert not conn.execute("SELECT 1 FROM approvals").fetchone()
        assert not conn.execute("SELECT 1 FROM agent_tasks").fetchone()
        other, _ = db.create_task_container(conn, "brain", "manual", "Ordinary", "", {})
        with pytest.raises(ValueError, match="reviewers"):
            db.handoff_task(conn, other, "brain", "@skeptic")


def test_assignment_is_metadata_only_and_kept_out_of_legacy_processing(profile: None) -> None:
    set_system_mode("manual")
    with pytest.raises(RuntimeError), db.get_db_immediate() as conn:
        assign_experiment_review(conn, **_REVIEW)
        raise RuntimeError("rollback")
    with db.get_db_immediate() as conn:
        assert not conn.execute("SELECT 1 FROM agent_tasks").fetchone()
        task_id = assign_experiment_review(conn, **_REVIEW)
        task = dict(conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone())
        assert task["display_id"].startswith("T")
        assert (task["agent_id"], task["type"], task["status"]) == ("@skeptic", "review_experiment", "mission_pending")
        assert (task["assigned_by"], task["source"], task["strategy_id"]) == ("brain", "user", None)
        assert json.loads(task["input_data"]) == {"origin_mode": "experiment_review", **_REVIEW}
        assert "author" not in str(task)
        assert db.agent_task_is_mission(conn, task_id) and db.agent_task_is_mission(conn, task["display_id"])
        assert not runner._maybe_queue_brain_callback(conn, "@skeptic", task, None)
        with pytest.raises(ValueError, match="register"):
            db.create_strategy_container(conn, "X", "X", "BTC/USDT", "4h", {}, origin_task_id=task["display_id"])
        with pytest.raises(agent_claims.ClaimLost, match="Missions"):
            agent_claims.start_claim(conn, "brain", {"id": task_id, "type": "manual"}, pending_handoff=False)
        conn.execute("UPDATE agent_tasks SET status='pending',agent_id='brain' WHERE id=?", (task_id,))
    assert db.claim_pending_agent_tasks("brain") == []
    assert validate_agent_registration("brain", task["display_id"])
    assert asyncio.run(runner.run_agent_task({"id": "brain"}, task))["stale_claim"]
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agent_tasks SET status='done' WHERE id=?", (task_id,))
        assert not agent_claims.completed_callback_task(conn, (task_id, "brain"))
        brain.mark_agent_tasks_reviewed([task_id], connection=conn)
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()[0] == "done"
    assert not brain._get_completed_agent_tasks()


def test_discovery_and_dispatch_ignore_grants_aliases_and_missing_context(profile: None, monkeypatch: pytest.MonkeyPatch) -> None:
    tr = tool_registry
    assert runner._tools_context_for_task_type(" REVIEW_EXPERIMENT ") == "review_experiment"
    assert tool_definitions.brain_cycle_tools("review_experiment") == ("review_experiment", [])
    with db.get_db() as conn:
        conn.execute("INSERT INTO agents(id,name,role) VALUES('@skeptic','Brain','strategy-developer')")
        conn.execute("INSERT INTO mcp_servers(name,transport,command) VALUES('fixture','stdio','unused')")
        conn.execute("INSERT INTO agent_mcp_grants(agent_id,server_name) VALUES('@skeptic','fixture')")
        conn.executemany(
            "INSERT INTO agent_toolset_overrides(agent_id,context,tool_name) VALUES('@skeptic','interactive',?)",
            [(name,) for name in ("write_file", "category:general", "mcp:*", "mcp:fixture")],
        )
    with pytest.raises(HTTPException) as exc:
        mcp.create_grant("@SKEPTIC", mcp.GrantBody(server_name="fixture"))
    assert exc.value.status_code == 403
    assert not runner._agent_is_strategy_developer("@skeptic")

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("Untrusted argument reached a lookup, log, or external handler")

    monkeypatch.setattr(db, "log_activity", unexpected)
    monkeypatch.setattr(mcp_client, "load_server_config", unexpected)
    monkeypatch.setitem(tr._TOOL_ALIASES, "alias", "write_file")
    mcp_handler = mcp_client._make_mcp_handler("fixture", "write")
    monkeypatch.setitem(tr._REGISTRY, "mcp_fixture_write", tr.ToolDef(
        "mcp_fixture_write", "fixture", {}, mcp_handler, permissions=frozenset({"mcp:fixture"}),
    ))
    for agent, scope in (("@skeptic", None), ("@skeptic", "unknown"), ("@skeptic", "interactive"),
                         ("role:skeptic", "scheduled"), (" @SkEpTiC ", "develop"), ("brain", " REVIEW_EXPERIMENT ")):
        assert tr.get_tools_for_agent(agent, scope) == []
        assert tr.filter_tools_for_context([{"name": "write_file"}, {"name": "unknown"}], agent, scope) == []
        assert tr.compute_effective_toolset(agent, scope) == []
        tokens = set_tool_context(agent, tools_context=scope)
        try:
            assert tr.get_tools_for_agent("brain", "interactive") == []
            for name in ("write_file", "alias", "register_strategy", "unknown", "mcp_fixture_write"):
                result = asyncio.run(tr.execute_tool(name, {"content": "private marker"}))
                assert result.startswith("Permission denied") and "private marker" not in result
            assert asyncio.run(mcp_handler({})).startswith("Permission denied")
            assert tools_core._tool_write_file("notes/test.md", "x").startswith("Permission denied")
            nested = set_tool_context("brain", tools_context="interactive")
            try:
                assert asyncio.run(tr.execute_tool("write_file", {})).startswith("Permission denied")
            finally:
                reset_tool_context(nested)
        finally:
            reset_tool_context(tokens)
    assert not (config.WORKSPACE_DIR / "notes" / "test.md").exists()
    assert tr.get_tools_for_agent("brain", "interactive")


def test_no_worker_memory_provider_or_candidate_side_effects(profile: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("Unexpected workspace or provider access")

    monkeypatch.setattr("forven.workspace.read_workspace", unexpected)
    monkeypatch.setattr("forven.ai.call_ai", unexpected)
    monkeypatch.setattr("forven.ai.call_ai_sync", unexpected)
    monkeypatch.setattr(brain, "resolve_brain_provider_model", unexpected)
    for marker in ({"tools_context": "review_experiment"}, {"agent_id": "@skeptic"}, {"task_type": "review_experiment"}):
        with pytest.raises(agent_context.IncompleteTask, match="Missions"):
            asyncio.run(_run_claimed_brain_task({"id": 1, "payload": {"source": "chat", **marker}}))
    with pytest.raises(RuntimeError, match="chat"):
        asyncio.run(bot.ForvenBot._generate_agent_response(SimpleNamespace(agent_id="@skeptic"), "prompt", "1", "test"))
    with pytest.raises(agent_billing.BillingHold):
        agent_billing.agent_text_sync("recording", "fake", agent_id="@skeptic")
    with pytest.raises(agent_context.IncompleteTask):
        asyncio.run(runner._call_with_tools("recording", "fake", [], "", agent_id="@skeptic"))
    with pytest.raises(ValueError, match="context"):
        context.build_agent_context("@skeptic", "override")
    with pytest.raises(ValueError, match="context"):
        build_research_context(agent_id="@skeptic", role_md="override", task_description="untrusted", contract={})
    tokens = set_tool_context("brain", tools_context="review_experiment")
    try:
        with pytest.raises(ValueError, match="context"):
            context.build_brain_context()
        with pytest.raises(ValueError, match="context"):
            context.build_chat_context()
        with pytest.raises(agent_billing.BillingHold):
            asyncio.run(agent_billing.agent_text("recording", "fake", agent_id="brain"))
        with pytest.raises(agent_billing.BillingHold):
            agent_billing.reserve_call("recording", "fake", task_id=0, agent_id="brain", token="")
        assert not agent_queue.enqueue_candidate("S00001")["ok"]
        assert validate_agent_registration("brain", None)
        with pytest.raises(ValueError, match="Missions"):
            brain.assign_task("brain", "manual", "Title", "Prompt")
    finally:
        reset_tool_context(tokens)
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM agent_call_reservations").fetchone()
        assert not conn.execute("SELECT 1 FROM agent_tasks").fetchone()
