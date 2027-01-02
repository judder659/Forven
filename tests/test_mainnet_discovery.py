"""Autonomous mainnet discovery: local comparison, Sol review and ordinary creation intake."""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from forven import codex_responses, db, strategy_creation
from forven.research_missions import (
    commission_record, experiments, mainnet, mainnet_creation, mainnet_discovery, sol_reviewer,
)
from forven.research_missions.models import Blocked, MissionError
from forven.routers.research_missions import router
from tests.test_research_mainnet import _sync, clock as base_clock  # noqa: F401
from tests.test_research_mission_handoff import (
    consumer_index as consumer_index, favorable_lake as favorable_lake, lake_root as lake_root,
)

_GOOD_REVIEW = {"outcome": "supported_in_scope", "flags": [], "notes": []}


@pytest.fixture
def clock(base_clock: list[int], monkeypatch: pytest.MonkeyPatch) -> list[int]:  # noqa: F811
    """Allow read-only settings queries in experiments.prepare while keeping venue/creds blocked."""
    monkeypatch.setattr(
        "forven.exchange.hyperliquid.mainnet_arming_state",
        lambda: {"armed": True, "flag": "FORVEN_ALLOW_MAINNET"},
    )
    commission_record.register_mainnet_verifier(mainnet_creation.verify_active)
    return base_clock


