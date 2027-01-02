"""Daily agent billing and rolling research yield on a disposable profile."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from forven import billing_guard
from forven.agent_billing import BillingHold, Call, provider_attempt, reserve_call, settle_call
from forven.agents.execution_state import current_execution, load_execution, record_response, resume_checkpoint, task_usage
from forven.api_domains.agents_fleet import build_fleet, build_spend, build_yield, recent_runs
from forven.api_domains.tasks import get_task_container_audit, get_task_containers
from forven.db import get_db, kv_set

UTC = timezone.utc


def _cap(amount: float) -> None:
    kv_set("forven:settings", {"agent_daily_cost_cap_usd": amount})


def test_unreadable_ledger_and_disabled_limit(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable() -> None:
        raise RuntimeError("synthetic read failure")

    monkeypatch.setattr(billing_guard, "get_db", unavailable)
    _cap(0)
    assert billing_guard.check_daily_cost_cap() == (True, "no cap configured")
    _cap(1)
    allowed, reason = billing_guard.check_daily_cost_cap()
    assert not allowed
    assert "unavailable" in reason.lower()
    assert "synthetic" not in reason


def test_unpriced_task_is_visible_and_guard_matches(forven_db: Path) -> None:
    task_id = 425
    token = current_execution.set(load_execution(task_id, "strategy-developer"))
    try:
        record_response("unknown", "novel", {"input_tokens": 10_000, "output_tokens": 1_000})
    finally:
        current_execution.reset(token)
    usage = task_usage(task_id)
    assert usage and usage["cost_usd"] == pytest.approx(0.07)
    assert usage["cost_status"] == "estimated"
    assert usage["estimated_cost_usd"] == pytest.approx(0.07)
    report = build_yield(1)
    assert report["spend"]["strategy-developer"] == pytest.approx(0.07)
    assert report["spend_details"]["strategy-developer"]["estimated_cost_usd"] == pytest.approx(0.07)
    assert billing_guard.get_unpriced_spend_today() == pytest.approx(0.07)
    _cap(0.05)
    assert not billing_guard.check_daily_cost_cap()[0]


def test_rolling_window_and_day_only_residual(forven_db: Path) -> None:
    now = datetime(2026, 9, 2, 1, tzinfo=UTC)
    with get_db() as conn:
        for i, (hours, dollars) in enumerate(((-25, 10), (-24, 1), (-6, 2), (1, 50))):
            stamp = (now + timedelta(hours=hours)).isoformat()
            conn.execute(
                "INSERT INTO agent_model_calls VALUES (?, ?, 'researcher', 'openai', 'gpt-4o', 50, 50, ?, ?, ?)",
                (f"c{i}", i+1, dollars, dollars, stamp),
            )
            conn.execute(
                "INSERT INTO strategies(id,name,origin_agent_id,created_at) VALUES(?,?,'researcher',?)",
                (f"S{i}", f"Study {i}", stamp),
            )
        # $13 is fully time-stamped in the call ledger. $4.50 has only a UTC date.
        conn.execute("INSERT INTO agent_spend_daily(day,agent_id,cost_usd) VALUES('2026-09-01','researcher',13)")
        conn.execute("INSERT INTO agent_spend_daily(day,agent_id,cost_usd) VALUES('2026-09-01','audit',4.50)")
    report = build_yield(1, now=now)
    assert {s["id"] for s in report["strategies"]} == {"S1", "S2"}
    assert report["spend"] == {"researcher": 3.0, "audit": 4.5}
    assert report["spend_details"]["audit"]["day_only_usd"] == 4.5
    assert report["spend_details"]["researcher"]["day_only_usd"] == 0


def _reserve(task: int = 77) -> Call:
    call = reserve_call("openai", "gpt-4o-mini", task_id=task, agent_id="researcher", token="fake")
    assert call is not None
    return call


USAGE = {"prompt_tokens": 10_000, "completion_tokens": 1_000}


def test_two_workers_can_only_reserve_one_maximum_and_settle_once(forven_db: Path) -> None:
    _cap(0.03)
    gate = Barrier(2)

    def worker(task: int) -> Call | None:
        gate.wait(timeout=5)
        try:
            return _reserve(task)
        except BillingHold as exc:
            assert "cannot cover" in str(exc)
            return None

    with ThreadPoolExecutor(2) as pool:
        calls = [call for call in pool.map(worker, (85, 86)) if call]
    assert len(calls) == 1
    call = calls[0]
    assert call.max_cost_microusd == 24_116
    assert build_spend(1)["outstanding"][0]["id"] == call.id
    assert build_fleet()["totals"]["spend_details"]["today"]["reserved_cost_usd"] == 0.024116
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(settle_call, [call.id, call.id], [USAGE, USAGE]))
    with pytest.raises(BillingHold, match="differs"):
        settle_call(call.id, {**USAGE, "completion_tokens": 2_000})
    assert billing_guard.get_spend_today() == pytest.approx(0.0021)
    assert len(build_spend(1)["outstanding"]) == 0
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_model_calls").fetchone()[0] == 1
        assert tuple(conn.execute("SELECT input_tokens,output_tokens FROM agent_spend_daily").fetchone()) == (10_000, 1_000)
    assert _reserve(task=87)


def test_crash_across_midnight_and_late_receipt(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 9, 1, 23, 59, tzinfo=UTC)
    monkeypatch.setattr("forven.agent_spend.get_now", lambda: now)
    _cap(0.03)
    # Simulate process death immediately after dispatch, without any cleanup.
    call = _reserve()
    with get_db() as conn:
        conn.execute("""
            INSERT INTO agent_tasks (id,display_id,agent_id,type,status,created_at)
            VALUES (77,'T00077','researcher','research','blocked',?)
        """, (now.isoformat(),))
    kv_set("agent_checkpoint:77", {"messages": [{"role": "user", "content": "go"}]})
    with pytest.raises(BillingHold, match="cannot cover"):
        _reserve(task=78)
    now += timedelta(minutes=2)
    assert billing_guard.get_spend_today() == 0
    with pytest.raises(BillingHold, match="previous model call"):
        _reserve()
    with pytest.raises(HTTPException) as exc:
        resume_checkpoint(77)
    assert exc.value.status_code == 409
    assert build_fleet()["totals"]["blocked_resumable"] == 0
    assert build_spend(1)["outstanding"][0]["id"] == call.id
    assert task_usage(77)["pending_call_ids"] == [call.id]
    assert get_task_containers()["tasks"][0]["spend_details"]["cost_status"] == "pending"
    settle_call(call.id, USAGE)
    assert task_usage(77)["pending_call_ids"] == []
    assert billing_guard.get_spend_today() == 0
    assert build_fleet()["totals"]["spend_window"] == pytest.approx(0.0021)
    assert build_fleet()["totals"]["blocked_resumable"] == 1
    assert build_spend(2)["daily"][0]["day"] == "2026-09-01"
    assert build_yield(1)["spend"]["researcher"] == pytest.approx(0.0021)
    assert get_task_container_audit("T00077")["task"]["cost_usd"] == pytest.approx(0.0021)
    assert get_task_containers()["tasks"][0]["spend_details"]["cost_status"] == "priced"
    assert recent_runs()[0]["cost_usd"] == pytest.approx(0.0021)


def test_missing_usage_and_transport_ambiguity_keep_holds(forven_db: Path) -> None:
    _cap(0.03)
    with pytest.raises(httpx.ConnectError):
        with provider_attempt("openai", "gpt-4o-mini", token="fake", task_id=77, agent_id="researcher"):
            raise httpx.ConnectError("server unavailable")
    assert build_spend(1)["outstanding"] == []
    with pytest.raises(BillingHold, match="may have been billed"):
        with provider_attempt("openai", "gpt-4o-mini", token="fake", task_id=77, agent_id="researcher") as call:
            raise httpx.ReadTimeout("no response")
    with pytest.raises(BillingHold, match="lacks complete usage"):
        settle_call(call.id, {"prompt_tokens": 45})
    assert task_usage(77)["cost_status"] == "pending"
    assert task_usage(77)["reserved_cost_usd"] == pytest.approx(0.024116)
    with pytest.raises(BillingHold, match="cannot cover"):
        _reserve(task=78)
    settle_call(call.id, USAGE)
    assert _reserve(task=78)


def test_disallowed_routes_never_dispatch_under_cap_and_free_stays_free(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _cap(1.0)
    for provider, model, token in (
        ("unknown", "new", ""), ("openai", "unbounded", "fake"), ("claude-code", "sonnet", ""),
        ("openai", "gpt-4o-mini", "eyJ.fake.value"), ("openrouter", "openai/gpt-4o-mini", ""),
    ):
        with pytest.raises(BillingHold, match="bounded model route"):
            with provider_attempt(provider, model, token=token, task_id=77, agent_id="researcher"):
                pytest.fail("unsupported dispatch")
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_call_reservations").fetchone()[0] == 0
    monkeypatch.setattr("forven.agents.providers.LMStudioProvider._get_base_url", lambda: "http://127.0.0.1")
    call = reserve_call("lmstudio", "any", task_id=77, agent_id="researcher", token="")
    settle_call(call.id, {})
    settle_call(call.id, {})
    assert task_usage(77)["cost_status"] == "free"
    assert build_yield(1)["spend_details"]["researcher"]["free_calls"] == 1
    monkeypatch.setattr("forven.agents.providers.LMStudioProvider._get_base_url", lambda: "https://example.invalid")
    with pytest.raises(BillingHold):
        reserve_call("lmstudio", "any", task_id=77, agent_id="researcher", token="")


def test_unknown_usage_never_becomes_free_when_cap_activated(forven_db: Path) -> None:
    _cap(0)
    call = _reserve()
    settle_call(call.id, {})
    assert task_usage(77)["cost_usd"] is None
    assert build_spend(1)["totals"][0]["cost_status"] == "unavailable"
    assert build_fleet()["totals"]["spend_today"] is None
    assert build_yield(1)["spend"]["researcher"] is None
    _cap(2)
    assert not billing_guard.check_daily_cost_cap()[0]
    with pytest.raises(BillingHold, match="Unverified"):
        _reserve(task=78)
    settle_call(call.id, USAGE)
    assert billing_guard.check_daily_cost_cap()[0]


def test_bad_ledger_cannot_admit_a_paid_attempt(forven_db: Path) -> None:
    _cap(1)
    with get_db() as conn:
        conn.execute("ALTER TABLE agent_spend_daily RENAME TO unavailable")
    with pytest.raises(BillingHold, match="unavailable"):
        _reserve()
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_call_reservations").fetchone()[0] == 0


@pytest.mark.parametrize("recover", ["startup", "stale", "claim"])
def test_recovery_leaves_uncertain_billed_work_blocked(forven_db: Path, recover: str) -> None:
    from forven.db import claim_pending_agent_tasks, recover_dangling_runtime_tasks, recover_stale_running_tasks

    _cap(1)
    now = datetime.now(UTC)
    old = (now - timedelta(hours=1)).isoformat()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO agent_tasks (id,display_id,agent_id,type,status,created_at,started_at,source) "
            "VALUES(77,'T00077','researcher','research',?,?,?,'user')",
            ("pending" if recover == "claim" else "running", old, old),
        )
    call = _reserve()
    if recover == "startup":
        recover_dangling_runtime_tasks()
    elif recover == "stale":
        recover_stale_running_tasks(stale_minutes=1)
    else:
        assert claim_pending_agent_tasks("researcher") == []
    with get_db() as conn:
        row = conn.execute("SELECT status,error FROM agent_tasks WHERE id=77").fetchone()
        assert row["status"] == "blocked"
        assert "receipt" in row["error"]
    with pytest.raises(HTTPException, match="receipt"):
        resume_checkpoint(77)
    settle_call(call.id, USAGE)
    assert resume_checkpoint(77)["status"] == "pending"
    assert [task["id"] for task in claim_pending_agent_tasks("researcher")] == [77]


def test_receipt_from_stale_worker_settles_without_mutating_new_owner(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.agents import runner
    from forven.db import claim_pending_agent_tasks

    _cap(0.03)
    with get_db() as conn:
        conn.execute("""
            INSERT INTO agent_tasks (id,display_id,agent_id,status,type,created_at,source)
            VALUES (77,'T00077','researcher','pending','research',datetime('now'),'user')
        """)
    claimed = claim_pending_agent_tasks("researcher")[0]
    agent = {"id": "researcher", "model": "openai", "model_id": "gpt-4o-mini"}

    async def late(*_args: object, **_kwargs: object) -> tuple[str, dict]:
        call = _reserve()
        with get_db() as conn:
            # A new worker or the operator already durably finished this task.
            conn.execute(
                "UPDATE agent_tasks SET status='done',started_at='replacement',output_data='{}',cost_usd=6 WHERE id=77"
            )
        kv_set("agent_checkpoint:77", {"messages": ["replacement"]})
        settle_call(call.id, USAGE)
        return "late result", USAGE

    monkeypatch.setattr(runner, "_call_with_tools", late)
    monkeypatch.setattr(runner, "_provider_has_credentials", lambda *args: True)
    monkeypatch.setattr(runner, "build_agent_context", lambda *args, **kwargs: "system")
    monkeypatch.setattr(runner, "read_workspace", lambda *args, **kwargs: "")
    monkeypatch.setattr(runner, "_get_tools_for_agent", lambda *args, **kwargs: [])
    monkeypatch.setattr(runner, "_maybe_queue_brain_callback", lambda *args: pytest.fail("late callback"))
    assert asyncio.run(runner.run_agent_task(agent, claimed))["stale_claim"] is True
    assert asyncio.run(runner.run_agent_task(agent, claimed))["stale_claim"] is True
    with get_db() as conn:
        result = conn.execute("SELECT status,output_data,cost_usd FROM agent_tasks WHERE id=77").fetchone()
        assert tuple(result) == ("done", "{}", 6)
    assert load_execution(77, "researcher").checkpoint["messages"] == ["replacement"]
    assert billing_guard.get_spend_today() == pytest.approx(0.0021)


@pytest.mark.parametrize("status", ["paused_manual", "blocked", "running", "done", "cancelled"])
def test_direct_worker_does_not_overwrite_held_or_terminal_tasks(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, status: str,
) -> None:
    from forven.agents import runner

    with get_db() as conn:
        conn.execute(
            "INSERT INTO agent_tasks(id,agent_id,status,type,created_at) VALUES(77,'researcher',?,'research',datetime('now'))",
            (status,),
        )
        row = dict(conn.execute("SELECT * FROM agent_tasks WHERE id=77").fetchone())
    monkeypatch.setattr(runner, "_call_with_tools", lambda *args: pytest.fail("unexpected worker dispatch"))
    assert asyncio.run(runner.run_agent_task({"id": "researcher"}, row))["stale_claim"]
    with get_db() as conn:
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=77").fetchone()[0] == status


def test_agent_stream_and_deepdive_charge_once_and_cannot_escape_into_text(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import assistant_session, deepdive_session
    from forven.agents.providers import ProviderResponse

    class Fake:
        calls = 0

        async def stream(self, *args: object) -> AsyncIterator[dict]:
            self.calls += 1
            assert build_spend(1)["outstanding"][0]["state"] == "pending"
            yield {"type": "text", "text": "ok"}
            yield {"type": "done", "response": ProviderResponse(text="ok", usage=USAGE)}

        async def call(self, *args: object) -> ProviderResponse:
            self.calls += 1
            raise httpx.ReadTimeout("unknown outcome")

    fake = Fake()
    monkeypatch.setattr("forven.agents.providers.get_provider", lambda name: fake)
    monkeypatch.setattr("forven.model_routing.get_primary_provider_model", lambda: ("openai", "gpt-4o-mini"))
    monkeypatch.setattr("forven.brain.resolve_brain_provider_model", lambda: ("openai", "gpt-4o-mini"))
    monkeypatch.setattr("forven.auth.store.get_token", lambda name: "fake")
    monkeypatch.setattr("forven.ai.call_ai", lambda **kwargs: pytest.fail("unmetered fallback"))
    _cap(0.03)

    async def stream() -> list[tuple]:
        return [event async for event in assistant_session._invoke_llm_stream([], "system", [])]

    assert asyncio.run(stream())[-1][1]["content"] == "ok"
    assert billing_guard.get_spend_today() == pytest.approx(0.0021)
    held = asyncio.run(deepdive_session._invoke_llm([], "S0001"))
    assert "may have been billed" in held["content"]
    assert build_spend(1)["outstanding"][0]["state"] == "held"
    assert "cannot cover" in asyncio.run(stream())[-1][1]["error"]
    assert fake.calls == 2


def test_paid_cli_and_unmetered_fallback_blocked_but_local_text_stays_available(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.agent_billing import agent_text
    from forven.agents import runner
    from forven.agents.execution_state import IncompleteTask

    _cap(0.03)
    monkeypatch.setattr("forven.model_selection.assert_callable", lambda *args, **kwargs: None)
    monkeypatch.setattr("forven.agents.claude_code_runner.run_agent_task", lambda **kwargs: pytest.fail("CLI launch"))
    monkeypatch.setattr("forven.agents.providers.LMStudioProvider._get_base_url", lambda: "http://127.0.0.1")
    text = AsyncMock(return_value="ok")
    monkeypatch.setattr("forven.ai._call_single", text)
    with pytest.raises(IncompleteTask, match="bounded model"):
        asyncio.run(runner._call_with_tools_single("claude-code", "sonnet", [], "system"))
    with pytest.raises(BillingHold, match="paid text"):
        asyncio.run(agent_text("openai", "gpt-4o-mini", prompt="question"))
    text.assert_not_awaited()
    assert asyncio.run(agent_text("lmstudio", "local", prompt="question")) == "ok"
    assert text.await_args.args[:2] == ("lmstudio", "local")
    assert build_spend(1)["totals"][0]["cost_status"] == "free"


def test_brain_retry_reserves_each_attempt_and_cycle_does_not_double_count(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.agents import runner
    from forven.agents.providers import ProviderResponse
    from forven.runtime_worker import _record_brain_spend

    _cap(0.03)
    monkeypatch.setattr("forven.model_selection.assert_callable", lambda *args, **kwargs: None)
    monkeypatch.setattr("forven.auth.store.get_token", lambda name: "fake")
    monkeypatch.setattr(runner, "_provider_has_credentials", lambda *args: True)
    monkeypatch.setattr(runner, "AGENT_TOOLS", [])
    monkeypatch.setattr(runner, "_resolve_backup_provider", lambda *args: None)
    monkeypatch.setattr(runner, "_resolve_tool_call_chain", lambda *args: [
        ("openai", "gpt-4o-mini"), ("openai", "gpt-4o-mini"),
    ])
    attempts: list[str] = []

    class Fake:
        async def call(self, *args: object) -> ProviderResponse:
            attempts.append(build_spend(1)["outstanding"][0]["id"])
            if len(attempts) == 1:
                raise httpx.ConnectError("not accepted")
            return ProviderResponse(text="ok", stop=True, usage=USAGE)

    monkeypatch.setattr("forven.agents.providers.get_provider", lambda name: Fake())
    tokens = runner.set_tool_context("brain", "B0001", tools_context="interactive")
    try:
        answer = asyncio.run(runner._call_with_tools("openai", "gpt-4o-mini", [], "system"))
    finally:
        runner.reset_tool_context(tokens)
    _record_brain_spend("openai", "gpt-4o-mini", answer)
    assert len(set(attempts)) == 2
    assert task_usage(-1)["cost_usd"] == pytest.approx(0.0021)
    with get_db() as conn:
        conn.execute("INSERT INTO tasks(id,type,payload,status) VALUES(1,'brain_invoke','{}','done')")
    assert recent_runs()[0]["cost_usd"] == pytest.approx(0.0021)
    assert billing_guard.get_spend_today() == pytest.approx(0.0021)
    daily = build_spend(1)["daily"][0]
    assert daily["input_tokens"] == 10_000
    assert daily["tasks"] == 1


def test_yield_uses_same_utc_instant_for_mixed_offsets_and_old_timestamps(forven_db: Path) -> None:
    now = datetime(2026, 9, 2, 1, tzinfo=UTC)
    stamps = [
        "2026-08-31T22:59:59.999999-02:00",  # before
        "2026-08-31T23:00:00-02:00",        # first microsecond
        "2026-09-02 00:30:00",              # old SQLite UTC
        "2026-09-02T01:00:00Z",             # now
        "2026-09-02T01:00:00.000001Z",      # future
    ]
    with get_db() as conn:
        for index, stamp in enumerate(stamps):
            conn.execute(
                "INSERT INTO agent_model_calls VALUES(?,?,'reader','openai','gpt-4o',10,10,1,1,?)",
                (f"a{index}", index + 1, stamp),
            )
            conn.execute(
                "INSERT INTO strategies(id,name,origin_agent_id,created_at) VALUES(?,?,'reader',?)",
                (f"S{index}", f"Study {index}", stamp),
            )
            conn.execute(
                "INSERT INTO hypotheses(id,title,market_thesis,mechanism,target_assets,target_timeframes,"
                "lane,source_type,status,manager_state,origin_agent_id,created_at) "
                "VALUES(?,?,'test','test','[]','[]','test','test','researching','active','reader',?)",
                (f"H{index}", f"Idea {index}", stamp),
            )
    report = build_yield(1, now=now)
    assert report["ideas"] == {"reader": 3}
    assert {s["id"] for s in report["strategies"]} == {"S1", "S2", "S3"}
    assert report["spend"] == {"reader": 3.0}
    assert build_fleet(now=now)["totals"]["spend_window"] == 3.0


def test_provider_overrun_holds_against_more_charges(forven_db: Path) -> None:
    _cap(2)
    call = _reserve()
    with pytest.raises(BillingHold, match="exceeded"):
        settle_call(call.id, {"prompt_tokens": 500_000, "completion_tokens": 1_000})
    assert billing_guard.get_spend_today() == pytest.approx(0.0756)
    assert not billing_guard.check_daily_cost_cap()[0]
    assert build_spend(1)["outstanding"][0]["state"] == "overrun"
    with pytest.raises(BillingHold, match="Unverified"):
        _reserve(task=88)


@pytest.mark.parametrize(("model", "maximum"), [
    ("gpt-4o-mini", 24_116), ("gpt-4o", 401_920), ("gpt-4.1-mini", 432_138), ("gpt-5.2", 814_688),
])
def test_paid_route_bounds_are_rounded_up(forven_db: Path, model: str, maximum: int) -> None:
    _cap(maximum / 1_000_000)
    call = reserve_call("openai", model, token="fake", task_id=77, agent_id="researcher")
    assert call.max_cost_microusd == maximum
    with pytest.raises(BillingHold, match="cannot cover"):
        _reserve(task=78)
    settle_call(call.id, USAGE)


def test_old_task_spend_does_not_duplicate_receipts_or_daily_projection(forven_db: Path) -> None:
    now = datetime.now(UTC)
    with get_db() as conn:
        for task, amount in [(1, 8), (2, 3)]:
            conn.execute(
                "INSERT INTO agent_tasks (id,agent_id,type,status,created_at,cost_usd,provider,model_id,input_tokens,output_tokens)"
                " VALUES (?,'researcher','research','done',?,?,'openai','gpt-4o',100,10)",
                (task, now.isoformat(), amount),
            )
        conn.execute(
            "INSERT INTO agent_model_calls VALUES('a',1,'researcher','openai','gpt-4o',100,10,2,2,?)",
            (now.isoformat(),),
        )
        conn.execute(
            "INSERT INTO agent_spend_daily(day,agent_id,tasks,cost_usd,input_tokens,output_tokens) "
            "VALUES (?,'researcher',2,5,200,20)", (now.date().isoformat(),),
        )
    assert billing_guard.get_spend_today() == 5
    assert build_spend(1)["totals"][0]["input_tokens"] == 200
    assert build_yield(1)["spend"]["researcher"] == 5


def test_scheduled_learning_and_optional_agent_tools_respect_enabled_cap(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import quant_skills_extractor, recall
    from forven.jobs import daily_learning

    _cap(1)
    route = ("openai", "gpt-4o-mini")
    monkeypatch.setattr("forven.model_routing.get_primary_provider_model", lambda: route)
    monkeypatch.setattr("forven.model_selection.ensure_enforcement_armed", lambda: None)
    monkeypatch.setattr("forven.model_selection.resolve_route", lambda *args, **kwargs: [route])
    monkeypatch.setattr("forven.ai.call_ai", lambda **kwargs: pytest.fail("paid text dispatch"))
    monkeypatch.setattr("forven.ai.call_ai_sync", lambda **kwargs: pytest.fail("paid insight dispatch"))
    monkeypatch.setattr(daily_learning, "_build_prompt", lambda now: "summarize")
    monkeypatch.setattr(daily_learning, "post_daily_summary", lambda *args: pytest.fail("unexpected post"))
    monkeypatch.setattr(daily_learning, "append_workspace", lambda *args: pytest.fail("unexpected workspace edit"))
    asyncio.run(daily_learning.run_daily_learning())
    with pytest.raises(BillingHold, match="paid text"):
        recall._call_aux_llm("summary", {"provider": route[0], "model_id": route[1]})
    assert quant_skills_extractor.extract_insight({"agent_id": "researcher"}, []) is None
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_call_reservations").fetchone()[0] == 0


def test_historical_zero_paid_and_remote_local_model_are_not_verified_free(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO agent_model_calls VALUES('missing',78,'other','openai','gpt-4o',0,0,0,0,?)",
            (datetime.now(UTC).isoformat(),),
        )
    monkeypatch.setattr("forven.agents.providers.LMStudioProvider._get_base_url", lambda: "https://unverified.invalid")
    call = reserve_call("lmstudio", "unknown", task_id=77, agent_id="researcher", token="")
    settle_call(call.id, USAGE)
    for task_id in (77, 78):
        assert task_usage(task_id)["cost_status"] == "unavailable"
    _cap(2)
    assert not billing_guard.check_daily_cost_cap()[0]
    assert build_yield(1)["spend"] == {"researcher": None, "other": None}


@pytest.mark.parametrize("model", ["glm-4.7", "minimax-m2.5", "openai:gpt-4o-mini"])
def test_scheduled_local_model_name_cannot_select_a_hosted_provider(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, model: str,
) -> None:
    from forven.jobs import daily_learning

    _cap(0.025)
    dispatch = AsyncMock(return_value="local response")
    monkeypatch.setattr("forven.model_routing.get_primary_provider_model", lambda: ("lmstudio", model))
    monkeypatch.setattr("forven.ai._call_single", dispatch)
    monkeypatch.setattr(daily_learning, "_build_prompt", lambda now: "summary")
    monkeypatch.setattr(daily_learning, "post_daily_summary", AsyncMock())
    monkeypatch.setattr(daily_learning, "append_workspace", lambda *args: None)
    asyncio.run(daily_learning.run_daily_learning())
    dispatch.assert_awaited_once()
    assert dispatch.await_args.args[:2] == ("lmstudio", model)
    assert build_spend(1)["totals"][0]["free_calls"] == 1


@pytest.mark.parametrize("lost_response", [False, True])
def test_uncapped_hosted_fallback_cannot_reuse_free_primary_receipt(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, lost_response: bool,
) -> None:
    from forven.agent_billing import agent_text

    _cap(0)
    dispatch = AsyncMock(side_effect=[
        httpx.ConnectError("not running"), httpx.ReadTimeout("unknown outcome") if lost_response else "ok",
    ])
    monkeypatch.setattr("forven.ai._call_single", dispatch)
    route = [("lmstudio", "local"), ("openai", "gpt-4o")]
    request = agent_text(*route[0], prompt="synthetic", route=route)
    if lost_response:
        with pytest.raises(httpx.ReadTimeout):
            asyncio.run(request)
    else:
        assert asyncio.run(request) == "ok"
    assert [call.args[:2] for call in dispatch.await_args_list] == route
    with get_db() as conn:
        rows = conn.execute("SELECT id,provider,state FROM agent_call_reservations ORDER BY rowid").fetchall()
    assert [tuple(row)[1:] for row in rows] == [("lmstudio", "released"), ("openai", "unverified")]
    _cap(1)
    assert not billing_guard.check_daily_cost_cap()[0]
    settle_call(rows[1]["id"], USAGE)
    assert billing_guard.get_spend_today() == pytest.approx(0.035)
    assert billing_guard.check_daily_cost_cap()[0]


@pytest.mark.parametrize(("amount", "estimate", "tokens", "stamp"), [
    ("unreadable", 0, 1, None), (None, "pending", 1, None), (-2, 0, 0, None), (1, 1, "missing", None),
    (1, 1, 0.1, None), (1, 1, -1, None), (1, 1, 100, "1234"), (1, 1, 100, "not-dated"),
])
def test_malformed_charge_or_timestamp_blocks_even_alongside_valid_rows(
    forven_db: Path, amount: object, estimate: object, tokens: object, stamp: str | None,
) -> None:
    _cap(10)
    now = datetime.now(UTC).isoformat()
    with get_db() as conn:
        conn.executemany(
            "INSERT INTO agent_model_calls VALUES (?,77,'writer','openai','gpt-4o',?,1,?,?,?)",
            [("good", 100, 3, 3, now), ("malformed", tokens, amount, estimate, now if stamp is None else stamp)],
        )
    assert task_usage(77)["cost_status"] == "unavailable"
    assert not billing_guard.check_daily_cost_cap()[0]
    with pytest.raises(BillingHold):
        _reserve(task=78)


@pytest.mark.parametrize(("incoming", "outgoing"), [(128_001, 0), (1, 8193)])
def test_token_bounds_apply_independently_of_dollars(forven_db: Path, incoming: int, outgoing: int) -> None:
    _cap(2)
    with pytest.raises(BillingHold, match="exceeded"):
        settle_call(_reserve().id, {"prompt_tokens": incoming, "completion_tokens": outgoing})
    assert not billing_guard.check_daily_cost_cap()[0]


def test_decimal_rounding_and_low_cost_legacy_tasks(forven_db: Path) -> None:
    now = datetime.now(UTC).isoformat()
    with get_db() as conn:
        conn.executemany(
            "INSERT INTO agent_model_calls VALUES (?,7,'writer','openai','gpt-4o',100,50,?,?,?)",
            [("a", 0.1, 0.1, now), ("b", 0.2, 0.2, now)],
        )
        conn.execute(
            "INSERT INTO agent_tasks(agent_id,type,status,created_at,cost_usd,provider,model_id,input_tokens) "
            "VALUES('writer','research','done',?,0,'openai','gpt-4o-mini',1)", (now,),
        )
    assert billing_guard.get_spend_today() == pytest.approx(0.300001)
    _cap(0.324117)
    assert _reserve().max_cost_microusd == 24_116


def test_loopback_dispatch_keeps_the_admitted_endpoint_after_profile_change(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.agents.providers import LMStudioProvider

    _cap(0.025)
    urls: list[str] = []
    bases = iter(["http://127.0.0.1:1234", "https://unexpected.invalid"])

    async def post(self: httpx.AsyncClient, url: str, **kwargs: object) -> httpx.Response:
        urls.append(url)
        return httpx.Response(
            200, request=httpx.Request("POST", url),
            json={"choices": [{"message": {"content": "local"}, "finish_reason": "stop"}]},
        )

    monkeypatch.setattr(LMStudioProvider, "_get_base_url", staticmethod(lambda: next(bases)))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with provider_attempt("lmstudio", "local", token="", task_id=77, agent_id="writer") as call:
        result = asyncio.run(LMStudioProvider().call("local", [], "", [], ""))
        settle_call(call.id, result.usage)
    assert urls == ["http://127.0.0.1:1234/v1/chat/completions"]
    with pytest.raises(BillingHold):
        reserve_call("lmstudio", "local", task_id=77, agent_id="writer", token="")


@pytest.mark.parametrize("recovery", ["claim", "startup", "stale"])
def test_interrupted_queued_brain_calls_cannot_replay(
    forven_db: Path, recovery: str,
) -> None:
    from forven.db import claim_pending_tasks, recover_dangling_runtime_tasks, recover_stale_running_tasks

    _cap(1)
    old = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO tasks(id,type,payload,status,source,claimed_at) VALUES(77,'brain_invoke','{}',?,'user',?)",
            ("pending" if recovery == "claim" else "running", old),
        )
    call = _reserve(task=-77)
    if recovery == "startup":
        recover_dangling_runtime_tasks()
    if recovery == "stale":
        recover_stale_running_tasks(stale_minutes=1)
    assert not claim_pending_tasks("brain_invoke")
    settle_call(call.id, USAGE)
    with get_db() as conn:
        assert conn.execute("SELECT status FROM tasks WHERE id=77").fetchone()[0] == "blocked"
    assert task_usage(-77)["cost_status"] == "priced"


def test_late_brain_receipt_cannot_overwrite_or_retry_a_newer_cycle(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import runtime_worker
    from forven.agents import providers, runner
    from forven.db import claim_pending_tasks, requeue_brain_task

    _cap(1)
    with get_db() as conn:
        conn.execute("""
            INSERT INTO tasks(id,type,payload,status,source)
            VALUES(77,'brain_invoke','{"source":"ui_chat"}','pending','user')
        """)
    task, = claim_pending_tasks("brain_invoke")

    class Fake:
        async def call(self, *args: object) -> providers.ProviderResponse:
            with get_db() as conn:
                conn.execute("UPDATE tasks SET status='done',result='replacement',claimed_at='new' WHERE id=77")
            return providers.ProviderResponse(text="stale response", stop=True, usage=USAGE)

    monkeypatch.setattr("forven.model_selection.assert_callable", lambda *args, **kwargs: None)
    monkeypatch.setattr("forven.auth.store.get_token", lambda name: "fake")
    monkeypatch.setattr("forven.brain.resolve_brain_provider_model", lambda *args: ("openai", "gpt-4o-mini"))
    monkeypatch.setattr("forven.context.build_chat_context", lambda: "synthetic")
    monkeypatch.setattr(runner, "_resolve_tool_call_chain", lambda *args: [("openai", "gpt-4o-mini")])
    monkeypatch.setattr(runner, "_provider_has_credentials", lambda *args: True)
    monkeypatch.setattr(providers, "get_provider", lambda *args: Fake())
    asyncio.run(runtime_worker._run_brain_task(task))
    requeue_brain_task(
        77, "late timeout", claimed_at=task["claimed_at"],
        backoff_seconds=(1,), max_retries=1, exhausted_label="retries exhausted",
    )
    with get_db() as conn:
        assert tuple(conn.execute("SELECT status,result FROM tasks WHERE id=77").fetchone()) == ("done", "replacement")
    assert task_usage(-77)["cost_usd"] == pytest.approx(0.0021)


@pytest.mark.parametrize("conflict", [
    {"input_tokens": 1}, {"output_tokens": 0}, {"prompt_tokens": True, "input_tokens": 1},
    {"completion_tokens": 1.0, "output_tokens": 1}, {"total_tokens": 10_000}, {"total_tokens": "11000"},
])
def test_contradictory_usage_cannot_release_capacity(forven_db: Path, conflict: dict) -> None:
    _cap(0.025)
    call = _reserve()
    with pytest.raises(BillingHold, match="usage"):
        settle_call(call.id, {**USAGE, **conflict})
    assert build_spend(1)["outstanding"][0]["reason"] == "conflicting_usage"
    assert task_usage(77)["reserved_cost_usd"] == pytest.approx(0.024116)
    with pytest.raises(BillingHold):
        _reserve(task=78)
    complete = {**USAGE, "input_tokens": 10_000, "output_tokens": 1_000, "total_tokens": 11_000}
    settle_call(call.id, complete)
    settle_call(call.id, USAGE)
    with pytest.raises(BillingHold, match="differs"):
        settle_call(call.id, {**complete, "total_tokens": 1})
    assert billing_guard.get_spend_today() == pytest.approx(0.0021)


@pytest.mark.parametrize("route", ["checkpoint", "interrupted", "startup", "stale", "failed"])
def test_resume_retains_legacy_charge_on_its_original_day(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, route: str,
) -> None:
    from forven.db import recover_dangling_runtime_tasks, recover_stale_running_tasks
    from forven.task_progress import resume_task

    _cap(0.025)
    now = (datetime.now(UTC) - timedelta(days=2)).replace(hour=12)
    monkeypatch.setattr("forven.agent_spend.get_now", lambda: now)
    stamp = (now - timedelta(minutes=10)).isoformat()
    status = {"checkpoint": "blocked", "interrupted": "interrupted", "failed": "failed"}.get(route, "running")
    with get_db() as conn:
        conn.execute(
            "INSERT INTO agent_tasks (id,display_id,agent_id,type,status,created_at,started_at,completed_at,source,"
            "provider,model_id,cost_usd) VALUES(77,'T00077','researcher','research',?,?,?,?,'user','openai','gpt-4o',0.01)",
            (status, (now - timedelta(days=1)).isoformat(), stamp, None if status == "running" else stamp),
        )
        if route == "failed":
            conn.execute("UPDATE agent_tasks SET error='429 Too Many Requests' WHERE id=77")
    assert billing_guard.get_spend_today() == pytest.approx(0.01)
    if route == "checkpoint":
        kv_set("agent_checkpoint:77", {"billing_preflight": True})
        assert resume_checkpoint(77)["status"] == "pending"
    elif route == "interrupted":
        assert resume_task(77)
    elif route == "startup":
        assert recover_dangling_runtime_tasks()["agent_requeued"] == 1
    else:
        assert recover_stale_running_tasks(stale_minutes=1)["agent_requeued"] == 1
    assert billing_guard.get_spend_today() == pytest.approx(0.01)
    with pytest.raises(BillingHold):
        _reserve(task=78)


def test_resume_preserves_estimated_legacy_usage_and_avoids_double_counting(forven_db: Path) -> None:
    _cap(1)
    now = datetime.now(UTC)
    with get_db() as conn:
        conn.execute(
            "INSERT INTO agent_tasks (id,agent_id,type,status,created_at,provider,model_id,input_tokens,output_tokens)"
            " VALUES (77,'researcher','research','blocked',?,'unknown','new',10000,1000)", (now.isoformat(),),
        )
        conn.execute(
            "INSERT INTO agent_spend_daily(day,agent_id,tasks,cost_usd,input_tokens,output_tokens) "
            "VALUES(?,'researcher',1,0,10000,1000)", (now.date().isoformat(),),
        )
    kv_set("agent_checkpoint:77", {"billing_preflight": True})
    resume_checkpoint(77)
    for _ in range(2):
        settle_call(_reserve().id, USAGE)
    assert billing_guard.get_unpriced_spend_today() == pytest.approx(0.07)
    assert billing_guard.get_spend_today() == pytest.approx(0.0042)
    assert task_usage(77)["cost_usd"] == pytest.approx(0.0742)
    assert task_usage(77)["input_tokens"] == 30_000
    assert build_yield(1)["spend"]["researcher"] == pytest.approx(0.0742)


def test_paid_resume_cannot_replace_old_task_spend_or_fund_another_worker(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.agents import runner
    from forven.agents.providers import ProviderResponse
    from forven.db import claim_pending_agent_tasks

    _cap(0.0342)
    with get_db() as conn:
        conn.executemany(
            "INSERT INTO agent_tasks (id,agent_id,type,status,source,created_at,provider,model_id,cost_usd) "
            "VALUES(?,'researcher','analysis',?,'user',datetime('now'),'openai','gpt-4o-mini',?)",
            [(77, "blocked", 0.01), (78, "pending", 0.0)],
        )
    kv_set("agent_checkpoint:77", {"provider": "openai", "model_id": "gpt-4o-mini", "has_tools": True,
                                  "messages": [{"role": "user", "content": "continue"}]})
    assert resume_checkpoint(77)["status"] == "pending"
    dispatch = AsyncMock(side_effect=[
        ProviderResponse(text="ok", stop=True, usage=USAGE),
        ProviderResponse(text="overspent", stop=True, usage={"prompt_tokens": 120_000, "completion_tokens": 8_000}),
    ])
    monkeypatch.setattr("forven.model_selection.assert_callable", lambda *args, **kwargs: None)
    monkeypatch.setattr("forven.auth.store.get_token", lambda name: "fake")
    monkeypatch.setattr("forven.agents.providers.get_provider", lambda name: AsyncMock(call=dispatch))
    monkeypatch.setattr(runner, "_provider_has_credentials", lambda *args: True)
    monkeypatch.setattr(runner, "_resolve_backup_provider", lambda *args: None)
    monkeypatch.setattr(runner, "_resolve_tool_call_chain", lambda *args: [("openai", "gpt-4o-mini")])
    monkeypatch.setattr(runner, "build_agent_context", lambda *args, **kwargs: "system")
    monkeypatch.setattr(runner, "read_workspace", lambda *args, **kwargs: "")
    monkeypatch.setattr(runner, "_get_tools_for_agent", lambda *args, **kwargs: [])
    monkeypatch.setattr(runner, "_maybe_queue_brain_callback", lambda *args, **kwargs: None)
    agent = {"id": "researcher", "model": "openai", "model_id": "gpt-4o-mini"}
    tasks = {task["id"]: task for task in claim_pending_agent_tasks("researcher", limit=2)}
    assert asyncio.run(runner.run_agent_task(agent, tasks[77]))["response"] == "ok"
    result = asyncio.run(runner.run_agent_task(agent, tasks[78]))
    dispatch.assert_awaited_once()
    assert result["completion_state"] == "incomplete"
    assert billing_guard.get_spend_today() == pytest.approx(0.0121)
    assert task_usage(77)["cost_usd"] == pytest.approx(0.0121)


@pytest.mark.parametrize(("provider", "model"), [("lmstudio", "local"), ("openrouter", "vendor/model:free")])
def test_crashed_verified_free_request_needs_no_paid_receipt(forven_db: Path, provider: str, model: str) -> None:
    from forven.db import claim_pending_agent_tasks, recover_dangling_runtime_tasks

    _cap(0.001)
    with get_db() as conn:
        conn.execute(
            "INSERT INTO agent_tasks (id,agent_id,type,status,source,started_at) "
            "VALUES(77,'researcher','research','running','user',datetime('now'))",
        )
    call = reserve_call(provider, model, task_id=77, agent_id="researcher", token="")
    assert call and call.max_cost_microusd == 0
    assert recover_dangling_runtime_tasks()["agent_requeued"] == 1
    assert [task["id"] for task in claim_pending_agent_tasks("researcher")] == [77]
    assert not build_spend(1)["outstanding"]
    with get_db() as conn:
        assert conn.execute("SELECT state FROM agent_call_reservations WHERE id=?", (call.id,)).fetchone()[0] == "released"
        assert not conn.execute("SELECT 1 FROM agent_model_calls WHERE id=?", (call.id,)).fetchone()
    settle_call(call.id, USAGE)
    settle_call(call.id, USAGE)
    assert task_usage(77)["free_calls"] == 1
    assert task_usage(77)["input_tokens"] == 10_000


def test_verified_free_recovery_keeps_tool_and_brain_replay_guards(forven_db: Path) -> None:
    from forven.agents.runner import run_agent_task
    from forven.db import claim_pending_agent_tasks, claim_pending_tasks, recover_dangling_runtime_tasks

    _cap(1)
    with get_db() as conn:
        conn.execute(
            "INSERT INTO agent_tasks (id,agent_id,type,status,source,started_at) "
            "VALUES(77,'researcher','research','running','user',datetime('now'))",
        )
        conn.execute(
            "INSERT INTO tasks(id,type,payload,status,source,claimed_at) "
            "VALUES(77,'brain_invoke','{}','running','user',datetime('now'))",
        )
    kv_set("agent_checkpoint:77", {"inflight": True, "has_tools": True})
    reserve_call("lmstudio", "local", task_id=77, agent_id="researcher", token="")
    reserve_call("lmstudio", "local", task_id=-77, agent_id="brain", token="")
    recovered = recover_dangling_runtime_tasks()
    assert recovered["brain_blocked"] == recovered["agent_blocked"] == 1
    assert claim_pending_tasks("brain_invoke") == []
    assert claim_pending_agent_tasks("researcher") == []
    with get_db() as conn:
        row = conn.execute("SELECT status, error FROM agent_tasks WHERE id=77").fetchone()
        assert row["status"] == "blocked" and "prior tool was interrupted" in row["error"]
    with pytest.raises(HTTPException, match="No safe checkpoint"):
        resume_checkpoint(77)

    # An installation upgraded with an already queued legacy task must
    # still encounter the independent worker guard.
    with get_db() as conn:
        conn.execute(
            "INSERT INTO agent_tasks (id,agent_id,type,status,source) "
            "VALUES(78,'researcher','research','pending','user')"
        )
    kv_set("agent_checkpoint:78", {"inflight": True, "has_tools": True})
    claimed = claim_pending_agent_tasks("researcher")[0]
    result = asyncio.run(run_agent_task({"id": "researcher"}, claimed))
    assert "prior tool was interrupted" in result["reason"]
    with pytest.raises(HTTPException, match="No safe checkpoint"):
        resume_checkpoint(78)


def test_rejected_paid_attempt_stays_released_after_a_conflicting_receipt(forven_db: Path) -> None:
    _cap(1)
    with pytest.raises(httpx.ConnectError):
        with provider_attempt("openai", "gpt-4o-mini", task_id=77, agent_id="researcher", token="fake") as call:
            raise httpx.ConnectError("offline")
    with pytest.raises(BillingHold, match="rejected"):
        settle_call(call.id, USAGE)
    assert task_usage(77) is None
    assert not build_spend(1)["outstanding"]


def test_recovery_keeps_legacy_tokens_in_their_original_window_without_pricing_ordinary_gaps(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.agent_spend import daily_spend, task_receipts
    from forven.db import get_db_immediate, preserve_legacy_charge, recover_dangling_runtime_tasks

    now = (datetime.now(UTC) - timedelta(days=2)).replace(hour=0, minute=5)
    stamp = (now - timedelta(minutes=15)).isoformat()
    monkeypatch.setattr("forven.agent_spend.get_now", lambda: now)
    with get_db() as conn:
        conn.execute(
            """INSERT INTO agent_tasks
               (id,agent_id,type,status,created_at,started_at,provider,model_id,input_tokens,output_tokens)
               VALUES(77,'researcher','research','running',?,?,'unknown','old',10000,1000)""",
            ((now - timedelta(days=3)).isoformat(), stamp),
        )
    assert recover_dangling_runtime_tasks()["agent_requeued"] == 1
    with get_db_immediate() as conn:
        preserve_legacy_charge(conn, 77)
        assert tuple(conn.execute(
            "SELECT id,input_tokens,output_tokens,created_at FROM agent_model_calls WHERE task_id=77"
        ).fetchone()) == ("legacy-task:77", 10000, 1000, stamp)
        conn.execute(
            "INSERT INTO agent_model_calls VALUES ('confirmed',77,'researcher','openai','gpt-4o',50,20,.01,0,?)",
            (now.isoformat(),),
        )
        # A contemporary paid call with a zero placeholder still requires reconciliation.
        conn.execute(
            "INSERT INTO agent_model_calls VALUES ('unverified',78,'other','openai','gpt-4o',50,20,0,0,?)",
            (now.isoformat(),),
        )
        receipts = task_receipts(conn, [77, 78])
        assert receipts[77]["n"] == 2 and receipts[77]["model_id"] == "gpt-4o"
        assert receipts[77]["cost_usd"] == pytest.approx(.08)
        assert receipts[77]["input_tokens"] == 10050 and receipts[77]["output_tokens"] == 1020
        assert receipts[78]["cost_status"] == "unavailable"
        days = daily_spend(conn, now - timedelta(days=1), now + timedelta(minutes=1))
        assert days[(stamp[:10], "researcher")].estimated == pytest.approx(.07)
        assert days[(now.date().isoformat(), "researcher")].recorded == pytest.approx(.01)
        assert days[(now.date().isoformat(), "other")].unknown == 1
