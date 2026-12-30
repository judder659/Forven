"""One durable attempt, no legacy worker, tool, retry or callback escape."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import threading

import pytest
from fastapi import HTTPException

from forven import agent_claims, brain, db, strategy_creation
from forven.research_missions import dispatch, policy
from forven.system_pause import set_system_mode, set_system_paused

_ARGS = dict(mission_id="1" * 32, experiment_id="2" * 32, attempt_id="3" * 32, dispatch_key="4" * 64)


@pytest.fixture
def profile(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_MISSIONS", "1")
    monkeypatch.setattr("forven.config.get_execution_mode", lambda: "paper")
    db.kv_set("forven:settings", {"research_settings": {"strategy_creation_max_in_flight": 1}})
    with db.get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO agents (id,name,role) VALUES (?, 'Simulation Agent',?)",
            (dispatch.AGENT, dispatch.AGENT),
        )
        now = policy.now()
        conn.execute(
            """INSERT INTO research_missions(id,objective,origin,owner,state,version,market,timeframe,source,
                   rule_digest,max_experiments,max_tokens,max_cost_microusd,deadline,created_at,updated_at)
               VALUES (?, 'A private objective', 'operator', 'operator', 'active', 1,'BTC/USDT','4h','synthetic',
                       'fixture',1,0,0,'2099-01-01T00:00:00+00:00',?,?)""",
            (_ARGS["mission_id"], now, now),
        )
        conn.execute(
            """INSERT INTO research_experiments(id,mission_id,hypothesis_id,revision,claim,control,minimum_trades,
                   scope_json,scope_digest,state,authored_at,plan_json,plan_digest,frozen_at)
               VALUES (?,?,'private',1,'entry filter','remove last',2,'{}','fixture','declared',?,'{}','plan',?)""",
            (_ARGS["experiment_id"], _ARGS["mission_id"], now, now),
        )


def _enqueue(conn: sqlite3.Connection, *, number: int = 1) -> int:
    now = policy.now()
    args = dict(_ARGS)
    if number > 1:
        args.update(attempt_id=f"{number:032x}", dispatch_key=f"{number:064x}")
    task_id = dispatch.enqueue(conn, **args, now=now)
    conn.execute(
        """INSERT INTO research_attempts(id,mission_id,experiment_id,step,attempt_number,dispatch_key,task_id,
               task_display_id,role,status,created_at,updated_at)
           SELECT ?,?,?,'paired',?,?,id,display_id,agent_id,'queued',?,? FROM agent_tasks WHERE id=?""",
        (args["attempt_id"], args["mission_id"], args["experiment_id"], number, args["dispatch_key"], now, now, task_id),
    )
    return task_id


@pytest.fixture
def queued(profile: None) -> dict:
    with db.get_db_immediate() as conn:
        task_id = _enqueue(conn)
        return dict(conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone())


def test_failed_assignment_does_not_consume_capacity_or_attach_to_another_task(
    profile: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(RuntimeError, match="before commit"), db.get_db_immediate() as conn:
        _enqueue(conn)
        raise RuntimeError("before commit")
    assert strategy_creation.creation_task_counts() == {"created_today": 0, "in_flight": 0}
    with db.get_db_immediate() as conn:
        assert not conn.execute("SELECT 1 FROM research_attempts").fetchall()
        assert not conn.execute("SELECT 1 FROM agent_tasks").fetchall()
        other, _ = db.create_task_container(conn, dispatch.AGENT, "manual", "Other", "", {}, source="user")

        def dedup(*, connection: sqlite3.Connection, **kwargs: object) -> int:
            assert connection is conn and kwargs["task_type"] == "research_comparison"
            conn.execute("UPDATE agent_tasks SET status='cancelled' WHERE id=?", (other,))
            return other

        monkeypatch.setattr(brain, "assign_task_direct", dedup)
        with pytest.raises(dispatch.DispatchBlocked) as err:
            _enqueue(conn)
        assert err.value.code == "deduplicated"
        assert conn.execute("SELECT status FROM agent_tasks").fetchone()[0] == "pending"


def test_canonical_task_is_idempotent_and_one_writer_wins(queued: dict) -> None:
    task = queued["id"]
    assert queued["status"] == "mission_pending"
    assert queued["source"] == "user"
    assert json.loads(queued["input_data"]) == {**_ARGS, "origin_mode": "directed_mission"}
    assert "private objective" not in str(queued)
    assert strategy_creation.creation_task_counts() == {"created_today": 0, "in_flight": 1}
    assert db.claim_pending_agent_tasks(dispatch.AGENT) == []
    with db.get_db_immediate() as conn:
        assert dispatch.enqueue(conn, **_ARGS, now=policy.now()) == task
        with pytest.raises(dispatch.DispatchBlocked):
            dispatch.enqueue(conn, **{**_ARGS, "attempt_id": "5" * 32}, now=policy.now())
        assert conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0] == 1
    start = threading.Barrier(2)

    def worker() -> str:
        start.wait(timeout=10)
        try:
            with db.get_db_immediate() as conn:
                dispatch.claim(conn, task, policy.now())
            return "claimed"
        except dispatch.DispatchBlocked as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(worker) for _ in range(2)]
        assert sorted(f.result(timeout=15) for f in results) == ["claimed", "task_state"]
    assert db.recover_stale_running_tasks(stale_minutes=1)["agent_requeued"] == 0
    assert db.recover_dangling_runtime_tasks()["agent_requeued"] == 0
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE research_attempts SET status='running'")
        dispatch.require_active(conn, task)
        dispatch.finish(conn, task, status="mission_pending", now=policy.now())
        conn.execute("UPDATE research_attempts SET status='queued'")
        dispatch.claim(conn, task, policy.now())
        dispatch.finish(conn, task, status="blocked", now=policy.now(), reason="Interrupted")
        with pytest.raises(dispatch.DispatchBlocked):
            dispatch.resume(conn, task)


def test_pause_resume_stop_and_disabled_agent_fence(queued: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    task = queued["id"]
    with db.get_db_immediate() as conn:
        dispatch.finish(conn, task, status="mission_paused", now=policy.now())
        conn.execute("UPDATE research_attempts SET status='paused'")
    assert strategy_creation.creation_task_counts()["in_flight"] == 0
    set_system_paused(True)
    with db.get_db_immediate() as conn, pytest.raises(dispatch.DispatchBlocked, match="stopped"):
        dispatch.resume(conn, task)
    set_system_paused(False)
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agents SET enabled=0 WHERE id=?", (dispatch.AGENT,))
        with pytest.raises(dispatch.DispatchBlocked, match="Enable"):
            dispatch.resume(conn, task)
        conn.execute("UPDATE agents SET enabled=1 WHERE id=?", (dispatch.AGENT,))
        dispatch.resume(conn, task)
        conn.execute("UPDATE research_attempts SET status='queued'")
        dispatch.claim(conn, task, policy.now())
        conn.execute("UPDATE research_attempts SET status='running'")
        monkeypatch.delenv("FORVEN_RESEARCH_MISSIONS")
        with pytest.raises(dispatch.DispatchBlocked, match="paper"):
            dispatch.require_active(conn, task)
        dispatch.finish(conn, task, status="cancelled", now=policy.now())
        with pytest.raises(dispatch.DispatchBlocked):
            dispatch.resume(conn, task)


def test_approval_and_metadata_are_rechecked(queued: dict) -> None:
    with db.get_db_immediate() as conn:
        task = queued["id"]
        conn.execute(
            """INSERT INTO approvals(approval_type,target_type,target_id,created_at,updated_at)
               VALUES ('task_approval','task',?,?,?)""", (queued["display_id"], policy.now(), policy.now()),
        )
        with pytest.raises(dispatch.DispatchBlocked) as err:
            dispatch.claim(conn, task, policy.now())
        assert err.value.code == "approval"
        conn.execute("UPDATE approvals SET status='approved'")
        dispatch.claim(conn, task, policy.now())
        conn.execute("UPDATE research_attempts SET status='running'")
        for key, value in (("source", "system"), ("input_data", "{}"), ("agent_id", "brain"), ("dismissed_at", "x")):
            conn.execute(f"UPDATE agent_tasks SET {key}=? WHERE id=?", (value, task))
            with pytest.raises(dispatch.DispatchBlocked):
                dispatch.require_active(conn, task)
            conn.execute(f"UPDATE agent_tasks SET {key}=? WHERE id=?", (queued[key], task))
        dispatch.require_active(conn, task)


@pytest.mark.parametrize(("change", "code"), [
    ("approval_by_number", "approval"), ("denied_by_display", "approval"), ("manual", "approval"),
    ("tool", "reconciliation"), ("provider", "reconciliation"), ("missing", "task_missing"),
    ("display_id", "task_missing"), ("agent_id", "task_missing"), ("input_data", "task_mismatch"),
    ("source", "task_mismatch"), ("type", "task_mismatch"), ("status", "task_state"),
    ("dismissed_at", "task_state"),
])
def test_an_earlier_attempt_still_controls_its_replacement(queued: dict, change: str, code: str) -> None:
    now = policy.now()
    original = queued["id"]
    mission_id = _ARGS["mission_id"]
    with db.get_db_immediate() as conn:
        dispatch.finish(conn, original, status="blocked", now=now)
        conn.execute("UPDATE research_attempts SET status='interrupted' WHERE task_id=?", (original,))
        replacement = _enqueue(conn, number=2)
        assert replacement != original
        dispatch.check_history(conn, mission_id)
        if code == "approval":
            status = {"approval_by_number": "pending_approval", "denied_by_display": "denied", "manual": "approved"}
            conn.execute(
                """INSERT INTO approvals(approval_type,target_type,target_id,status,decision,created_at,updated_at)
                   VALUES ('task_approval','task',?,?,?,?,?)""",
                (str(original) if change == "approval_by_number" else queued["display_id"], status[change],
                 "completed_by_user" if change == "manual" else None, now, now),
            )
        elif change == "tool":
            conn.execute(
                "INSERT INTO kv(key,value,updated_at) VALUES (?,?,?)",
                (db.agent_checkpoint_key(original), json.dumps({"intent": {"name": "interrupted"}}), now),
            )
        elif change == "provider":
            conn.execute(
                """INSERT INTO agent_call_reservations
                   (id,task_id,agent_id,provider,model_id,requested_at,max_cost_microusd,capped,state,updated_at)
                   VALUES ('uncertain',?,?,'recording','fixture',?,100,1,'held',?)""",
                (original, dispatch.AGENT, now, now),
            )
        elif change == "missing":
            conn.execute("DELETE FROM agent_tasks WHERE id=?", (original,))
        else:
            conn.execute(f"UPDATE agent_tasks SET {change}='changed' WHERE id=?", (original,))
        with pytest.raises(dispatch.DispatchBlocked) as err:
            dispatch.check_history(conn, mission_id)
        assert err.value.code == code
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=?", (replacement,)).fetchone()[0] == "mission_pending"


def test_scheduler_rechecks_shared_slot_after_planning(profile: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The mission commits after both optimistic reads but before final assignment."""
    set_system_mode("auto")

    def take_last_slot(**kwargs: object) -> dict:
        with db.get_db_immediate() as conn:
            _enqueue(conn)
        return {}

    monkeypatch.setattr("forven.gauntlet.portfolio_fit.live_portfolio_coverage_brief", take_last_slot)
    result = strategy_creation.run_creation_cycle()
    assert result == {"status": "skipped", "reason": "creation capacity changed during planning"}
    assert strategy_creation.creation_task_counts() == {"created_today": 0, "in_flight": 1}
    # An unlinked idea still bypasses automatic creation budgets.
    assert strategy_creation.submit_idea(text="Explore near-term funding on BTC/USDT")["ok"]
    assert strategy_creation.creation_task_counts() == {"created_today": 0, "in_flight": 2}


