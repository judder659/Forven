"""Upgrade without deleting an operator's work or restoring retired execution."""

import json
from pathlib import Path

import pytest
from fastapi import HTTPException

from forven import api_core, bot, config, db
from forven.agents import manager
from forven.api_domains import trading
from forven.roster import DEPRECATED_AGENT_IDS


@pytest.fixture
def profile(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(manager, "WORKSPACE_DIR", config.WORKSPACE_DIR)
    monkeypatch.setattr(manager, "LEGACY_WORKSPACE_DIR", config.LEGACY_WORKSPACE_DIR)


def _insert_agent(agent_id: str, *, role: str, enabled: int = 1, name: str | None = None) -> None:
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO agents
                (id, name, role, enabled, visibility, instructions, model_id, schedule_type, schedule_expr)
               VALUES (?,?,?,?,'internal','Local instructions','chosen-model','interval','3600')""",
            (agent_id, name or agent_id.replace("-", " ").title(), role, enabled),
        )


def _insert_task(agent_id: str, status: str, kind: str = "research") -> int:
    with db.get_db() as conn:
        cursor = conn.execute(
            """INSERT INTO agent_tasks
               (agent_id,type,title,description,input_data,output_data,audit_log,status,feedback,retry_at,error)
               VALUES (?,?,'Task','Original request',?,'{"value":12}','[{"checked":true}]',?,
                       'Saved feedback','2026-12-14T12:00:00Z','Original diagnostic')""",
            (agent_id, kind, json.dumps({"trade_id": "order-" + status}), status),
        )
        task_id = int(cursor.lastrowid)
        conn.execute("UPDATE agent_tasks SET display_id=? WHERE id=?", (f"T{task_id:05d}", task_id))
        return task_id


def _records(agent_id: str) -> tuple[dict, dict[int, dict]]:
    with db.get_db() as conn:
        agent = conn.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
        tasks = conn.execute("SELECT * FROM agent_tasks WHERE agent_id=?", (agent_id,)).fetchall()
        return dict(agent) if agent else {}, {t["id"]: dict(t) for t in tasks}


@pytest.mark.parametrize("agent_id", sorted(DEPRECATED_AGENT_IDS))
def test_builtin_retirement_preserves_history_settings_and_approvals(
    profile: None, agent_id: str,
) -> None:
    _insert_agent(agent_id, role=agent_id)
    open_states = {"pending", "running", "interrupted", "paused_manual"}
    for status in ("done", "failed", "cancelled", "reviewed", "pending", "running", "interrupted", "paused_manual"):
        _insert_task(agent_id, status)
    before, history = _records(agent_id)
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO approvals (approval_type, target_type, target_id, requested_status, status, actor, created_at, updated_at)
               VALUES ('stage','strategy','S00001','live_graduated','pending_approval',?,datetime('now'),datetime('now'))""", (agent_id,),
        )
        approval = dict(conn.execute("SELECT * FROM approvals").fetchone())
    first = bot.seed_default_agents()
    assert agent_id in first["removed_deprecated"]
    after, tasks = _records(agent_id)
    assert after == {**before, "enabled": 0}
    assert tasks.keys() == history.keys()
    for task_id, old in history.items():
        if old["status"] not in open_states:
            assert tasks[task_id] == old
        else:
            assert tasks[task_id]["completed_at"]
            assert tasks[task_id] == {**old, "status": "cancelled", "completed_at": tasks[task_id]["completed_at"]}
    assert not bot.seed_default_agents()["removed_deprecated"]
    assert _records(agent_id) == (after, tasks)
    with db.get_db() as conn:
        assert dict(conn.execute("SELECT * FROM approvals").fetchone()) == approval
        lineage = conn.execute(
            "SELECT * FROM task_audit_log WHERE agent_id=? AND tool_name='retire_agent_task'", (agent_id,),
        ).fetchall()
    assert len(lineage) == len(open_states)
    assert {json.loads(row["input_json"])["previous_status"] for row in lineage} == open_states
    assert all("Original request" not in row["input_json"] for row in lineage)


