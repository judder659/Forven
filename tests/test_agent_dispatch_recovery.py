"""Exercise stops and restarts beyond the first queue claim with recording adapters."""

from __future__ import annotations

import asyncio
import hashlib
import json

from fastapi import HTTPException
import httpx
import pytest

from forven import agent_billing, db, runtime_worker, system_pause, workspace
from forven.agent_context import BudgetNotReserved, Claim, current_claim
from forven.agents import manager, runner
from forven.agents.execution_state import load_execution, resume_checkpoint
from tests.test_agent_dispatch_safety import (
    DEV, ENTRY, EXTRACT, USAGE, Transport, _cycle, _developer, _drain, _entries, _row, _write,
    transport as transport,
)


@pytest.mark.parametrize("gateway", [False, True])
def test_switch_to_manual_after_claim_pauses_unstarted_work_and_keeps_operator_requests(
    transport: Transport, monkeypatch: pytest.MonkeyPatch, gateway: bool,
) -> None:
    first, second = _cycle(), _cycle()
    # The two rows have already been claimed as a batch when the first
    # provider responds. Even a new tool requested by that response must wait.
    transport.turns = [[("write_file", ENTRY)]]
    transport.on_turn = lambda: system_pause.set_system_mode("manual")
    _drain(gateway, monkeypatch)
    assert not (workspace.WORKSPACE_DIR / ENTRY["path"]).exists()
    assert len(transport.requests) == 1
    assert _row("SELECT task_id,state FROM agent_call_reservations") == {"task_id": -first, "state": "settled"}
    for task in (first, second):
        assert _row("SELECT status,claimed_at FROM tasks WHERE id=?", task) == {
            "status": "paused_manual", "claimed_at": None,
        }
    transport.on_turn = None
    operator = _cycle(source="user_action")
    _drain(not gateway, monkeypatch)
    assert _row("SELECT status FROM tasks WHERE id=?", operator)["status"] == "done"
    assert _row("SELECT COUNT(*) AS n FROM tasks WHERE status='paused_manual'")["n"] == 2
    system_pause.set_system_mode("auto")
    _drain(gateway, monkeypatch)
    assert _row("SELECT COUNT(*) AS n FROM tasks WHERE status='done'")["n"] == 3


def test_agent_dispatch_rechecks_persisted_source_after_claim(transport: Transport) -> None:
    _write("INSERT INTO agent_tasks(agent_id,type,title,status,source) VALUES(?,'analysis','Read','pending','system')", DEV)
    task, = db.claim_pending_agent_tasks(DEV)
    agent = _row("SELECT * FROM agents WHERE id=?", DEV)
    system_pause.set_system_mode("manual")
    asyncio.run(runner.run_agent_task(agent, {**task, "source": "user"}))
    assert not transport.requests
    assert _row("SELECT status,started_at FROM agent_tasks WHERE id=?", task["id"]) == {
        "status": "paused_manual", "started_at": None,
    }
    operator, requested = _developer()
    asyncio.run(runner.run_agent_task(operator, requested))
    assert _row("SELECT status FROM agent_tasks WHERE id=?", requested["id"])["status"] == "done"
    system_pause.set_system_mode("semi_auto")
    resumed, = db.claim_pending_agent_tasks(DEV)
    asyncio.run(runner.run_agent_task(agent, resumed))
    assert _row("SELECT status FROM agent_tasks WHERE id=?", task["id"])["status"] == "done"


@pytest.mark.parametrize("alias", ["notes/./check.md", "notes//check.md"])
def test_retry_uses_the_workspace_destination_not_the_provider_path_spelling(
    transport: Transport, monkeypatch: pytest.MonkeyPatch, alias: str,
) -> None:
    task = _cycle()
    first = [("write_file", ENTRY)]
    retry = [("write_file", {**ENTRY, "path": alias, "append": True})]
    transport.turns = [first, httpx.ConnectError("offline"), retry, [], retry, []]
    _drain(False, monkeypatch)
    assert _row("SELECT status FROM tasks WHERE id=?", task)["status"] == "pending"
    assert _entries() == [ENTRY["content"]] * 2
    _write("UPDATE tasks SET retry_at=NULL WHERE id=?", task)
    _drain(True, monkeypatch)
    assert _entries() == [ENTRY["content"]] * 2
    assert _row("SELECT status FROM tasks WHERE id=?", task)["status"] == "done"
    assert _cycle() != task
    _drain(False, monkeypatch)
    assert _entries() == [ENTRY["content"] * 2] * 2