def test_scheduler_wins_last_slot_first(profile: None) -> None:
    set_system_mode("auto")
    assert strategy_creation.run_creation_cycle()["status"] == "queued"
    with db.get_db_immediate() as conn, pytest.raises(dispatch.DispatchBlocked) as err:
        _enqueue(conn)
    assert err.value.code == "capacity"
    assert strategy_creation.creation_task_counts() == {"created_today": 1, "in_flight": 1}


def test_two_different_owners_contend_for_the_last_slot(
    profile: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.mission_helpers import act, create

    set_system_mode("auto")
    mission = create()
    start = threading.Barrier(2)

    def after_planning(**kwargs: object) -> dict:
        start.wait(timeout=10)
        return {}

    monkeypatch.setattr("forven.gauntlet.portfolio_fit.live_portfolio_coverage_brief", after_planning)
    with ThreadPoolExecutor(max_workers=1) as pool:
        automatic = pool.submit(strategy_creation.run_creation_cycle)
        start.wait(timeout=10)
        manual = act(mission, "start")
        result = automatic.result(timeout=15)
    assert (manual["state"], result["status"]) in {("active", "skipped"), ("blocked", "queued")}
    assert strategy_creation.creation_task_counts() == {
        "created_today": int(result["status"] == "queued"), "in_flight": 1,
    }
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0] == 1


