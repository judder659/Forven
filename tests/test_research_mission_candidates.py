"""An explicit handoff must be atomic with an untouched canonical validation workflow."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from forven import agent_queue, strategy_creation
from forven.db import get_db
from forven.gauntlet import store
from forven.gauntlet.tasks import _prior_research_end
from forven.research_missions import candidate, experiments
from forven.research_missions.models import Blocked
from tests.mission_experiment_candidate import seed_candidate

SID, REF = "S00012", "T00012"
CUTOFF = "2025-01-01T00:00:00+00:00"


def _plan() -> dict:
    return {
        "scope": "selection_only", "source": "local", "market": "BTC/USDT", "timeframe": "4h",
        "cutoff": CUTOFF, "params": experiments._rules()[0],
    }


@pytest.fixture
def registered(forven_db: Path) -> str:
    with get_db() as conn:
        seed_candidate(conn)
        before = conn.total_changes
        identity = candidate.resolve(conn, SID)
        assert candidate.validate(conn, SID, identity, _plan()) == REF
        assert conn.total_changes == before
        assert not conn.execute("SELECT 1 FROM gauntlet_workflows").fetchone()
        return identity


def _accept(conn: sqlite3.Connection, workflow: dict, gate: dict) -> None:
    """Emulate the service receipt. The command tests cover its separate authority checks."""
    assert conn.in_transaction and workflow["strategy_id"] == SID and workflow["status"] == "pending"
    assert gate["ok"] and gate["strategy_id"] == SID and gate["stage"] == "quick_screen"
    assert set(gate) == {"ok", "strategy_id", "stage", "status", "generated_at"}
    task = conn.execute("SELECT id,created_at FROM agent_tasks WHERE display_id=?", (REF,)).fetchone()
    conn.execute(
        """INSERT INTO research_missions
           (id,objective,origin,owner,state,version,market,timeframe,source,rule_digest,
            max_experiments,max_tokens,max_cost_microusd,deadline,created_at,updated_at)
           VALUES ('m','Compare','operator','operator','completed',1,'BTC/USDT','4h','local','rule',1,0,0,?,?,?)""",
        (CUTOFF, CUTOFF, CUTOFF),
    )
    conn.execute(
        """INSERT INTO research_experiments
           (id,mission_id,hypothesis_id,revision,claim,control,minimum_trades,scope_json,scope_digest,state,authored_at)
           VALUES ('e','m','h',1,'claim','control',30,'{}','digest','closed',?)""", (CUTOFF,),
    )
    conn.execute(
        """INSERT INTO research_evidence (id,mission_id,experiment_id,kind,reference,scope_digest,as_of,visibility)
           VALUES ('r','m','e','gate_report',?,'digest',?,'operator')""", (SID, CUTOFF),
    )
    conn.execute(
        """INSERT INTO research_handoffs
           (mission_id,experiment_id,strategy_id,origin_task_id,origin_task_key,origin_task_created_at,
            workflow_id,report_id,accepted_at,preview_trials) VALUES ('m','e',?,?,?,?,?,'r',?,2)""",
        (SID, REF, task["id"], task["created_at"], workflow["id"], CUTOFF),
    )


def _forbid(*args: Any, **kwargs: Any) -> None:
    pytest.fail("unexpected handoff")


@pytest.mark.parametrize("existing", [False, True])
def test_queue_once_and_keep_provenance_after_task_pruning(registered: str, existing: bool) -> None:
    if existing:
        prior = store.create_or_get_workflow(strategy_id=SID)
    assert strategy_creation.discovery_provenance(REF) is None
    result = candidate.submit(SID, on_accept=_accept)
    assert result["enqueued"] and result["promotion"] is None and result["quick_screen"]["pass"] is None
    if existing:
        assert result["workflow_id"] == prior["id"]
    workflow = store.get_latest_workflow_for_strategy(SID)
    assert workflow["id"] == result["workflow_id"]
    with get_db() as conn:
        assert conn.execute("SELECT count(*) FROM gauntlet_workflows").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM gauntlet_events WHERE event_type='research_handoff'").fetchone()[0] == 1
        assert not conn.execute("SELECT 1 FROM backtest_results").fetchone()
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (SID,)).fetchone()[0] == "quick_screen"
        task_id = conn.execute("SELECT id FROM agent_tasks WHERE display_id=?", (REF,)).fetchone()[0]
    expected = {"task_id": task_id, "trials": 0, "preview_trials": 2}
    assert strategy_creation.discovery_provenance(REF) == expected
    with pytest.raises(Blocked):
        candidate.submit(SID, on_accept=_forbid)
    with get_db() as conn:
        conn.execute("DELETE FROM agent_tasks WHERE display_id=?", (REF,))
        conn.execute("DELETE FROM kv WHERE key LIKE 'forven:creation_%'")
    assert _prior_research_end(workflow) == (datetime.fromisoformat(CUTOFF), False)
    assert strategy_creation.discovery_provenance(REF, strategy_id=SID) == expected
    with get_db() as conn:
        reused = conn.execute(
            """INSERT INTO agent_tasks(display_id,agent_id,type,status,created_at)
               VALUES (?,'strategy-developer','develop_candidate','done','2031-01-01')""", (REF,),
        ).lastrowid
        conn.execute("INSERT INTO kv(key,value,updated_at) VALUES (?,?,?)",
                     (f"forven:creation_selection_end:{reused}", json.dumps("2029-01-01T00:00:00Z"), CUTOFF))
    assert _prior_research_end(workflow) == (datetime.fromisoformat(CUTOFF), False)
    assert strategy_creation.discovery_provenance(REF, strategy_id=SID) == expected
    assert strategy_creation.discovery_provenance(REF, strategy_id="S99999") is None
    assert strategy_creation.discovery_provenance(REF) is None
    with get_db() as conn:
        # The independent workflow and its event are gone after a pipeline reset.
        conn.execute("DELETE FROM gauntlet_workflows")
        conn.execute("DELETE FROM strategies")
    assert strategy_creation.discovery_provenance(REF, strategy_id=SID) is None


def test_existing_study_and_preview_trials_survive_exactly_once(registered: str) -> None:
    with get_db() as conn:
        key = conn.execute("SELECT id FROM agent_tasks WHERE display_id=?", (REF,)).fetchone()[0]
        study = {"task_id": key, "version": 1, "mechanism_id": "pullback_activity", "end_exclusive": CUTOFF, "trials": 10}
        conn.executemany("INSERT INTO kv(key,value,updated_at) VALUES (?,?,?)", [
            (f"forven:creation_plan:{key}", json.dumps({"study": study}), CUTOFF),
            (f"forven:creation_trials:v1:{key}", json.dumps({"trial": 5}), CUTOFF),
        ])
    assert strategy_creation.discovery_provenance(REF) == {**study, "preview_trials": 5}
    candidate.submit(SID, on_accept=_accept)
    assert strategy_creation.discovery_provenance(REF) == {**study, "preview_trials": 7}
    with get_db() as conn:
        conn.execute("DELETE FROM agent_tasks WHERE display_id=?", (REF,))
        conn.execute("DELETE FROM kv WHERE key LIKE 'forven:creation_%'")
    assert strategy_creation.discovery_provenance(REF, strategy_id=SID) == {**study, "preview_trials": 7}


def test_missing_history_cannot_restore_an_open_window(registered: str) -> None:
    candidate.submit(SID, on_accept=_accept)
    workflow = store.get_latest_workflow_for_strategy(SID)
    with get_db() as conn:
        conn.execute("DELETE FROM gauntlet_events WHERE event_type='research_handoff'")
    assert _prior_research_end(workflow)[1]
    with pytest.raises(ValueError, match="handoff"):
        strategy_creation.discovery_provenance(REF, strategy_id=SID)


@pytest.mark.parametrize("mutation", [
    "UPDATE strategies SET params='{}'", "UPDATE strategies SET type='macd'",
    "UPDATE strategies SET runtime_type='imported__rule_engine'", "UPDATE strategies SET sandbox_only=1",
    "UPDATE strategies SET timeframe='1h'", "UPDATE strategies SET symbol='BTC/USDC'",
    "UPDATE strategies SET stage='paper'", "UPDATE strategies SET status='archived'",
    "UPDATE strategies SET origin_task_id=NULL", "UPDATE strategies SET origin_agent_id='brain'",
    "UPDATE agent_tasks SET status='running'", "UPDATE agent_tasks SET type='research_comparison'",
    "UPDATE agent_tasks SET strategy_id=NULL", "UPDATE strategies SET hypothesis_id=NULL",
    "UPDATE hypotheses SET deleted_at='2025-10-01'", "DELETE FROM kv WHERE key LIKE 'forven:creation_selection_end:%'",
    """INSERT INTO approvals(approval_type,target_type,target_id,status,created_at,updated_at)
       VALUES ('approve','strategy','S00012','pending','2025-01-01','2025-01-01')""",
])
def test_only_exact_eligible_registration_can_be_bound(registered: str, mutation: str) -> None:
    with get_db() as conn:
        conn.execute(mutation)
        with pytest.raises(Blocked):
            candidate.resolve(conn, SID)


def test_synthetic_scope_different_rule_and_later_cutoff_are_rejected(registered: str) -> None:
    with get_db() as conn:
        for edit in ({"source": "synthetic"}, {"params": experiments._rules()[1]}, {"market": "ETH/USDT"},
                     {"cutoff": "2025-01-01T04:00:00Z"}, {"cutoff": "tomorrow"}):
            with pytest.raises(Blocked):
                candidate.validate(conn, SID, registered, {**_plan(), **edit})
        conn.execute("UPDATE agent_tasks SET created_at='2025-02-01'")
        with pytest.raises(Blocked):
            candidate.validate(conn, SID, registered, _plan())


def test_already_claimed_workflow_not_repurposed(registered: str) -> None:
    workflow = store.create_or_get_workflow(strategy_id=SID)
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_steps SET attempt_count=1 WHERE workflow_id=?", (workflow["id"],))
    with pytest.raises(Blocked):
        candidate.submit(SID, on_accept=_forbid)
    assert store.get_latest_workflow_for_strategy(SID)["id"] == workflow["id"]


def test_candidate_edited_after_gate_read_rolls_back_workflow(registered: str, monkeypatch: pytest.MonkeyPatch) -> None:
    original = store.create_or_get_workflow

    def change(**kwargs: Any) -> dict:
        with get_db() as conn:
            conn.execute("UPDATE strategies SET origin_task_id=NULL WHERE id=?", (SID,))
        return original(**kwargs)

    monkeypatch.setattr(store, "create_or_get_workflow", change)
    with pytest.raises(Blocked):
        candidate.submit(SID, on_accept=_forbid)
    assert store.get_latest_workflow_for_strategy(SID) is None


@pytest.mark.parametrize("insert", [False, True])
def test_missing_or_revoked_operator_receipt_rolls_back_both(registered: str, insert: bool) -> None:
    def decline(conn: sqlite3.Connection, workflow: dict, gate: dict) -> None:
        if insert:
            _accept(conn, workflow, gate)
            raise Blocked("stopped", "Handoff cancelled.")

    with pytest.raises(Blocked):
        candidate.submit(SID, on_accept=decline)
    assert store.get_latest_workflow_for_strategy(SID) is None
    with get_db() as conn:
        assert not conn.execute("SELECT 1 FROM research_handoffs").fetchone()


def test_post_commit_report_loss_keeps_link(registered: str, monkeypatch: pytest.MonkeyPatch) -> None:
    original = agent_queue.strategy_gate_report
    called = []

    def report(sid: str) -> dict:
        if called:
            raise RuntimeError("refresh unavailable")
        called.append(sid)
        return original(sid)

    monkeypatch.setattr(agent_queue, "strategy_gate_report", report)
    with pytest.raises(Blocked, match="recorded workflow") as error:
        candidate.submit(SID, on_accept=_accept)
    assert error.value.code == "handoff_unknown"
    with get_db() as conn:
        row = conn.execute("SELECT strategy_id,workflow_id FROM research_handoffs").fetchone()
        assert row["strategy_id"] == SID and row["workflow_id"] == store.get_latest_workflow_for_strategy(SID)["id"]
    with pytest.raises(Blocked):
        candidate.submit(SID, on_accept=_forbid)