@pytest.mark.parametrize("format", ["openai", "anthropic"])
def test_legacy_path_receipt_matches_only_the_verified_content(transport: Transport, format: str) -> None:
    agent, task = _developer()
    old = {**ENTRY, "path": "notes/./check.md", "append": True}
    encoded = json.dumps(["write_file", old], sort_keys=True, separators=(",", ":"))
    key = hashlib.sha256(encoded.encode()).hexdigest()
    receipt = {"name": "write_file", "key": key, "claim": "previous", "result": "confirmed"}
    if format == "openai":
        turn = {"tool_calls": [{"function": {"name": "write_file", "arguments": json.dumps(old)}}]}
    else:
        turn = {"content": [{"type": "tool_use", "name": "write_file", "input": old}]}
    saved = {"effects": {key: receipt}, "messages": [{"role": "assistant", **turn}]}
    db.kv_set(db.agent_checkpoint_key(task["id"]), saved)
    state = load_execution(task["id"], agent["id"])
    token = current_claim.set(Claim(task["id"], agent["id"], task["started_at"]))
    try:
        assert state.begin_effect("write_file", ENTRY) == "confirmed"
        assert state.checkpoint == saved
        assert state.begin_effect("write_file", {**ENTRY, "content": "More"}) is None
        assert state.checkpoint["effects"] == saved["effects"]
    finally:
        current_claim.reset(token)


@pytest.mark.parametrize("rejected", ["./notes/check.md", "notes/check.md/"])
def test_refused_spelling_cannot_suppress_a_valid_retry(
    transport: Transport, monkeypatch: pytest.MonkeyPatch, rejected: str,
) -> None:
    task = _cycle()
    transport.turns = [
        [("write_file", {**ENTRY, "path": rejected})], httpx.ConnectError("offline"), [("write_file", ENTRY)], [],
    ]
    _drain(False, monkeypatch)
    assert _row("SELECT status FROM tasks WHERE id=?", task)["status"] == "pending"
    assert not (workspace.WORKSPACE_DIR / ENTRY["path"]).exists()
    _write("UPDATE tasks SET retry_at=NULL WHERE id=?", task)
    _drain(True, monkeypatch)
    assert _row("SELECT status FROM tasks WHERE id=?", task)["status"] == "done"
    assert _entries() == [ENTRY["content"]] * 2


def test_old_explicit_intent_prevents_dispatch_even_without_inflight(transport: Transport) -> None:
    agent, task = _developer()
    key = db.agent_checkpoint_key(task["id"])
    saved = {"intent": {"name": EXTRACT, "claim": "previous"}, "messages": [{"role": "user", "content": "Resume"}]}
    db.kv_set(key, saved)
    asyncio.run(runner.run_agent_task(agent, task))
    assert not transport.requests
    with pytest.raises(HTTPException, match="No safe checkpoint"):
        resume_checkpoint(task["id"])
    assert db.kv_get(key) == saved


def test_nested_budget_refusal_preserves_prior_effect_and_skips_later_tools(transport: Transport) -> None:
    db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": 0.000001})
    agent, task = _developer()
    write = ("write_file", ENTRY)
    extract = (EXTRACT, {"hypothesis_id": "idea"})
    transport.turns = [[write, extract, ("write_file", {**ENTRY, "content": "premature"})]]
    held = asyncio.run(runner.run_agent_task(agent, task))
    assert held["completion_state"] == "incomplete" and "budget" in held["reason"].lower()
    assert not transport.nested and _entries() == [ENTRY["content"]] * 2
    saved = load_execution(task["id"], DEV).checkpoint
    assert not saved["inflight"] and not saved["intent"] and len(saved["effects"]) == 1
    assert "No model request" in saved["messages"][-2]["content"]
    assert "Not attempted" in saved["messages"][-1]["content"]
    db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": 1})
    assert resume_checkpoint(task["id"])["ok"]
    resumed, = db.claim_pending_agent_tasks(DEV)
    transport.turns = [[write, extract], []]
    asyncio.run(runner.run_agent_task(agent, resumed))
    assert len(transport.nested) == 1 and _entries() == [ENTRY["content"]] * 2
    assert _row("SELECT status FROM agent_tasks WHERE id=?", task["id"])["status"] == "done"
    assert _row("SELECT COUNT(*) AS n FROM agent_model_calls WHERE provider='openai'")["n"] == 1