def test_a_damaged_task_does_not_free_a_live_slot_or_leak_a_closed_one(queued: dict) -> None:
    from forven.research_missions import worker

    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agent_tasks SET input_data='{}',status='pending' WHERE id=?", (queued["id"],))
    assert strategy_creation.creation_task_counts()["in_flight"] == 1
    assert worker.process_one()
    assert strategy_creation.creation_task_counts()["in_flight"] == 0
    assert not db.claim_pending_agent_tasks(dispatch.AGENT)
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM research_attempts").fetchone()[0] == "blocked"
        assert conn.execute("SELECT COUNT(*) FROM agent_call_reservations").fetchone()[0] == 0


def test_no_direct_provider_route_or_generic_assignment_for_a_comparison(queued: dict) -> None:
    from forven import agent_billing

    for provider in ("openai", "lmstudio", "openrouter", "claude-code"):
        with pytest.raises(agent_claims.ClaimLost):
            agent_billing.reserve_call(provider, "fixture", task_id=queued["id"], agent_id=dispatch.AGENT, token="")
    with pytest.raises(agent_billing.BillingHold, match="authorized mission"):
        agent_billing.reserve_call("local_fixture", "fixture", task_id=queued["id"], agent_id=dispatch.AGENT, token="")
    with pytest.raises(ValueError, match="Missions"):
        brain.assign_task(dispatch.AGENT, " Research_Comparison ", "Bypass", "")
    with pytest.raises(ValueError, match="Missions"):
        brain.assign_task(dispatch.AGENT, dispatch.TASK_TYPE, "Bypass", "", require_approval=True)
    with db.get_db_immediate() as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_call_reservations").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0] == 1


