"""The operator CLI must use active identities and report the real queue outcome."""
from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from forven import config, db
from forven.agents import manager
from forven.cli import cli
from forven.roster import DEPRECATED_AGENT_IDS, LEGACY_AGENT_ALIASES, LIVE_AGENTS


@pytest.fixture
def profile(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(manager, "WORKSPACE_DIR", config.WORKSPACE_DIR)
    monkeypatch.setattr(manager, "LEGACY_WORKSPACE_DIR", config.LEGACY_WORKSPACE_DIR)
    return config.WORKSPACE_DIR


def _seed(agent_id: str, *, role: str = "strategy-developer", enabled: int = 1) -> None:
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO agents(id, name, role, enabled) VALUES(?, ?, ?, ?)",
            (agent_id, "Operator research", role, enabled),
        )


def _task_rows() -> list[dict]:
    with db.get_db() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM agent_tasks ORDER BY id")]


@pytest.mark.parametrize("agent_id", sorted(set(LIVE_AGENTS) | DEPRECATED_AGENT_IDS | set(LEGACY_AGENT_ALIASES)))
def test_reserved_agent_ids_are_refused_before_creating_workspace(profile: Path, agent_id: str) -> None:
    result = CliRunner().invoke(cli, ["team", "create", agent_id, "Test", "--role", "strategy-developer"])
    assert result.exit_code != 0 and "reserved" in result.output.lower()
    assert "different" in result.output.lower()
    assert not (profile / "agents" / agent_id).exists()
    with db.get_db() as conn:
        assert conn.execute("SELECT id FROM agents WHERE id=?", (agent_id,)).fetchone() is None


@pytest.mark.parametrize("agent_id", ["", "..", "parent/child", "parent\\child", " agent ", "ALPHA:BETA", "con", "LPT1"])
def test_agent_id_is_one_portable_directory_component(profile: Path, agent_id: str) -> None:
    result = CliRunner().invoke(cli, ["team", "create", agent_id, "Test", "--role", "research"])
    with db.get_db() as conn:
        assert conn.execute("SELECT id FROM agents WHERE id=?", (agent_id,)).fetchone() is None
    assert result.exit_code != 0 and "agent id" in result.output.lower()
    assert not (profile / "agents" / "parent").exists()


def test_team_create_does_not_follow_a_link_to_a_different_identity(profile: Path) -> None:
    other = profile / "agents" / "original"
    other.mkdir(parents=True)
    alias = other.with_name("alias")
    try:
        alias.symlink_to(other, target_is_directory=True)
    except OSError:
        # Systems without symlink rights can still reject a non-directory identity.
        alias.write_text("not an agent directory", encoding="utf-8")
    result = CliRunner().invoke(cli, ["team", "create", "alias", "Test", "--role", "research"])
    assert not list(other.iterdir())
    with db.get_db() as conn:
        assert conn.execute("SELECT id FROM agents WHERE id='alias'").fetchone() is None
    assert result.exit_code != 0 and "workspace" in result.output.lower()


@pytest.mark.parametrize("command", ["enable", "disable", "assign", "inspect"])
def test_missing_agent_never_reports_cli_success(profile: Path, command: str) -> None:
    args = ["team", command, "missing"] + (["Review this"] if command == "assign" else [])
    result = CliRunner().invoke(cli, args)
    assert result.exit_code != 0 and "team list" in result.output.lower()
    assert _task_rows() == []


@pytest.mark.parametrize("command", ["enable", "assign"])
def test_retired_execution_worker_rejection_is_actionable(profile: Path, command: str) -> None:
    _seed("execution-trader", role="executor", enabled=0)
    args = ["team", command, "execution-trader"] + (["Place order"] if command == "assign" else [])
    result = CliRunner().invoke(cli, args)
    assert result.exit_code != 0 and "retired" in result.output.lower()
    assert "Traceback" not in result.output
    assert _task_rows() == []


def test_user_research_can_be_claimed_in_manual_mode_after_reenable(profile: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["team", "create", "pilot_a", "Pilot", "--role", "strategy-developer"])
    assert result.exit_code == 0
    role = profile / "agents" / "pilot_a" / "ROLE.md"
    assert role.is_file()
    original = role.read_text()
    assert runner.invoke(cli, ["team", "disable", "pilot_a"]).exit_code == 0
    assignment = ["team", "assign", "pilot_a", "Study this setup"]
    disabled = runner.invoke(cli, assignment)
    assert disabled.exit_code != 0 and "disabled" in disabled.output.lower()
    assert _task_rows() == []
    assert runner.invoke(cli, ["team", "enable", "pilot_a"]).exit_code == 0
    assigned = runner.invoke(cli, assignment)
    assert assigned.exit_code == 0
    [task] = _task_rows()
    assert task["source"] == "user" and task["status"] == "pending"
    assert task["display_id"] in assigned.output
    assert [r["id"] for r in db.claim_pending_agent_tasks("pilot_a")] == [task["id"]]
    assert role.read_text() == original