def test_settling_usage_cannot_clear_a_tool_with_an_unknown_outcome(transport: Transport) -> None:
    agent, task = _developer()
    transport.nested_usage = {}
    transport.turns = [[(EXTRACT, {"hypothesis_id": "idea"})]]
    asyncio.run(runner.run_agent_task(agent, task))
    assert len(transport.nested) == 1
    attempt = _row("SELECT id FROM agent_call_reservations WHERE state='held'")
    agent_billing.settle_call(attempt["id"], USAGE)
    saved = load_execution(task["id"], DEV).checkpoint
    assert saved["intent"]["name"] == EXTRACT
    with pytest.raises(HTTPException, match="No safe checkpoint"):
        resume_checkpoint(task["id"])
    assert load_execution(task["id"], DEV).checkpoint == saved


def test_refusal_after_dispatch_cannot_retire_the_intent(transport: Transport) -> None:
    def too_late() -> None:
        raise BudgetNotReserved("Already in the recording transport")

    agent, task = _developer()
    transport.on_nested = too_late
    transport.turns = [[(EXTRACT, {"hypothesis_id": "idea"})]]
    asyncio.run(runner.run_agent_task(agent, task))
    assert len(transport.nested) == 1
    assert load_execution(task["id"], DEV).checkpoint["intent"]["name"] == EXTRACT
    with pytest.raises(HTTPException, match="No safe checkpoint"):
        resume_checkpoint(task["id"])


def _callback(source: str) -> tuple[int, int, int]:
    _write("INSERT INTO agents(id,name,role,enabled,created_at) VALUES('writer','Writer','research',1,datetime('now'))")
    _write("INSERT INTO agent_tasks(agent_id,type,title,status,source) VALUES('writer','analysis','Review','done','system')")
    completed = _row("SELECT * FROM agent_tasks WHERE agent_id='writer'")
    with db.get_db() as conn:
        if source == "agent_callback":
            assert runner._maybe_queue_brain_callback(conn, "writer", completed, None)
        else:
            db.create_pending_task(conn, "brain_invoke", {
                "source": source, "agent_task_id": completed["id"], "agent_id": "writer",
                "message": "Review this task.",
            }, source="user")
    callback = _row("SELECT id FROM tasks WHERE type='brain_invoke'")["id"]
    _write("INSERT INTO agent_tasks(agent_id,type,title,status,source) VALUES(?,'analysis','Other','done','user')", DEV)
    other = _row("SELECT id FROM agent_tasks WHERE agent_id=?", DEV)["id"]
    return callback, completed["id"], other


@pytest.mark.parametrize("gateway", [False, True])
@pytest.mark.parametrize("source", ["agent_callback", "user_action"])
@pytest.mark.parametrize("change", ["current", "deleted", "reassigned_during_reply"])
def test_explicit_callback_stays_with_the_original_completed_task(
    transport: Transport, monkeypatch: pytest.MonkeyPatch, gateway: bool, source: str, change: str,
) -> None:
    if source == "user_action":
        system_pause.set_system_mode("manual")
    callback, completed, other = _callback(source)
    if change == "deleted":
        manager.delete_agent("writer")
    elif change == "reassigned_during_reply":
        transport.on_turn = lambda: _write("UPDATE agent_tasks SET agent_id=? WHERE id=?", DEV, completed)
        transport.turns = [[("write_file", ENTRY)]]
    _drain(gateway, monkeypatch)
    assert _row("SELECT status FROM agent_tasks WHERE id=?", other)["status"] == "done"
    assert not (workspace.WORKSPACE_DIR / ENTRY["path"]).exists()
    status = _row("SELECT status FROM tasks WHERE id=?", callback)["status"]
    if change == "current":
        assert status == "done" and transport.requests
        assert _row("SELECT status FROM agent_tasks WHERE id=?", completed)["status"] == "reviewed"
        assert "Other" not in transport.requests[0]["messages"][0]["content"]
    else:
        assert status == "cancelled"
        assert len(transport.requests) == int(change == "reassigned_during_reply")