def test_generic_dispatch_rejects_linked_task_even_with_changed_type_and_status(queued: dict) -> None:
    from forven import task_progress
    from forven.agents import runner
    from forven.agents.execution_state import resume_checkpoint

    task = queued["id"]
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agent_tasks SET type='manual',status='pending' WHERE id=?", (task,))
        with pytest.raises(ValueError, match="handed"):
            db.handoff_task(conn, task, dispatch.AGENT, "brain")
        with pytest.raises(agent_claims.ClaimLost):
            agent_claims.require_claim(conn, task, dispatch=True)
    assert db.claim_pending_agent_tasks(dispatch.AGENT) == []
    result = asyncio.run(runner.run_agent_task({"id": dispatch.AGENT}, {**queued, "type": "manual", "status": "pending"}))
    assert result["stale_claim"] is True
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agent_tasks SET status='interrupted' WHERE id=?", (task,))
    assert not task_progress.resume_task(task)
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agent_tasks SET status='blocked' WHERE id=?", (task,))
    with pytest.raises(HTTPException) as exc:
        resume_checkpoint(task)
    assert exc.value.status_code == 409 and "Missions" in str(exc.value.detail)
    with pytest.raises(agent_claims.ClaimLost):
        runner._requeue_agent_task(task, dispatch.AGENT, "fixture", "retry")


def test_completed_comparison_never_creates_an_implicit_review(queued: dict) -> None:
    from forven.agents import runner

    task = queued["id"]
    with db.get_db_immediate() as conn:
        dispatch.claim(conn, task, policy.now())
        conn.execute("UPDATE research_attempts SET status='running'")
        with pytest.raises(dispatch.DispatchBlocked, match="Verify the paired"):
            dispatch.finish(conn, task, status="done", now=policy.now())
        dispatch.finish(conn, task, status="done", now=policy.now(), output={
            "mission_id": _ARGS["mission_id"], "experiment_id": _ARGS["experiment_id"], "verified": True,
        })
        conn.execute("UPDATE research_attempts SET status='completed'")
        dispatch.check_history(conn, _ARGS["mission_id"])
        assert not runner._maybe_queue_brain_callback(conn, dispatch.AGENT, queued, None)
        assert agent_claims.completed_callback_task(conn, (task, dispatch.AGENT)) is None
        brain.mark_agent_tasks_reviewed([task], connection=conn)
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=?", (task,)).fetchone()[0] == "done"
        conn.execute("UPDATE agent_tasks SET output_data='{}' WHERE id=?", (task,))
        with pytest.raises(dispatch.DispatchBlocked, match="Verify the paired"):
            dispatch.check_history(conn, _ARGS["mission_id"])
    assert not brain._get_completed_agent_tasks()


