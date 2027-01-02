"""Phase 4 worker assignment tests on disposable, disarmed profiles."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
from threading import Barrier

import pytest

from forven import db
from forven.research_missions import assignments as workers, dispatch, policy
from forven.research_missions.models import MissionError
from tests.test_research_mission_dispatch import _ARGS, _enqueue, profile as profile

_SCOPE = {"evidence_digest": "a" * 64, "policy_version": 2, "grant_id": "paper"}


@pytest.fixture(autouse=True)
def pilot(profile: None, monkeypatch: pytest.MonkeyPatch) -> None:
    for flag in ("PHASE2", "PHASE3", "PORTFOLIO", "PROPOSALS", "PHASE4_SHADOW"):
        monkeypatch.setenv("FORVEN_RESEARCH_" + flag, "1")
    monkeypatch.setenv("FORVEN_API_CONTROL_PLANE_ONLY", "1")
    monkeypatch.setattr("socket.socket.connect", lambda *a, **kw: pytest.fail("No network access"))
    with db.get_db_immediate() as conn:
        conn.executemany("""
            INSERT INTO agents(id,name,role,instructions,model_id)
            VALUES(?, 'Skeptic', 'quant-researcher', 'private notes', 'test-model')
        """, [(name,) for name in (
            "quant-researcher", "alpha", "beta", "skeptic", "@skeptic", "risk-manager",
            "strategy-developer", "full-stack-engineer", "execution-trader", "brain",
        )])


def _candidate(conn: sqlite3.Connection, agent_id: str) -> dict:
    return next(item for item in workers.inspect(conn, "research")["candidates"] if item["agent_id"] == agent_id)


def _bind(conn: sqlite3.Connection, agent_id: str, *, enabled: bool = True, preference: int = 20) -> dict:
    item = _candidate(conn, agent_id)
    return workers.bind(conn, agent_id, identity=item["identity"], expected_version=item["binding_version"],
                        enabled=enabled, preference=preference)


def _comparison(conn: sqlite3.Connection) -> dict:
    return {
        "mission_id": _ARGS["mission_id"], "attempt_id": _ARGS["attempt_id"], "task_id": _enqueue(conn), **_SCOPE,
    }


def test_read_only_inspection_uses_roster_without_role_or_name_grants() -> None:
    with db.get_db() as conn:
        conn.execute("PRAGMA query_only=ON")
        view = workers.inspect(conn, "research")
        assert view["selected"] == "quant-researcher"
        assert not _candidate(conn, "skeptic")["eligible"]
        assert not _candidate(conn, "@skeptic")["bindable"]
        assert workers.inspect(conn, "comparison")["selected"] == "simulation-agent"
        assert workers.inspect(conn, "review")["selected"] is None
        assert workers.inspect(conn, "research", pinned="alpha")["selected"] is None
        assert "private notes" not in json.dumps(view) and "test-model" not in json.dumps(view)
        assert not conn.total_changes


@pytest.mark.parametrize("agent_id", [
    "simulation-agent", "@skeptic", "risk-manager", "strategy-developer", "full-stack-engineer",
    "execution-trader", "brain",
])
def test_reserved_owners_cannot_receive_a_custom_binding(agent_id: str) -> None:
    with db.get_db_immediate() as conn, pytest.raises(MissionError):
        _bind(conn, agent_id)


def test_explicit_binding_priority_ties_and_missing_pin() -> None:
    with db.get_db_immediate() as conn:
        assert _bind(conn, "beta")["selected"] == "beta"
        assert _bind(conn, "alpha")["selected"] == "alpha"
        assert _bind(conn, "skeptic", preference=0)["selected"] == "skeptic"
        assert workers.inspect(conn, "review", pinned="skeptic")["selected"] is None
        assert workers.inspect(conn, "comparison", pinned="alpha")["selected"] is None
        assert workers.inspect(conn, "research", pinned="beta")["selected"] == "beta"
        conn.execute("UPDATE agents SET enabled=0 WHERE id='beta'")
        with pytest.raises(MissionError):
            workers.assign(conn, "pin", "research", pinned="beta", **_SCOPE)
        assert not workers.snapshot(conn, "pin")
        assert workers.inspect(conn, "research")["selected"] == "skeptic"
        assert _bind(conn, "skeptic", enabled=False)["selected"] == "alpha"
        with pytest.raises(MissionError):
            workers.bind(conn, "skeptic", identity=_candidate(conn, "skeptic")["identity"],
                         enabled=True, expected_version=1)


@pytest.mark.parametrize("replace", ["replace", "delete", "rename"])
def test_reused_identifier_cannot_inherit_assignment_or_binding(replace: str) -> None:
    with db.get_db_immediate() as conn:
        _bind(conn, "alpha")
        first = workers.assign(conn, "q", "research", pinned="alpha", **_SCOPE)
        workers.install_schema(conn)
        conn.execute("UPDATE agents SET name='New name' WHERE id='alpha'")
        assert workers.recheck(conn, "q") == first
        if replace == "delete":
            conn.execute("DELETE FROM agents WHERE id='alpha'")
        elif replace == "rename":
            conn.execute("UPDATE agents SET id='replacement' WHERE id='alpha'")
        conn.execute("""INSERT OR REPLACE INTO agents(id,name,role,instructions,model_id)
                        VALUES('alpha','New name','quant-researcher','private notes','test-model')""")
        current = _candidate(conn, "alpha")
        assert current["identity"] != first["identity"] and not current["bound"]
        with pytest.raises(MissionError):
            workers.bind(conn, "alpha", identity=first["identity"], enabled=True, expected_version=0)
        _bind(conn, "alpha")
        with pytest.raises(MissionError):
            workers.recheck(conn, "q")
        assert workers.snapshot(conn, "q") == first
        workers.finish(conn, "q")
        assert workers.assign(conn, "next", "research", **_SCOPE)["identity"] == current["identity"]
        with pytest.raises(MissionError):
            workers.assign(conn, "q", "research", **_SCOPE)


@pytest.mark.parametrize("change", ["disable", "model", "revoke", "category", "system", "mode"])
def test_changed_authority_holds_before_effect(change: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with db.get_db_immediate() as conn:
        _bind(conn, "alpha")
        assignment = workers.assign(conn, "r", "research", **_SCOPE)
        if change == "disable":
            conn.execute("UPDATE agents SET enabled=0 WHERE id='alpha'")
            conn.execute("UPDATE agents SET enabled=1 WHERE id='alpha'")
        elif change == "model":
            conn.execute("UPDATE agents SET model_id='alternate' WHERE id='alpha'")
        elif change == "revoke":
            _bind(conn, "alpha", enabled=False)
            _bind(conn, "alpha")
        elif change == "category":
            conn.execute("""INSERT INTO agent_toolset_overrides(agent_id,context,tool_name,enabled)
                            VALUES('alpha','research','category:research',0)""")
        elif change == "system":
            conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES('system_state',?)", (json.dumps({"paused": True}),))
        else:
            monkeypatch.delenv("FORVEN_RESEARCH_PHASE4_SHADOW")
        with pytest.raises(MissionError):
            workers.recheck(conn, "r")
        assert workers.snapshot(conn, "r") == assignment
        workers.finish(conn, "r")
        workers.finish(conn, "r")
        assert workers.snapshot(conn, "r")["ended_at"]
        assert not conn.execute("SELECT 1 FROM agent_model_calls").fetchone()


def test_active_comparison_owns_its_slot_and_requires_the_matching_task() -> None:
    with db.get_db_immediate() as conn:
        scope = _comparison(conn)
        assert not workers.inspect(conn, "comparison")["selected"]
        with pytest.raises(MissionError):
            workers.assign(conn, "c", "comparison", **{**scope, "task_id": scope["task_id"] + 1})
        owner = workers.assign(conn, "c", "comparison", **scope)
        assert owner["agent_id"] == "simulation-agent"
        assert workers.assign(conn, "c", "comparison", **scope) == owner
        with pytest.raises(MissionError):
            workers.assign(conn, "c", "comparison", **{**scope, "evidence_digest": "f" * 64})
        dispatch.claim(conn, scope["task_id"], policy.now())
        conn.execute("UPDATE research_attempts SET status='running' WHERE id=?", (scope["attempt_id"],))
        assert workers.recheck(conn, "c") == owner
        conn.execute("UPDATE agent_tasks SET source='system' WHERE id=?", (scope["task_id"],))
        with pytest.raises(MissionError):
            workers.recheck(conn, "c")


def test_no_worker_no_substitution_no_writes() -> None:
    with db.get_db_immediate() as conn:
        conn.execute("DELETE FROM agents WHERE id='simulation-agent'")
        conn.execute("UPDATE agents SET enabled=0")
        changes = conn.total_changes
        assert workers.inspect(conn, "comparison")["selected"] is None
        assert workers.inspect(conn, "research")["selected"] is None
        with pytest.raises(MissionError):
            workers.assign(conn, "a", "research", **_SCOPE)
        assert conn.total_changes == changes


def test_concurrent_decisions_cannot_overbook_one_worker() -> None:
    ready = Barrier(2)

    def attempt(i: int) -> str:
        ready.wait(timeout=10)
        with db.get_db_immediate() as conn:
            try:
                workers.assign(conn, f"r{i}", "research", **_SCOPE)
            except MissionError:
                return "held"
            return "assigned"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, range(2))) == ["assigned", "held"]
    with db.get_db_immediate() as conn:
        assert conn.execute("SELECT count(*) FROM research_worker_assignments").fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE research_worker_assignments SET identity='substitute'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM research_worker_assignments")
