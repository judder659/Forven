"""The assistant may run only actions the operator was offered and approved."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from forven import assistant_db as adb
from forven import assistant_session as session
from forven.agents.tools_brain import _tool_promote_strategy
from tests.test_assistant_session import _collect


def _propose(thread: str, target: str = "paper", **extra: object) -> str:
    params = {"strategy_id": "S1", "new_status": target, **extra}
    tool = "promote_strategy"
    summary = session._summarize_action(tool, params)
    return adb.append_message(
        thread, role="action", content=summary, status="pending",
        tool_call={"name": tool, "input": params, "summary": summary},
    )["id"]


@pytest.mark.parametrize("enabled,tool,arguments", [
    (False, "assistant_create_strategy", {"name": "should not run"}),
    (False, "assistant_enqueue_candidate", {"strategy_id": "S1"}),
    (False, "promote_strategy", {"strategy_id": "S1", "new_status": "paper"}),
    (True, "create_strategy", {"name": "unlisted tool"}),
    (True, "promote_strategy", {"strategy_id": "S1", "new_status": "live_graduated"}),
    (True, "promote_strategy", {"strategy_id": "S1", "new_status": "archived", "target_stage": "paper"}),
])
def test_dispatch_enforces_the_tools_offered_in_this_chat(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool, tool: str, arguments: dict,
) -> None:
    thread_id = adb.create_or_get_active_thread("global")["id"]
    calls = []

    async def stream(messages: list, system: str, tools: list) -> Any:
        calls.append(messages)
        proposed = [{"name": tool, "id": "proposal", "input": arguments}] if len(calls) == 1 else []
        yield ("final", {"tool_calls": proposed, "content": "Done" if not proposed else ""})

    monkeypatch.setattr(session, "_invoke_llm_stream", stream)
    monkeypatch.setattr(session, "execute_tool", lambda *args: pytest.fail("unexpected execution"))
    events = _collect(thread_id, user_text="Check this", allow_actions=enabled)
    assert events[-1]["type"] == "done"
    assert not any(event["type"] == "action_proposed" for event in events)
    refusal = next(event["output"] for event in events if event["type"] == "tool_result")
    assert refusal.startswith(("Permission denied", "Error:"))
    assert all(msg["role"] != "action" for msg in adb.list_messages(thread_id))


def test_blocked_promotion_keeps_the_requested_stage_and_failure(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread_id = adb.create_or_get_active_thread("global")["id"]
    action = _propose(thread_id)
    assert adb.get_message(action)["content"] == "Promote strategy S1 to paper"
    monkeypatch.setattr("forven.brain.promote_strategy", lambda sid, target: (False, "Missing evidence"))
    result = asyncio.run(session.confirm_action(thread_id, action, approve=True))
    assert not result["ok"] and result["status"] == "failed"
    assert "Missing evidence" in result["output"]
    assert adb.get_message(action)["status"] == "failed"


def test_unsupported_saved_live_or_conflicting_promotions_never_run(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread_id = adb.create_or_get_active_thread("global")["id"]
    monkeypatch.setattr(session, "execute_tool", lambda *args: pytest.fail("unexpected execution"))
    for action in (_propose(thread_id, "live_graduated"), _propose(thread_id, "archived", target_stage="paper")):
        result = asyncio.run(session.confirm_action(thread_id, action, approve=True))
        assert not result["ok"] and result["status"] == "failed"
        assert "operator" in result["output"] or "Conflicting" in result["output"]


def test_one_pending_action_cannot_run_twice(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    thread_id = adb.create_or_get_active_thread("global")["id"]
    action = _propose(thread_id)
    attempts = []

    async def execute(name: str, params: dict) -> str:
        attempts.append((name, params))
        await asyncio.sleep(0)
        return "Strategy S1 promoted to paper"

    async def concurrent_decisions() -> list[dict]:
        return await asyncio.gather(*(session.confirm_action(thread_id, action, approve=True) for _ in range(3)))

    monkeypatch.setattr(session, "execute_tool", execute)
    results = asyncio.run(concurrent_decisions())
    assert len(attempts) == 1 and sum(r["ok"] for r in results) == 1
    assert adb.get_message(action)["status"] == "executed"
    assert not asyncio.run(session.confirm_action(thread_id, action, approve=False))["ok"]


def test_archive_invalidates_pending_promotions(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    thread_id = adb.create_or_get_active_thread("global")["id"]
    action = _propose(thread_id)
    adb.archive_thread(thread_id)
    monkeypatch.setattr(session, "execute_tool", lambda *args: pytest.fail("unexpected execution"))
    outcome = asyncio.run(session.confirm_action(thread_id, action, approve=True))
    assert not outcome["ok"] and "archived" in outcome["message"]


def test_concurrent_messages_have_one_sequence_and_one_action_claim(forven_db: Path) -> None:
    thread = adb.create_or_get_active_thread("global")["id"]
    proposal = _propose(thread)
    with ThreadPoolExecutor(max_workers=4) as pool:
        decisions = list(pool.map(lambda i: adb.claim_pending_action(thread, proposal, approve=i % 2 == 0), range(8)))
        rows = list(pool.map(lambda i: adb.append_message(thread, role="user", content=str(i)), range(12)))
    assert sum(decisions) == 1
    assert sorted(msg["seq"] for msg in rows) == list(range(2, 14))


def test_confirmed_legacy_paper_target_and_other_tool_results(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("forven.brain.promote_strategy", lambda sid, target: (target == "paper", "Recorded"))
    text = _tool_promote_strategy({"strategy_id": "S1", "target_stage": "paper"})
    assert session._confirmation_succeeded("promote_strategy", text)
    assert session._confirmation_succeeded("assign_agent_task", "Task assigned to risk-manager: review")
    assert not session._confirmation_succeeded("assign_agent_task", "Task NOT dispatched: already pending")
    register = "assistant_register_strategy_file"
    assert session._confirmation_succeeded(register, '{"strategy_id": "S1", "stage": "quick_screen"}')
    for error in ("Could not register strategy file", '{"ok":false}', '{"strategy_id":"S1","stage":"archived"}'):
        assert not session._confirmation_succeeded(register, error)