def test_stale_generic_approval_can_neither_dispatch_nor_complete_a_comparison(queued: dict) -> None:
    from forven.control_plane import approvals
    from forven.control_plane.models import ApprovalDecisionBody

    with db.get_db_immediate() as conn:
        dispatch.finish(conn, queued["id"], status="blocked", now=policy.now(), reason="Check evidence")
    request = db.insert_approval("task_approval", payload={"task_id": queued["id"]})
    for action in (approvals.post_approve_approval, approvals.post_user_complete_approval):
        with pytest.raises(HTTPException) as exc:
            action(request, ApprovalDecisionBody())
        assert exc.value.status_code == 409 and "Missions" in exc.value.detail
        assert db.get_approval(request)["status"] == "pending_approval"
    approvals.post_deny_approval(request, ApprovalDecisionBody())
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=?", (queued["id"],)).fetchone()[0] == "blocked"
        assert not conn.execute("SELECT 1 FROM tasks WHERE type='brain_invoke'").fetchone()


def test_direct_tools_registration_and_candidate_queue_denied(queued: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import agent_queue
    from forven.agents import tool_registry, tools_backtesting
    from forven.agents.context import reset_tool_context, set_tool_context
    from forven.strategies import candidate_checks

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("A generic tool or candidate workflow ran for a mission task")

    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", forbidden)
    monkeypatch.setattr("forven.strategies.optimizer.optimize_strategy", forbidden)
    monkeypatch.setattr(agent_queue, "strategy_gate_report", forbidden)
    ref = queued["display_id"]
    tokens = set_tool_context(dispatch.AGENT, ref, tools_context="research")
    try:
        with pytest.raises(ValueError, match="Missions"):
            strategy_creation.require_declared_idea(ref)
        assert "Missions" in asyncio.run(tool_registry.execute_tool("run_backtest", {}))
        assert "Missions" in tools_backtesting._tool_optimize_strategy({"strategy_id": "S00100"})
        payload = {"asset": "BTC/USDT", "strategy_type": "rule_engine", "params": {}}
        assert "Missions" in tools_backtesting._tool_run_backtest(payload)
        assert "Missions" in tools_backtesting._tool_register_strategy({"code": "pass", "type_name": "fixture"})
        assert "Missions" in str(candidate_checks.validate_agent_registration(dispatch.AGENT, ref))
        assert "Missions" in str(strategy_creation.declared_registration_error(ref, None))
        assert agent_queue.enqueue_candidate("S00100")["ok"] is False
        with db.get_db_immediate() as conn, pytest.raises(ValueError, match="Missions"):
            db.create_strategy_container(conn, "fixture", "rule_engine", "BTC/USDT", "4h", {}, origin_task_id=ref)
    finally:
        reset_tool_context(tokens)


def test_reset_preserves_active_receipts_and_never_reuses_a_retired_task_reference(queued: dict) -> None:
    keep = [key for key in db.FACTORY_RESET_CATEGORIES if key not in {"agent_task_history", "pipeline_data"}]
    with pytest.raises(db.FactoryResetBlocked, match="directed missions"):
        db.factory_reset(keep)
    with db.get_db_immediate() as conn:
        dispatch.finish(conn, queued["id"], status="cancelled", now=policy.now())
        conn.execute("UPDATE research_missions SET state='cancelled'")
        conn.execute("UPDATE research_attempts SET status='cancelled'")
    db.factory_reset(keep)
    with db.get_db_immediate() as conn:
        task, display = db.create_task_container(conn, dispatch.AGENT, "manual", "Other", "", {}, source="user")
        assert queued["display_id"] != display and task != queued["id"]
        assert not db.agent_task_is_mission(conn, display)
        assert db.agent_task_is_mission(conn, queued["display_id"])