def test_legacy_custom_developer_keeps_non_execution_work(profile: Path) -> None:
    _seed("execution-trader")
    result = CliRunner().invoke(cli, ["team", "assign", "execution-trader", "Review funding"])
    assert result.exit_code == 0
    [task] = _task_rows()
    assert task["type"] == "research" and task["source"] == "user"
    rejected = CliRunner().invoke(cli, ["team", "assign", "execution-trader", "Order", "--type", "execution"])
    assert rejected.exit_code != 0 and "retired" in rejected.output.lower()
    assert _task_rows() == [task]


def test_hub_creation_rejects_a_conflicting_identity_directory(profile: Path) -> None:
    from fastapi import HTTPException

    from forven import api_core

    agents = profile / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / "conflict").write_text("original", encoding="utf-8")
    with pytest.raises(HTTPException) as caught:
        api_core.post_strategy_developer_agent(api_core.LegacyAgentCreateBody(name="Conflict"))
    assert caught.value.status_code == 409 and "workspace" in caught.value.detail.lower()
    assert (agents / "conflict").read_text() == "original"
    with db.get_db() as conn:
        assert conn.execute("SELECT id FROM agents WHERE id='conflict'").fetchone() is None


def test_assignment_preserves_approval_gate_and_reports_the_block(
    profile: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import brain

    _seed("draft")
    monkeypatch.setattr(brain, "_approval_required_task_types", lambda: {"research"})
    result = CliRunner().invoke(cli, ["team", "assign", "draft", "Review this setup"])
    assert result.exit_code == 0 and "approval" in result.output.lower()
    [task] = _task_rows()
    assert task["source"] == "user" and task["status"] == "blocked"
    assert db.claim_pending_agent_tasks("draft") == []
    with db.get_db() as conn:
        approval = conn.execute("SELECT status FROM approvals WHERE target_id=?", (task["display_id"],)).fetchone()
        assert approval["status"] == "pending_approval"


def test_case_collision_does_not_overwrite_an_operator_managed_identity(profile: Path) -> None:
    _seed("analyst", enabled=0)
    role = profile / "agents" / "analyst" / "ROLE.md"
    role.parent.mkdir(parents=True)
    role.write_text("Local role", encoding="utf-8")
    result = CliRunner().invoke(cli, ["team", "create", "Analyst", "Replacement", "--role", "research"])
    assert result.exit_code != 0 and "already in use" in result.output.lower()
    with db.get_db() as conn:
        [row] = conn.execute("SELECT id,enabled,name FROM agents WHERE id='analyst' COLLATE NOCASE")
        assert tuple(row) == ("analyst", 0, "Operator research")
    assert role.read_text(encoding="utf-8") == "Local role"


@pytest.mark.parametrize("reserved", sorted(LEGACY_AGENT_ALIASES))
def test_hub_uses_a_unique_name_for_routing_aliases(profile: Path, reserved: str) -> None:
    from forven import api_core

    created = api_core.post_strategy_developer_agent(api_core.LegacyAgentCreateBody(name=reserved))
    assert created["id"] == f"{reserved}-2"
    assert (profile / "agents" / created["id"] / "ROLE.md").is_file()


@pytest.mark.parametrize("kind", ["config_change", " config_change ", "CONFIG_CHANGE"])
def test_task_type_spelling_cannot_bypass_review(profile: Path, kind: str) -> None:
    _seed("draft")
    result = CliRunner().invoke(cli, ["team", "assign", "draft", "Review settings", "--type", kind])
    assert result.exit_code == 0 and "approval" in result.output.lower()
    [task] = _task_rows()
    assert task["type"] == "config_change" and task["status"] == "blocked"
    assert db.claim_pending_agent_tasks("draft") == []
    with db.get_db() as conn:
        approval = conn.execute("SELECT status FROM approvals WHERE target_id=?", (task["display_id"],)).fetchone()
        assert approval["status"] == "pending_approval"


def test_approval_cannot_revive_a_cancelled_terminal_task(profile: Path) -> None:
    from forven import brain

    _seed("draft")
    with db.get_db() as conn:
        conn.execute("INSERT INTO strategies(id, name, stage, status) VALUES('S09999','Retired','rejected','rejected')")
    task_id = brain.assign_task_direct(
        "draft", "config_change", "Review S09999", "Change configuration for S09999", strategy_id="S09999",
    )
    [task] = _task_rows()
    assert task["id"] == task_id and task["status"] == "cancelled"
    assert task["completed_at"] and "already terminal" in task["error"]
    with db.get_db() as conn:
        assert conn.execute("SELECT id FROM approvals WHERE target_id=?", (task["display_id"],)).fetchone() is None


def test_custom_research_task_type_keeps_its_identity(profile: Path) -> None:
    _seed("draft")
    result = CliRunner().invoke(cli, ["team", "assign", "draft", "Compare settings", "--type", "CustomStudy"])
    assert result.exit_code == 0
    [task] = _task_rows()
    assert task["type"] == "CustomStudy" and task["status"] == "pending"