@pytest.mark.parametrize("agent_id", sorted(DEPRECATED_AGENT_IDS))
@pytest.mark.parametrize("enabled", [0, 1])
def test_historical_custom_developer_slug_collision_preserves_the_identity_and_its_work(
    profile: None, agent_id: str, enabled: int,
) -> None:
    _insert_agent(agent_id, role="strategy-developer", enabled=enabled)
    _insert_task(agent_id, "pending")
    before = _records(agent_id)
    assert agent_id not in bot.seed_default_agents()["removed_deprecated"]
    assert _records(agent_id) == before


def test_operator_named_cli_agent_is_not_mistaken_for_a_historical_identity(profile: None) -> None:
    _insert_agent("data-scientist", role="Experimental analysis", name="Local data reviewer")
    _insert_task("data-scientist", "pending")
    before = _records("data-scientist")
    bot.seed_default_agents()
    assert _records("data-scientist") == before


def test_retired_execution_requests_still_protect_unresolved_fills(profile: None) -> None:
    _insert_agent("execution-trader", role="Execute trades on HyperLiquid testnet.")
    for status in ("pending", "running", "cancelled", "done"):
        _insert_task("execution-trader", status, "execution")
    assert trading._pending_execution_trade_ids() == {"order-pending", "order-running"}
    bot.seed_default_agents()
    assert trading._pending_execution_trade_ids() == {"order-pending", "order-running"}
    assert not db.claim_pending_agent_tasks("execution-trader")
    assert all(t["status"] not in {"pending", "running"} for t in _records("execution-trader")[1].values())


def test_retired_agents_cannot_be_reenabled_or_given_fresh_work(profile: None) -> None:
    _insert_agent("execution-trader", role="executor", enabled=0)
    bot.seed_default_agents()
    for update in ({"enabled": True}, {"role": "strategy-developer"}, {"name": "Other"}):
        with pytest.raises(HTTPException) as caught:
            api_core.patch_agent("execution-trader", api_core.LegacyAgentUpdateBody(**update))
        assert caught.value.status_code == 409
    with db.get_db() as conn, pytest.raises(ValueError, match="retired"):
        db.create_task_container(conn, "execution-trader", "execution", "Place order", "Legacy", None)
    _insert_task("execution-trader", "pending", "execution")
    assert not db.claim_pending_agent_tasks("execution-trader")


@pytest.mark.parametrize("agent_id", sorted(DEPRECATED_AGENT_IDS))
def test_new_agent_web_slugs_cannot_inherit_retired_history_or_permissions(profile: None, agent_id: str) -> None:
    created = api_core.post_strategy_developer_agent(
        api_core.LegacyAgentCreateBody(name=agent_id.replace("-", " ").title())
    )
    assert created["id"] == f"{agent_id}-2"


@pytest.mark.parametrize("role", ["executor", "strategy-developer"])
def test_delete_cannot_erase_retired_execution_evidence(profile: None, role: str) -> None:
    _insert_agent("execution-trader", role=role)
    _insert_task("execution-trader", "running", "execution")
    bot.seed_default_agents()
    before = _records("execution-trader")
    with pytest.raises(HTTPException) as caught:
        api_core.delete_agent_row("execution-trader")
    assert caught.value.status_code == 409
    assert _records("execution-trader") == before
    assert trading._pending_execution_trade_ids() == {"order-running"}


def test_retirement_is_atomic_if_audit_storage_fails(profile: None) -> None:
    import sqlite3

    _insert_agent("execution-trader", role="executor")
    _insert_task("execution-trader", "pending", "execution")
    before = _records("execution-trader")
    with db.get_db() as conn:
        conn.execute(
            """CREATE TRIGGER reject_retirement BEFORE INSERT ON task_audit_log
               WHEN NEW.tool_name='retire_agent_task'
               BEGIN SELECT raise(ABORT, 'audit unavailable'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError, match="audit unavailable"):
        bot.seed_default_agents()
    assert _records("execution-trader") == before
    assert trading._pending_execution_trade_ids() == {"order-pending"}