def test_callback_timeout_cannot_review_a_replacement_task(
    transport: Transport, monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback, completed, other = _callback("agent_callback")

    async def timeout(task: dict) -> None:
        _write("UPDATE agent_tasks SET agent_id=? WHERE id=?", DEV, completed)
        raise asyncio.TimeoutError()

    monkeypatch.setattr(runtime_worker, "_run_brain_task", timeout)
    _drain(False, monkeypatch)
    row = _row("SELECT status,result FROM tasks WHERE id=?", callback)
    assert row["status"] == "cancelled" and json.loads(row["result"])["reviewed_agent_task_ids"] == []
    for task_id in (completed, other):
        assert _row("SELECT status FROM agent_tasks WHERE id=?", task_id)["status"] == "done"
    assert not transport.requests


@pytest.mark.parametrize("gateway", [False, True])
def test_operator_can_review_completed_work_after_disabling_its_author(
    transport: Transport, monkeypatch: pytest.MonkeyPatch, gateway: bool,
) -> None:
    system_pause.set_system_mode("manual")
    callback, completed, other = _callback("user_action")
    _write("UPDATE agents SET enabled=0 WHERE id='writer'")
    _drain(gateway, monkeypatch)
    assert transport.requests
    assert _row("SELECT status FROM tasks WHERE id=?", callback)["status"] == "done"
    assert _row("SELECT status FROM agent_tasks WHERE id=?", completed)["status"] == "reviewed"
    assert _row("SELECT status FROM agent_tasks WHERE id=?", other)["status"] == "done"
    assert _row("SELECT enabled FROM agents WHERE id='writer'")["enabled"] == 0
    assert _row("SELECT count(*) AS n FROM agent_call_reservations WHERE agent_id!='brain'")["n"] == 0


@pytest.mark.parametrize("identity", ["id", "title", "missing_owner", "message_only", "ambiguous"])
def test_legacy_callback_never_falls_back_to_someone_elses_work(
    transport: Transport, monkeypatch: pytest.MonkeyPatch, identity: str,
) -> None:
    callback, completed, other = _callback("agent_callback")
    _write("UPDATE agent_tasks SET title='Review' WHERE id=?", other)
    payload = {"source": "agent_callback", "task_title": "Review"}
    if identity == "id":
        payload["task_id"] = completed
    elif identity == "message_only":
        payload = {"source": "agent_callback", "message": "Agent writer just completed task 'Review'."}
    elif identity != "ambiguous":
        payload["agent_id"] = "writer"
    if identity in {"missing_owner", "message_only"}:
        manager.delete_agent("writer")
    _write("UPDATE tasks SET payload=? WHERE id=?", json.dumps(payload), callback)
    _drain(False, monkeypatch)
    row = _row("SELECT status,payload FROM tasks WHERE id=?", callback)
    assert _row("SELECT status FROM agent_tasks WHERE id=?", other)["status"] == "done"
    if identity in {"id", "title"}:
        assert row["status"] == "done" and transport.requests
        assert json.loads(row["payload"])["agent_id"] == "writer"
        assert json.loads(row["payload"])["agent_task_id"] == completed
        assert _row("SELECT status FROM agent_tasks WHERE id=?", completed)["status"] == "reviewed"
    else:
        assert row["status"] == "cancelled" and not transport.requests
        assert json.loads(row["payload"]) == payload


@pytest.mark.parametrize("reference", ["numeric", "display", "deleted", "malformed"])
def test_legacy_manual_completion_requires_the_exact_completed_task(
    transport: Transport, monkeypatch: pytest.MonkeyPatch, reference: str,
) -> None:
    system_pause.set_system_mode("manual")
    callback, completed, other = _callback("user_action")
    _write("UPDATE agent_tasks SET title='Review',display_id=?,output_data=? WHERE id=?",
           f"T{completed:05d}", json.dumps({"completed_by": "user"}), completed)
    _write("UPDATE agent_tasks SET title='Review' WHERE id=?", other)
    identity = str(completed) if reference == "numeric" else f"T{completed:05d}"
    if reference == "deleted":
        manager.delete_agent("writer")
    elif reference == "malformed":
        identity = "unknown"
    payload = {
        "source": "user_action",
        "message": f"The user (operator) just completed task 'Review' ({identity}) manually. Note from user: Done.",
    }
    _write("UPDATE tasks SET payload=? WHERE id=?", json.dumps(payload), callback)
    _drain(True, monkeypatch)
    row = _row("SELECT status,payload FROM tasks WHERE id=?", callback)
    assert _row("SELECT status FROM agent_tasks WHERE id=?", other)["status"] == "done"
    if reference in {"numeric", "display"}:
        assert row["status"] == "done" and transport.requests
        assert json.loads(row["payload"])["agent_task_id"] == completed
        assert _row("SELECT status FROM agent_tasks WHERE id=?", completed)["status"] == "reviewed"
    else:
        assert row["status"] == "cancelled" and not transport.requests