@pytest.fixture
def local_lake(favorable_lake: None, clock: list[int], monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Ensure mainnet env and advancing clock apply after favorable_lake seeds the local candles."""
    from datetime import datetime, timedelta, timezone

    from forven.research_missions import policy

    start = datetime(2026, 12, 30, 12, 30, tzinfo=timezone.utc)
    monkeypatch.setenv("FORVEN_RESEARCH_MAINNET", "1")
    monkeypatch.setenv("FORVEN_ALLOW_MAINNET", "1")
    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "live")
    monkeypatch.setattr("forven.config.get_execution_mode", lambda: "live")
    monkeypatch.delenv("FORVEN_RESEARCH_MISSIONS", raising=False)
    monkeypatch.setattr(policy, "now", lambda: (start + timedelta(seconds=clock[0])).isoformat(timespec="microseconds"))
    return clock


def _enable_investigation() -> dict:
    view = mainnet.status()
    return mainnet.command(mainnet.Change(
        action="investigate", expected_version=view["version"], start_context=view["start_context"],
    ))


def _enable_discovery() -> dict:
    view = mainnet.status()
    return mainnet.command(mainnet.Change(
        action="automate", expected_version=view["version"], start_context=view["automation_context"],
    ))


def _seed_developer(*, creation_enabled: bool = True) -> None:
    with db.get_db_immediate() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO agents(id,name,role,enabled) VALUES(?,?,?,1)",
            (strategy_creation.CREATION_AGENT_ID, "Strategy Developer", strategy_creation.CREATION_AGENT_ID),
        )
        conn.execute(
            """INSERT OR REPLACE INTO scheduler_jobs(id,name,command,schedule_type,schedule_expr,enabled)
               VALUES('forven-strategy-creation','Strategy Creation','strategy-creation','cron','*/15 * * * *',?)""",
            (1 if creation_enabled else 0,),
        )


@pytest.fixture
def oauth_sol(monkeypatch: pytest.MonkeyPatch) -> tuple[list[tuple[str, dict]], dict[str, Any]]:
    calls: list[tuple[str, dict]] = []
    reply: dict[str, Any] = {
        "type": "done",
        "response_model": sol_reviewer.MODEL,
        "response_id": "mainnet-sol-resp-1",
        "text": json.dumps(_GOOD_REVIEW),
        "truncated": False,
        "tool_calls": [],
        "usage": {"input_tokens": 1400, "output_tokens": 28, "total_tokens": 1428},
    }

    async def stream(model: str, **kwargs: Any) -> AsyncIterator[dict]:
        calls.append((model, kwargs))
        yield reply

    monkeypatch.setattr("forven.auth.store.get_profile", lambda _: {"type": "oauth"})
    monkeypatch.setattr("forven.auth.store.get_token", lambda _: "eyJ.test.token")
    monkeypatch.setattr(codex_responses, "_codex_headers", lambda _: {"Authorization": "test"})
    monkeypatch.setattr(codex_responses, "stream_responses", stream)
    return calls, reply


def test_discovery_grant_requires_investigation_report_and_fresh_context(clock: list[int]) -> None:
    view = mainnet.status()
    assert view["automation"] is None and view["automation_context"] is None
    _enable_investigation()
    assert mainnet.status()["automation_context"] is None  # pending first report
    assert mainnet.tick(lambda: True) == "completed"
    ready = mainnet.status()
    assert ready["automation_context"] and ready["automation"] is None
    with pytest.raises(MissionError, match="confirm"):
        mainnet.command(mainnet.Change(action="automate", expected_version=ready["version"], start_context="0" * 64))
    armed = _enable_discovery()
    assert armed["automation"]["enabled"] is True and armed["automation"]["model"] == sol_reviewer.MODEL
    assert armed["automation_context"] is None
    disarmed = mainnet.command(mainnet.Change(action="disarm", expected_version=armed["version"]))
    assert disarmed["automation"] is None and disarmed["investigating"] is True
    assert mainnet.tick(lambda: True) == "completed"
    assert mainnet.status()["automation_context"]


def test_discovery_route_auth_and_validation(clock: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_API_KEY", "fixture")
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "operator")
    _enable_investigation()
    assert mainnet.tick(lambda: True) == "completed"
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, headers={"x-api-key": "fixture", "x-operator-key": "operator"}) as client:
        status = client.get("/api/research/mainnet").json()
        assert status["automation_context"]
        assert client.post("/api/research/mainnet", json={
            "action": "disarm", "expected_version": status["version"], "start_context": status["automation_context"],
        }).status_code == 422
        resp = client.post("/api/research/mainnet", json={
            "action": "automate", "expected_version": status["version"], "start_context": status["automation_context"],
        })
        assert resp.status_code == 200 and resp.json()["automation"]["enabled"] is True
        disarm = client.post("/api/research/mainnet", json={
            "action": "disarm", "expected_version": resp.json()["version"],
        })
        assert disarm.status_code == 200 and disarm.json()["automation"] is None


@pytest.mark.asyncio
async def test_favorable_comparison_reviewed_by_sol_and_queued_for_developer(
    local_lake: list[int],
    oauth_sol: tuple[list[tuple[str, dict]], dict[str, Any]],
) -> None:
    calls, _ = oauth_sol
    _seed_developer()
    _enable_investigation()
    assert mainnet.tick(lambda: True) == "completed"
    _enable_discovery()
    assert mainnet.tick(lambda: True) == "completed"

    stage = await mainnet_discovery.tick(lambda: True)
    assert stage == "queued"
    assert len(calls) == 1

    view = mainnet.status()
    auto = view["automation"]
    assert auto["enabled"] is True and auto["state"] == "queued"
    assert auto["tokens"] == 1428 and auto["estimated_microusd"] == 3080
    assert isinstance(auto["task_id"], int) and auto["task_id"] > 0

    with db.get_db() as conn:
        task = conn.execute("SELECT * FROM agent_tasks WHERE id=?", (auto["task_id"],)).fetchone()
        assert task and task["agent_id"] == strategy_creation.CREATION_AGENT_ID
        assert task["status"] == "pending" and task["source"] == "system"
        assert strategy_creation.challenge_tools(conn, str(task["id"])) == frozenset({
            "create_hypothesis", "forven_create_strategy",
        })
        record = commission_record.lookup(conn, task, active=True)
        assert record and record["trials"] == 2 and "grant_id" in record

    # Weekly cooldown and sample deduplication prevent a second call immediately.
    assert await mainnet_discovery.tick(lambda: True) == "waiting"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_missing_local_data_records_data_stage_without_calling_sol(
    clock: list[int],
    oauth_sol: tuple[list[tuple[str, dict]], dict[str, Any]],
) -> None:
    calls, _ = oauth_sol
    _enable_investigation()
    assert mainnet.tick(lambda: True) == "completed"
    _enable_discovery()
    assert mainnet.tick(lambda: True) == "completed"

    assert await mainnet_discovery.tick(lambda: True) == "data"
    assert not calls
    assert mainnet.status()["automation"]["state"] == "data"


@pytest.mark.asyncio
async def test_contradicted_result_stops_as_negative_without_calling_sol(
    local_lake: list[int],
    oauth_sol: tuple[list[tuple[str, dict]], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, _ = oauth_sol
    _enable_investigation()
    assert mainnet.tick(lambda: True) == "completed"
    _enable_discovery()
    assert mainnet.tick(lambda: True) == "completed"

    orig_compare = mainnet_discovery._compare

    def negative_compare(gid: int, run: str, owner: Any) -> tuple[dict, dict, dict] | None:
        result = orig_compare(gid, run, owner)
        assert result is not None
        plan, report, packet = result
        return plan, {**report, "conclusion": "contradicted"}, packet

    monkeypatch.setattr(mainnet_discovery, "_compare", negative_compare)
    assert await mainnet_discovery.tick(lambda: True) == "negative"
    assert not calls
    assert mainnet.status()["automation"]["state"] == "negative"


@pytest.mark.asyncio
async def test_positive_daily_cap_holds_oauth_review_as_budget(
    local_lake: list[int],
    oauth_sol: tuple[list[tuple[str, dict]], dict[str, Any]],
) -> None:
    calls, _ = oauth_sol
    db.kv_set("forven:settings", {**db.kv_get("forven:settings", {}), "agent_daily_cost_cap_usd": 5.0})
    _enable_investigation()
    assert mainnet.tick(lambda: True) == "completed"
    _enable_discovery()
    assert mainnet.tick(lambda: True) == "completed"

    assert await mainnet_discovery.tick(lambda: True) == "budget"
    assert not calls
    assert mainnet.status()["automation"]["state"] == "budget"


@pytest.mark.asyncio
async def test_unconfirmed_sol_response_holds_uncertain_and_blocks_retry(
    local_lake: list[int],
    oauth_sol: tuple[list[tuple[str, dict]], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, _ = oauth_sol
    _enable_investigation()
    assert mainnet.tick(lambda: True) == "completed"
    _enable_discovery()
    assert mainnet.tick(lambda: True) == "completed"

    async def fail_dispatch(*args: Any, **kwargs: Any) -> dict:
        calls.append(("failed", {}))
        raise Blocked("usage_review", "Unconfirmed usage")

    monkeypatch.setattr(sol_reviewer, "dispatch", fail_dispatch)
    assert await mainnet_discovery.tick(lambda: True) == "uncertain"
    assert len(calls) == 1
    assert mainnet.status()["automation"]["state"] == "uncertain"

    # Stopping and starting a new discovery grant must never resend an uncertain review.
    local_lake[0] += 8 * 86400
    _sync()
    assert mainnet.tick(lambda: True) == "completed"
    assert await mainnet_discovery.tick(lambda: True) == "waiting"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_preview_stage_projection_does_not_crash(
    local_lake: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_investigation()
    assert mainnet.tick(lambda: True) == "completed"
    _enable_discovery()
    assert mainnet.tick(lambda: True) == "completed"

    seen_states: list[str] = []
    orig_execute = experiments.execute

    def spy_execute(plan: dict, **kwargs: Any) -> dict:
        orig_record = kwargs["record_preview"]

        def wrapped_record(item: dict) -> None:
            orig_record(item)
            seen_states.append(mainnet.status()["automation"]["state"])

        return orig_execute(plan, **{**kwargs, "record_preview": wrapped_record})

    monkeypatch.setattr(experiments, "execute", spy_execute)
    monkeypatch.setattr(sol_reviewer, "ready", lambda: False)
    assert await mainnet_discovery.tick(lambda: True) == "budget"
    assert seen_states == ["declared", "declared", "declared", "declared"]


@pytest.mark.asyncio
async def test_disabled_creation_job_holds_reviewed_candidate(
    local_lake: list[int],
    oauth_sol: tuple[list[tuple[str, dict]], dict[str, Any]],
) -> None:
    calls, _ = oauth_sol
    _seed_developer(creation_enabled=False)
    _enable_investigation()
    assert mainnet.tick(lambda: True) == "completed"
    _enable_discovery()
    assert mainnet.tick(lambda: True) == "completed"

    assert await mainnet_discovery.tick(lambda: True) == "held"
    assert len(calls) == 1
    auto = mainnet.status()["automation"]
    assert auto["state"] == "held" and auto["task_id"] is None and auto["tokens"] == 1428
