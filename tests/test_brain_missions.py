"""Concurrent Brain-initiated autonomous research missions: tools, guardrails, sync and API."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from forven import billing_guard, db, system_pause
from forven.agents import context as agent_context, tool_definitions, tool_registry
from forven.research_missions import brain_missions
from forven.routers.research_missions import router


def _call_brain_tool(name: str, params: dict) -> dict:
    tool_definitions._ensure_tools_imported()
    tokens = agent_context.set_tool_context(agent_id="brain")
    try:
        return json.loads(asyncio.run(tool_registry.execute_tool(name, params)))
    finally:
        agent_context.reset_tool_context(tokens)


@pytest.fixture
def seeded_env(forven_db: Path) -> Path:
    system_pause.set_system_mode("auto")
    db.kv_set("system_state", {"system_mode": "auto", "paused": False, "generation_paused": False})
    with db.get_db_immediate() as conn:
        for agent_id, name in (
            ("brain", "Brain"),
            ("quant-researcher", "Quant Researcher"),
            ("strategy-developer", "Strategy Developer"),
            ("risk-manager", "Risk Manager"),
            ("simulation-agent", "Simulation Agent"),
        ):
            conn.execute(
                "INSERT OR REPLACE INTO agents(id,name,role,enabled) VALUES(?,?,?,1)",
                (agent_id, name, agent_id),
            )
    from forven.workspace import write_workspace

    write_workspace("initial.md", "Initial strategy observations.")
    write_workspace("matched-sample.md", "Matched control data.")
    write_workspace("regimes.md", "Regime labels for matched data.")
    return forven_db


def _launch_params(**overrides: object) -> dict:
    base = {
        "title": "Investigate BTC/ETH trend drawdown overlap",
        "category": "correlation",
        "objective": "Measure shared losing days across active BTC and ETH trend strategies.",
        "hypothesis": "High cross-asset correlation during volatility spikes drives simultaneous stops.",
        "disproof": "Shared losing days below 20% and pairwise net return correlation under 0.40.",
        "assigned_agent": "quant-researcher",
        "evidence_source": "workspace:initial.md",
        "target_symbol": "ETH/USDT",
        "target_timeframe": "4h",
    }
    return {**base, **overrides}


def test_brain_cycle_exposes_research_mission_tools(seeded_env: Path) -> None:
    _, tools = tool_definitions.brain_cycle_tools("scheduled")
    names = {tool["name"] for tool in tools}
    assert {
        "launch_research_mission",
        "list_research_missions",
        "conclude_research_mission",
        "search_mission_memory",
        "challenge_research_mission",
    } <= names


def test_brain_can_launch_concurrent_missions_and_hits_limits(seeded_env: Path) -> None:
    r1 = _call_brain_tool("launch_research_mission", _launch_params(
        title="ETH 4h correlation audit", target_symbol="ETH/USDT",
    ))
    assert r1["ok"] is True and r1["active_count"] == 1 and r1["task_id"] > 0

    # Duplicate active mission is rejected.
    dup = _call_brain_tool("launch_research_mission", _launch_params(
        title="ETH 4h correlation audit", target_symbol="ETH/USDT",
    ))
    assert dup["ok"] is False and "already covers" in dup["detail"]

    # Second and third concurrent missions on other markets/agents succeed.
    r2 = _call_brain_tool("launch_research_mission", _launch_params(
        title="SOL 1h sideways regime gap",
        category="regime_coverage",
        assigned_agent="strategy-developer",
        target_symbol="SOL/USDT",
        target_timeframe="1h",
    ))
    r3 = _call_brain_tool("launch_research_mission", _launch_params(
        title="Live slippage drift check",
        category="risk_investigation",
        assigned_agent="risk-manager",
        target_symbol=None,
        target_timeframe=None,
    ))
    assert r2["ok"] is True and r2["active_count"] == 2
    assert r3["ok"] is True and r3["active_count"] == 3

    # Fourth concurrent active mission is blocked by MAX_CONCURRENT_ACTIVE (3).
    r4 = _call_brain_tool("launch_research_mission", _launch_params(
        title="AVAX funding reversal hypothesis",
        category="hypothesis_test",
        target_symbol="AVAX/USDT",
    ))
    assert r4["ok"] is False and "Concurrent mission limit" in r4["detail"]

    # Completing linked task auto-syncs the mission and frees a slot.
    with db.get_db_immediate() as conn:
        conn.execute(
            "UPDATE agent_tasks SET status='completed', output_data=? WHERE id=?",
            (json.dumps({"verdict": "supported", "summary": "Pairwise corr measured at 0.78 on volatile days."}), r1["task_id"]),
        )
    listed = _call_brain_tool("list_research_missions", {})
    assert listed["ok"] is True and listed["active_count"] == 2
    m1 = next(m for m in listed["missions"] if m["id"] == r1["mission_id"])
    assert m1["state"] == "completed" and "0.78" in m1["conclusion"]

    # Now a fourth mission can launch cleanly.
    r4_ok = _call_brain_tool("launch_research_mission", _launch_params(
        title="AVAX funding reversal hypothesis",
        category="hypothesis_test",
        target_symbol="AVAX/USDT",
    ))
    assert r4_ok["ok"] is True and r4_ok["active_count"] == 3


@pytest.mark.parametrize("replacement", [None, '{"brain_mission_id":"BM-other"}', "malformed"])
def test_lost_specialist_releases_mission_without_using_another_tasks_evidence(
    seeded_env: Path, replacement: str | None,
) -> None:
    launched = _call_brain_tool("launch_research_mission", _launch_params())
    with db.get_db_immediate() as conn:
        task_id = launched["task_id"]
        if replacement is None:
            # A history reset can remove agent_tasks while retaining missions.
            conn.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        else:
            conn.execute(
                "UPDATE agent_tasks SET input_data=?,status='done',output_data=? WHERE id=?",
                (replacement, json.dumps({"verdict": "supported", "summary": "Unrelated findings"}), task_id),
            )
        assert brain_missions.has_skeptic_work(conn)
        assert brain_missions.sync_missions(conn) == 1
        assert not brain_missions.has_skeptic_work(conn)
        result = brain_missions.list_missions(conn)
        assert result["active_count"] == 0
        mission, = result["missions"]
        assert mission["state"] == "blocked" and mission["task_status"] is None
        assert "specialist task" in mission["conclusion"]
        assert "Unrelated findings" not in mission["conclusion"]
        assert tuple(conn.execute(
            "SELECT verdict,skeptic_status FROM brain_mission_memory WHERE mission_id=?", (launched["mission_id"],),
        ).fetchone()) == ("blocked", "not_applicable")


@pytest.mark.parametrize("flags", [{"paused": 1}, {"generation_paused": "on"}, {}])
def test_autonomous_missions_honor_the_effective_pause_after_an_upgrade(seeded_env: Path, flags: dict) -> None:
    db.kv_set("system_state", {"system_mode": "auto", **flags})
    db.kv_set("system_paused", not flags)
    state = system_pause.get_system_pause_state()
    assert state["paused"] or state["generation_paused"]
    result = _call_brain_tool("launch_research_mission", _launch_params())
    assert result["ok"] is False and "paused" in result["detail"]
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM agent_tasks").fetchone()


def test_guardrails_reject_paused_manual_budget_and_invalid_agent(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db.kv_set("system_state", {"system_mode": "manual", "paused": False, "generation_paused": False})
    res = _call_brain_tool("launch_research_mission", _launch_params())
    assert res["ok"] is False and "Full Auto" in res["detail"]

    db.kv_set("system_state", {"system_mode": "auto", "paused": True, "generation_paused": False})
    res = _call_brain_tool("launch_research_mission", _launch_params())
    assert res["ok"] is False and "paused" in res["detail"]

    db.kv_set("system_state", {"system_mode": "auto", "paused": False, "generation_paused": False})
    res = _call_brain_tool("launch_research_mission", _launch_params(assigned_agent="execution-trader"))
    assert res["ok"] is False and "not permitted" in res["detail"]

    monkeypatch.setattr(billing_guard, "check_daily_cost_cap", lambda: (False, "Daily LLM cost cap reached"))
    res = _call_brain_tool("launch_research_mission", _launch_params())
    assert res["ok"] is False and res["error"] == "budget_cap"


def test_conclude_tool_and_operator_api_routes(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORVEN_API_KEY", "fixture")
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "operator")
    launched = _call_brain_tool("launch_research_mission", _launch_params())
    mid = launched["mission_id"]

    app = FastAPI()
    app.include_router(router)
    with TestClient(app, headers={"x-api-key": "fixture"}) as client:
        assert client.get("/api/research/brain-missions").status_code == 401
        client.headers["x-operator-key"] = "operator"
        resp = client.get("/api/research/brain-missions")
        assert resp.status_code == 200
        body = resp.json()
        assert body["active_count"] == 1 and body["missions"][0]["id"] == mid

        # Cancel via operator endpoint also cancels pending linked task.
        cancelled = client.post(f"/api/research/brain-missions/{mid}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["mission"]["state"] == "cancelled"
        with db.get_db() as conn:
            tstatus = conn.execute("SELECT status FROM agent_tasks WHERE id=?", (launched["task_id"],)).fetchone()[0]
            assert tstatus == "cancelled"

    # Explicit conclude tool records contradicted verdict on a new mission.
    m2 = _call_brain_tool("launch_research_mission", _launch_params(
        title="DOGE mean reversion test", target_symbol="DOGE/USDT",
    ))
    verdict = _call_brain_tool("conclude_research_mission", {
        "mission_id": m2["mission_id"],
        "state": "contradicted",
        "conclusion": "Net return turned negative after 2x fees across all three regimes.",
    })
    assert verdict["ok"] is True and verdict["mission"]["state"] == "contradicted"
    with db.get_db() as conn:
        assert brain_missions.active_summary(conn)["active"] == 0


@pytest.mark.parametrize("status", ["paused_manual", "running", "interrupted"])
def test_cancelled_mission_cannot_resume_its_specialist_after_a_pause_or_restart(
    seeded_env: Path, status: str,
) -> None:
    from forven import lifecycle

    launch = _call_brain_tool("launch_research_mission", _launch_params())
    assert launch["ok"]
    if status == "paused_manual":
        system_pause.set_system_mode("manual")
    else:
        assert db.claim_pending_agent_tasks("quant-researcher")[0]["id"] == launch["task_id"]
        if status == "interrupted":
            lifecycle.mark_in_flight_tasks_interrupted()
    with db.get_db_immediate() as conn:
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=?", (launch["task_id"],)).fetchone()[0] == status
        result = brain_missions.cancel_mission(conn, launch["mission_id"])
        assert result["task_status"] == "cancelled"
    system_pause.set_system_mode("auto")
    assert lifecycle.resume_interrupted_tasks_on_startup() == 0
    assert not any(db.recover_dangling_runtime_tasks().values())
    assert db.claim_pending_agent_tasks("quant-researcher") == []


@pytest.mark.parametrize("state", ["cancelled", "blocked", "active"])
def test_transient_retry_sweep_only_resumes_specialists_on_active_missions(
    seeded_env: Path, state: str,
) -> None:
    launch = _call_brain_tool("launch_research_mission", _launch_params())
    assert launch["ok"]
    with db.get_db_immediate() as conn:
        conn.execute(
            """UPDATE agent_tasks SET status='failed', error='429 Too many requests',
               created_at=datetime('now','-2 hours'), completed_at=datetime('now','-1 hour') WHERE id=?""",
            (launch["task_id"],),
        )
        if state == "cancelled":
            brain_missions.cancel_mission(conn, launch["mission_id"])
        elif state == "blocked":
            assert brain_missions.sync_missions(conn) == 1
        mission = conn.execute("SELECT state FROM brain_research_missions WHERE id=?", (launch["mission_id"],))
        assert mission.fetchone()[0] == state
    assert db.recover_stale_running_tasks(stale_minutes=10)["agent_requeued"] == int(state == "active")
    with db.get_db() as conn:
        specialist = conn.execute("SELECT status FROM agent_tasks WHERE id=?", (launch["task_id"],))
        assert specialist.fetchone()[0] == ("pending" if state == "active" else "failed")


def _mock_ai_reviewer(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> list[dict]:
    packets = []
    monkeypatch.setattr("forven.auth.store.get_profile", lambda _: {"type": "oauth"})
    monkeypatch.setattr("forven.auth.store.get_token", lambda _: "eyJ.test.fixture")

    async def stream(model: str, **kwargs: object) -> AsyncIterator[dict]:
        assert kwargs["tools"] == []
        packets.append(json.loads(kwargs["messages"][0]["content"]))
        yield {
            "type": "done", "response_model": model, "truncated": False, "tool_calls": [],
            "text": json.dumps({"status": "reviewed", "notes": "The sample supports the limited conclusion."}),
            **overrides,
        }

    monkeypatch.setattr("forven.codex_responses.stream_responses", stream)
    return packets


def test_mission_memory_fts_and_skeptic_challenge(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORVEN_API_KEY", "fixture")
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "operator")
    packets = _mock_ai_reviewer(monkeypatch)

    m1 = _call_brain_tool("launch_research_mission", _launch_params(
        title="Funding reversal decay on SOL",
        category="hypothesis_test",
        target_symbol="SOL/USDT",
        target_timeframe="4h",
    ))
    _call_brain_tool("conclude_research_mission", {
        "mission_id": m1["mission_id"],
        "state": "contradicted",
        "conclusion": "Standalone funding reversals lost -4.2% net after 2x costs over 84 trades.",
    })

    m2 = _call_brain_tool("launch_research_mission", _launch_params(
        title="ETH volatility compression breakout",
        category="regime_coverage",
        target_symbol="ETH/USDT",
        target_timeframe="4h",
    ))
    _call_brain_tool("conclude_research_mission", {
        "mission_id": m2["mission_id"],
        "state": "completed",
        "conclusion": "Compression breakout improved sideways net return by +3.1% over 62 closed trades.",
    })

    # FTS5 search retrieves prior negative and positive findings.
    found = _call_brain_tool("search_mission_memory", {"q": "funding"})
    assert found["ok"] is True and found["total"] == 2 and found["pending_skeptic"] == 1
    assert len(found["items"]) == 1 and found["items"][0]["verdict"] == "contradicted"
    assert found["items"][0]["skeptic_status"] == "not_applicable"

    # Independent Skeptic challenge records reviewed status on the positive finding.
    challenged = _call_brain_tool("challenge_research_mission", {"mission_id": m2["mission_id"]})
    assert challenged["ok"] is True
    assert challenged["memory"]["skeptic_status"] == "reviewed"
    assert challenged["memory"]["skeptic_model"] == "gpt-6.2-sol"
    assert len(packets) == 1

    # Operator API exposes memory search and challenge route.
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, headers={"x-api-key": "fixture", "x-operator-key": "operator"}) as client:
        mem = client.get("/api/research/brain-memory?q=compression")
        assert mem.status_code == 200
        body = mem.json()
        assert body["pending_skeptic"] == 0 and body["items"][0]["mission_id"] == m2["mission_id"]

        recheck = client.post(f"/api/research/brain-missions/{m2['mission_id']}/challenge")
        assert recheck.status_code == 200 and recheck.json()["memory"]["skeptic_status"] == "reviewed"


def test_sync_missions_handles_done_and_blocked_task_statuses(seeded_env) -> None:
    from forven.db import get_db

    m_done = _call_brain_tool("launch_research_mission", _launch_params(
        title="DOGE directional exposure audit",
        category="portfolio_gap",
        target_symbol="DOGE/USDT",
    ))
    m_blocked = _call_brain_tool("launch_research_mission", _launch_params(
        title="AVAX liquidity audit",
        category="regime_coverage",
        target_symbol="AVAX/USDT",
    ))
    with get_db() as conn:
        conn.execute(
            "UPDATE agent_tasks SET status = 'done', output_data = ? WHERE id = ?",
            (json.dumps({"response": "Verdict: supported\nLive short exposure is concentrated in DOGE."}), m_done["task_id"]),
        )
        conn.execute(
            "UPDATE agent_tasks SET status = 'blocked', error = ? WHERE id = ?",
            ("Missing venue snapshot.", m_blocked["task_id"]),
        )

    listed = _call_brain_tool("list_research_missions", {"limit": 10})
    by_id = {m["id"]: m for m in listed["missions"]}
    assert by_id[m_done["mission_id"]]["state"] == "completed"
    assert "concentrated in DOGE" in (by_id[m_done["mission_id"]]["conclusion"] or "")
    assert by_id[m_blocked["mission_id"]]["state"] == "blocked"
    assert "Missing venue snapshot" in (by_id[m_blocked["mission_id"]]["conclusion"] or "")
    assert listed["active_count"] == 0

    mem = _call_brain_tool("search_mission_memory", {"q": "DOGE"})
    assert mem["ok"] is True and mem["total"] == 2 and mem["pending_skeptic"] == 1


def test_record_data_gap_tool_returns_validation_error_without_raising(seeded_env) -> None:
    from forven.agents.tools_research import _tool_record_data_gap

    out = json.loads(_tool_record_data_gap({
        "title": "Portfolio correlation snapshot",
        "category": "portfolio",
        "missing_dataset": "live_vs_paper_beta",
    }))
    assert out["ok"] is False
    assert "linked_hypothesis_id" in out["error"]


def _closed_finding(**overrides: str) -> str:
    launched = _call_brain_tool("launch_research_mission", _launch_params(**overrides))
    mid = launched["mission_id"]
    with db.get_db_immediate() as conn:
        conn.execute(
            "UPDATE agent_tasks SET status='reviewed', output_data=? WHERE id=?",
            (json.dumps({"verdict": "supported", "summary": "Pairwise correlation was 0.67 over 82 volatile trading days."}),
             launched["task_id"]),
        )
        assert brain_missions.sync_missions(conn, now="2026-01-01T00:00:00.000000+00:00") == 1
    return mid


@pytest.mark.parametrize("verdict", ["blocked", "contradicted", "cancelled"])
def test_skeptic_drops_superseded_pending_review(seeded_env: Path, verdict: str) -> None:
    mid = _closed_finding()
    with db.get_db_immediate() as conn:
        brain_missions.conclude_mission(conn, mid, state=verdict, conclusion="Insufficient data.")
        memory = brain_missions.search_memory(conn, sync=False)
        assert memory["pending_skeptic"] == 0
        assert memory["items"][0]["skeptic_status"] == "not_applicable"
        # Recreate the old completed -> revised bug on a pre-upgrade profile.
        conn.execute("UPDATE brain_mission_memory SET skeptic_status='pending'")
        assert brain_missions.claim_skeptic_review(conn) is None
        assert brain_missions.search_memory(conn)["pending_skeptic"] == 0
        with pytest.raises(brain_missions.BrainMissionError):
            brain_missions.claim_skeptic_review(conn, mid)


def test_idle_brain_reviews_once_without_open_dashboard(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import runtime_worker
    from forven.agents import tools_brain

    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "ensure_brain_keepalive", lambda: False)
    monkeypatch.setattr("forven.auth.store.get_profile", lambda _: {"type": "oauth"})
    monkeypatch.setattr("forven.auth.store.get_token", lambda _: "eyJ.test.fixture")
    calls = []

    async def stream(model: str, **kwargs: object) -> AsyncIterator[dict[str, str]]:
        calls.append(model)
        assert kwargs["tools"] == []
        assert "quant-researcher" not in json.dumps(kwargs["messages"])
        with db.get_db_immediate(timeout_seconds=0.1) as conn:
            assert brain_missions.search_memory(conn)["items"][0]["skeptic_status"] == "running"
        with pytest.raises(brain_missions.BrainMissionError, match="already running"):
            await tools_brain._run_skeptic_challenge(mid)
        yield {"type": "done", "response_model": model, "text": json.dumps({"status": "concern", "notes": "Missing the control group."})}

    monkeypatch.setattr("forven.codex_responses.stream_responses", stream)
    mid = _closed_finding()
    assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 0
    assert not asyncio.run(tools_brain.process_pending_skeptic_review())
    assert calls == ["gpt-6.2-sol"]
    with db.get_db_immediate() as conn:
        memory = brain_missions.search_memory(conn, q="control")
        assert memory["pending_skeptic"] == 0
        assert memory["items"][0]["skeptic_status"] == "concern"
        assert memory["items"][0]["skeptic_model"] == "gpt-6.2-sol"


def test_automatic_skeptic_respects_controls_and_backoff(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.agents import tools_brain

    mid = _closed_finding()
    run = tools_brain.process_pending_skeptic_review
    for mode, paused, generation in [("manual", False, False), ("auto", True, False), ("auto", False, True)]:
        db.kv_set("system_state", {"system_mode": mode, "paused": paused, "generation_paused": generation})
        assert not asyncio.run(run())
    db.kv_set("system_state", {"system_mode": "auto", "paused": False, "generation_paused": False})
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agents SET enabled=0 WHERE id='brain'")
    assert not asyncio.run(run())
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agents SET enabled=1 WHERE id='brain'")
    with monkeypatch.context() as patch:
        patch.setattr(billing_guard, "check_daily_cost_cap", lambda: (False, "cap reached"))
        assert not asyncio.run(run())
    with monkeypatch.context() as patch:
        patch.setenv("FORVEN_SUPERVISED_PAPER", "1")
        assert not asyncio.run(run())

    monkeypatch.setattr("forven.auth.store.get_profile", lambda _: {"type": "oauth"})
    monkeypatch.setattr("forven.auth.store.get_token", lambda _: "")
    for status in ("retrying", "failed"):
        with pytest.raises(brain_missions.BrainMissionError, match="unavailable"):
            asyncio.run(run())
        assert not asyncio.run(run())
        with db.get_db_immediate() as conn:
            item = brain_missions.search_memory(conn)["items"][0]
            assert item["skeptic_status"] == status and item["skeptic_model"] is None
            conn.execute("UPDATE brain_mission_memory SET updated_at='2026-01-01T00:00:00.000000+00:00'")
    assert not asyncio.run(run())
    _mock_ai_reviewer(monkeypatch)
    assert asyncio.run(tools_brain._run_skeptic_challenge(mid))["skeptic_status"] == "reviewed"


def test_skeptic_recovers_expired_claim_and_discards_late_results(seeded_env: Path) -> None:
    from datetime import datetime, timedelta, timezone

    mid = _closed_finding()
    clock = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with db.get_db_immediate() as conn:
        assert brain_missions.claim_skeptic_review(conn, now=clock) is None
        first = brain_missions.claim_skeptic_review(conn, now=clock + timedelta(minutes=2))
        assert first and first[0]["mission_id"] == mid
        assert brain_missions.claim_skeptic_review(conn, now=clock + timedelta(minutes=3)) is None
        second = brain_missions.claim_skeptic_review(conn, now=clock + timedelta(minutes=6))
        assert second and second[1] != first[1]
        with pytest.raises(brain_missions.BrainMissionError, match="expired"):
            brain_missions.record_skeptic_review(conn, mid, claim=first[1], status="reviewed", notes="Stale", model="gpt-6.2-sol")
        brain_missions.conclude_mission(conn, mid, state="inconclusive", conclusion="Sample not verified.")
        with pytest.raises(brain_missions.BrainMissionError, match="changed"):
            brain_missions.record_skeptic_review(conn, mid, claim=second[1], status="reviewed", notes="Late", model="gpt-6.2-sol")
        assert brain_missions.search_memory(conn)["items"][0]["skeptic_status"] == "pending"


@pytest.mark.parametrize("prior", ["concern", "reviewed"])
def test_requeue_rule_only_reviews_and_send_actual_findings(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch, prior: str,
) -> None:
    from forven.agents import tools_brain

    mid = _closed_finding()
    ledger = "=== TOOL EXECUTION LEDGER (ground truth) ===\n[FAILED] tool trace\n" + "=" * 45
    finding = "Blocked. 12 overlapping observations cannot establish correlation. Bearer " + "a" * 32
    with db.get_db_immediate() as conn:
        conn.execute(
            """UPDATE brain_mission_memory SET skeptic_status=?, skeptic_model='deterministic',
               skeptic_notes='oldassessment', conclusion=?""", (prior, ledger),
        )
        conn.execute(
            "UPDATE agent_tasks SET output_data=? WHERE id=(SELECT task_id FROM brain_mission_memory)",
            (json.dumps({"request": "hidden prompt", "response": ledger + "\n" + finding, "ai_trace": "private"}),),
        )
        assert brain_missions.has_skeptic_work(conn)
    packets = _mock_ai_reviewer(monkeypatch, text=json.dumps({
        "status": "concern", "notes": "Twelve overlapping observations do not establish independence.",
    }))
    assert asyncio.run(tools_brain.process_pending_skeptic_review())
    assert not asyncio.run(tools_brain.process_pending_skeptic_review())
    assert len(packets) == 1 and packets[0]["mission_id"] == mid
    assert packets[0]["tool_failure_reported"] is True
    assert "12 overlapping observations" in packets[0]["finding"]
    for excluded in ("hidden prompt", "private", "tool trace", "a" * 32, "oldassessment"):
        assert excluded not in json.dumps(packets)
    with db.get_db_immediate() as conn:
        item = brain_missions.search_memory(conn)["items"][0]
        assert item["skeptic_model"] == "gpt-6.2-sol"
        assert "Twelve" in item["skeptic_notes"] and item["skeptic_status"] == "concern"


@pytest.mark.parametrize("bad_response", [
    {"response_model": "unexpected"}, {"truncated": True}, {"tool_calls": [{"name": "any"}]},
    {"text": "no assessment"}, {"text": '{"status":"reviewed","notes":""}'},
])
def test_invalid_ai_response_never_counts_as_review(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch, bad_response: dict,
) -> None:
    from forven.agents import tools_brain

    mid = _closed_finding()
    _mock_ai_reviewer(monkeypatch, **bad_response)
    with pytest.raises(brain_missions.BrainMissionError, match="unavailable"):
        asyncio.run(tools_brain._run_skeptic_challenge(mid))
    with db.get_db_immediate() as conn:
        item = brain_missions.search_memory(conn)["items"][0]
        assert item["skeptic_status"] == "retrying"
        assert item["skeptic_notes"] is None and item["skeptic_model"] is None


@pytest.mark.parametrize("condition", ["offline", "capped"])
def test_held_or_missing_ai_route_cannot_produce_a_verdict(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch, condition: str,
) -> None:
    from forven.agents import tools_brain

    mid = _closed_finding()
    packets = _mock_ai_reviewer(monkeypatch)
    if condition == "offline":
        monkeypatch.setattr("forven.auth.store.get_profile", lambda _: {})
    else:
        monkeypatch.setattr(billing_guard, "get_daily_cost_cap", lambda: 1)
    with pytest.raises(brain_missions.BrainMissionError, match="unavailable"):
        asyncio.run(tools_brain._run_skeptic_challenge(mid))
    assert not packets
    with db.get_db_immediate() as conn:
        assert brain_missions.search_memory(conn)["items"][0]["skeptic_status"] == "retrying"


def _review_for_brain(**overrides: str) -> str:
    mid = _closed_finding(**overrides)
    with db.get_db_immediate() as conn:
        claim = brain_missions.claim_skeptic_review(conn, mid)
        assert claim
        brain_missions.record_skeptic_review(
            conn, mid, claim=claim[1], model="gpt-6.2-sol", status="concern",
            notes="Only 12 paired observations. The control window is missing.",
        )
    return mid


@pytest.mark.parametrize("damaged", ["{", "[]", "null", "invalid_answer"])
def test_unreadable_feedback_neither_replays_the_decision_nor_stalls_other_reviews(
    seeded_env: Path, damaged: str,
) -> None:
    from forven import runtime_worker
    from forven.research_missions import brain_feedback

    healthy = _review_for_brain()
    bad = _review_for_brain(title="Separate market study")
    with db.get_db_immediate() as conn:
        if damaged == "invalid_answer":
            row = conn.execute("SELECT * FROM brain_mission_memory WHERE mission_id=?", (bad,)).fetchone()
            damaged = json.dumps({"version": brain_feedback.version(row), "decision_id": 5, "answer": None})
        conn.execute("INSERT INTO kv(key,value) VALUES(?,?)", (brain_feedback.key(bad), damaged))
        items = brain_missions.search_memory(conn)["items"]
        entry = next(item for item in items if item["mission_id"] == bad)
        assert entry["brain_feedback"]["status"] == "blocked"
        assert bad in brain_feedback.brief(conn)
        assert not brain_feedback.requests(conn)

    runtime_worker._enqueue_skeptic_feedback()
    assert db.kv_get(brain_feedback.key(healthy))["task_id"]
    with db.get_db() as conn:
        assert not brain_feedback.candidate(conn)
        assert conn.execute("SELECT value FROM kv WHERE key=?", (brain_feedback.key(bad),)).fetchone()[0] == damaged


def _decision(mid: str, **changes: str) -> str:
    return json.dumps({
        "mission_id": mid, "disposition": "defer", "quote": "Only 12 paired observations.",
        "reason": "The small sample cannot distinguish chance overlap from correlation.",
        "effect": "Withhold reliance on the correlation estimate.",
        "evidence_source": "workspace:matched-sample.md",
        "next_step": "Check paired observations against a matched control window.",
        **changes,
    })


def test_brain_decision_and_evidence_follow_up(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import runtime_worker
    from forven.agents import runner
    from forven.research_missions import brain_feedback

    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "ensure_brain_keepalive", lambda: False)
    mid = _review_for_brain()
    other = _call_brain_tool("launch_research_mission", _launch_params(title="Related ETH window"))
    other_id = other["mission_id"]
    packets = []

    async def respond(provider: str, model: str, messages: list, system: str, **kwargs: object) -> tuple[str, dict]:
        assert kwargs["tools"] == [] and kwargs["agent_id"] == "brain"
        data = json.loads(messages[0]["content"])
        packets.append(data)
        assert data["mission_id"] == mid and "Only 12" in data["skeptic_notes"]
        if "prior_decision" in data:
            assert data["related_findings"][0]["mission_id"] == other_id
            return _decision(mid, reason=f"{other_id} still lacks the control window to estimate overlap."), {}
        return _decision(mid), {}

    monkeypatch.setattr(runner, "_call_with_tools", respond)
    with db.get_db_immediate() as conn:
        conn.execute("INSERT INTO tasks(type,status,payload) VALUES('brain_invoke','blocked','{}')")
    runtime_worker._enqueue_skeptic_feedback()
    runtime_worker._enqueue_skeptic_feedback()
    assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 1
    assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 0
    with db.get_db_immediate() as conn:
        item = brain_missions.search_memory(conn)["items"][0]
        first = item["brain_feedback"]
        assert first["status"] == "open" and first["decision_id"]
        assert first["answer"]["disposition"] == "defer"
        assert first["answer"]["effect"] in brain_feedback.brief(conn)
        public = brain_feedback.brief(conn, external=True)
        assert "defer" in public and "Only 12" not in public and mid not in public
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=?", (other["task_id"],)).fetchone()[0] == "pending"
        brain_missions.conclude_mission(
            conn, other_id, state="contradicted", conclusion="The recorded window is not comparable.",
        )
    assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 1
    assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 0
    assert len(packets) == 2
    with db.get_db_immediate() as conn:
        items = brain_missions.search_memory(conn)["items"]
        last = next(x for x in items if x["mission_id"] == mid)["brain_feedback"]
        assert last["previous_id"] == first["decision_id"] != last["decision_id"]
        saved = conn.execute("SELECT * FROM brain_decisions WHERE id=?", (last["decision_id"],)).fetchone()
        assert json.loads(saved["decision_json"])["answer"] == last["answer"]
        assert other_id in json.loads(saved["action_taken"])["response"]
        assert last["status"] == "open"
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 3
        assert last["evidence"][0]["status"] == "pending"
        assert last["evidence"][0]["assigned_agent"] == "quant-researcher"


@pytest.mark.parametrize("change", [
    {"quote": "This quote was invented."}, {"mission_id": "BM-wrong"},
    {"disposition": "limited_use"}, {"effect": "OK"}, {"next_step": ""},
])
def test_no_credit_for_unsubstantiated_feedback(change: dict) -> None:
    from forven.research_missions import brain_feedback

    packet = {"mission_id": "BM-test", "skeptic_status": "concern", "skeptic_notes": "Only 12 paired observations."}
    with pytest.raises(ValueError):
        brain_feedback.validate(packet, _decision("BM-test", **change))


def test_brain_feedback_rejects_stale_reply_and_honors_pause(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import runtime_worker
    from forven.agents import runner
    from forven.research_missions import brain_feedback

    mid = _review_for_brain()
    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "ensure_brain_keepalive", lambda: False)
    db.kv_set("system_state", {"system_mode": "auto", "paused": True})
    runtime_worker._enqueue_skeptic_feedback()
    assert not db.kv_get(brain_feedback.key(mid))
    db.kv_set("system_state", {"system_mode": "auto", "paused": False})
    with monkeypatch.context() as patch:
        patch.setattr(billing_guard, "check_daily_cost_cap", lambda: (False, "held"))
        runtime_worker._enqueue_skeptic_feedback()
        assert not db.kv_get(brain_feedback.key(mid))

    async def revise(*args: object, **kwargs: object) -> tuple[str, dict]:
        with db.get_db_immediate() as conn:
            brain_missions.conclude_mission(conn, mid, state="inconclusive", conclusion="Invalid inputs.")
        return _decision(mid), {}

    monkeypatch.setattr(runner, "_call_with_tools", revise)
    assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 1
    with db.get_db_immediate() as conn:
        assert not conn.execute("SELECT 1 FROM brain_decisions").fetchone()
        assert not brain_feedback.brief(conn)
        assert brain_missions.search_memory(conn)["items"][0]["brain_feedback"] is None
        assert conn.execute("SELECT status FROM tasks WHERE type='brain_invoke'").fetchone()[0] == "cancelled"


def test_invalid_brain_reply_gets_one_retry_and_no_decision(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from forven import runtime_worker
    from forven.agents import runner

    _review_for_brain()
    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "ensure_brain_keepalive", lambda: False)
    reply = AsyncMock(return_value=("Acknowledged.", {}))
    monkeypatch.setattr(runner, "_call_with_tools", reply)
    for expected in ("pending", "failed"):
        assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 1
        with db.get_db_immediate() as conn:
            assert not conn.execute("SELECT 1 FROM brain_decisions").fetchone()
            assert brain_missions.search_memory(conn)["items"][0]["brain_feedback"]["status"] == expected
            conn.execute("UPDATE tasks SET retry_at=NULL WHERE type='brain_invoke'")
    assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 0
    assert reply.await_count == 2


@pytest.mark.parametrize("source,channel", [
    ("operator_ui", ""), ("scheduler", ""), ("agent_callback", "delivery"), ("ui_chat", ""),
])
def test_skeptic_feedback_reaches_the_right_brain_context(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch, source: str, channel: str,
) -> None:
    from unittest.mock import AsyncMock

    from forven import brain, context, runtime_worker
    from forven.agents import runner

    mid = _review_for_brain()
    monkeypatch.setattr(context, "build_brain_context", lambda *_: "ordinary")
    monkeypatch.setattr(context, "build_chat_context", lambda: "private chat")
    monkeypatch.setattr(brain, "_get_completed_agent_tasks", lambda: [])
    monkeypatch.setattr(brain, "_get_pending_post_mortems", lambda: [])
    reply = AsyncMock(return_value=("No action.", {}))
    monkeypatch.setattr(runner, "_call_with_tools", reply)
    with db.get_db_immediate() as conn:
        payload = {"source": source, "channel": channel}
        if source == "agent_callback":
            payload["agent_task_id"] = conn.execute("SELECT task_id FROM brain_mission_memory").fetchone()[0]
            payload["agent_id"] = "quant-researcher"
            conn.execute("UPDATE agent_tasks SET status='done' WHERE id=?", (payload["agent_task_id"],))
        db.create_pending_task(conn, "brain_invoke", payload, source="user" if source in {"operator_ui","ui_chat"} else "system")
    task, = db.claim_pending_tasks("brain_invoke")
    assert asyncio.run(runtime_worker._run_brain_task(task)) == "No action."
    system = reply.await_args.args[3]
    assert ("SKEPTIC FEEDBACK" in system) == (source != "ui_chat")
    if channel or source == "ui_chat":
        assert "Only 12 paired" not in system and mid not in system
    else:
        assert "Only 12 paired" in system and mid in system


@pytest.mark.parametrize("repeat,category,agent", [
    (False, "correlation", "quant-researcher"),
    (False, "portfolio_gap", "risk-manager"),
    (True, "risk_investigation", "risk-manager"),
])
def test_automatic_evidence_loop_through_specialist_and_skeptic(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch, repeat: bool, category: str, agent: str,
) -> None:
    from unittest.mock import AsyncMock

    from forven import brain, reporter, runtime_worker
    from forven.agents import runner, tools_brain
    from forven.research_missions import brain_feedback
    from forven.workspace import write_workspace

    write_workspace("matched-sample.md", "52 matched control observations, 4h, ETH/USDT.")
    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "ensure_brain_keepalive", lambda: False)
    monkeypatch.setattr(brain_missions, "SKEPTIC_SETTLE_SECONDS", 0)
    monkeypatch.setattr(runner, "_provider_has_credentials", lambda _: True)
    monkeypatch.setattr(runner, "append_workspace", lambda *a: None)
    broadcast = AsyncMock()
    monkeypatch.setattr(reporter, "broadcast_agent_task", broadcast)
    mid = _review_for_brain(category=category)
    rounds: list[str] = []
    reports: list[dict] = []

    async def respond(provider: str, model: str, messages: list, system: str, **kwargs: object) -> tuple[str, dict]:
        if kwargs["agent_id"] == agent:
            assert "Read-only evidence collection" in system
            names = {t["name"] for t in kwargs["tools"]}
            assert names and names <= brain_feedback.EVIDENCE_TOOLS
            assert "matched control" in messages[0]["content"]
            assert "read_file" in names
            assert "52 matched" in await runner._execute_tool("read_file", {"path": "matched-sample.md"})
            return "Verdict: supported\nFound 52 matched control observations in the existing dataset.", {}
        assert kwargs["tools"] == []
        data = json.loads(messages[0]["content"])
        if data["mission_id"] == mid:
            return _decision(mid), {}
        request = data["evidence_request"]
        assert "52 matched" in data["finding"] and "Reassess" in system
        assert request == reports[-1]["evidence_request"]
        assert data["read_receipts"] == reports[-1]["read_receipts"]
        assert data["read_receipts"][0]["primary"] is (len(rounds) == 1)
        assert "52 matched" in data["read_receipts"][0]["excerpt"]
        assert request["round"] == len(rounds) and request["root_id"] == mid
        again = repeat and len(rounds) == 1
        return _decision(
            data["mission_id"], quote="52 matched controls were verified.",
            reason=f"{request['mission_id']} now has a matched control but lacks a regime split.",
            disposition="defer" if repeat else "limited_use", collect_more="yes" if again else "no",
            evidence_source="workspace:regimes.md",
            next_step="Compare the matched control against recorded regime labels.",
            effect="Use only the documented matched sample.",
        ), {}

    async def assess(packet: dict) -> tuple[str, str, str]:
        reports.append(packet)
        assert "52 matched" in packet["finding"] and packet["evidence_request"]["answer"]["next_step"]
        return "reviewed", "52 matched controls were verified. Check the regime split.", "gpt-6.2-sol"

    monkeypatch.setattr(runner, "_call_with_tools", respond)
    monkeypatch.setattr(tools_brain, "_assess_skeptic_packet", assess)

    def poll() -> int:
        return asyncio.run(runtime_worker.process_brain_tasks_once())

    assert poll() == 1
    for _ in range(2 if repeat else 1):
        assert poll() == poll() == 0
        task, = db.claim_pending_agent_tasks(agent)
        request = json.loads(task["input_data"])["evidence_request"]
        rounds.append(json.loads(task["input_data"])["brain_mission_id"])
        assert task["brain_decision_id"] == request["decision_id"]
        assert request["mission_id"] == (mid if len(rounds) == 1 else rounds[0])
        result = asyncio.run(runner.run_agent_task(
            {"id": agent, "name": agent, "model": "openai", "model_id": "gpt-6.2-sol"}, task,
        ))
        assert "52 matched" in result.get("response", ""), result
        assert not brain._get_completed_agent_tasks()
        broadcast.assert_not_awaited()
        assert poll() == 0
        assert reports[-1]["mission_id"] == rounds[-1]
        assert poll() == 1
    assert poll() == poll() == 0
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 1 + len(rounds)
        assert not conn.execute("SELECT 1 FROM agent_tasks WHERE status <> 'reviewed'").fetchone()
        assert conn.execute("SELECT count(*) FROM brain_decisions WHERE outcome_observed='completed'").fetchone()[0] == len(rounds)
        items = brain_missions.search_memory(conn)["items"]
        root = next(x for x in items if x["mission_id"] == mid)["brain_feedback"]
        assert root["answer"]["mission_id"] == rounds[-1]
        assert root["status"] == ("open" if repeat else "addressed")
        assert root["stopped"] == repeat
        assert [item["id"] for item in root["evidence"]] == rounds
        brief = brain_feedback.brief(conn)
        assert root["answer"]["effect"] in brief and "Withhold reliance" not in brief
        assert not brain_feedback.requests(conn)


def test_unlimited_launches_and_existing_daily_hold_resume(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from forven import runtime_worker
    from forven.agents import runner
    from forven.research_missions import brain_feedback

    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "ensure_brain_keepalive", lambda: False)
    mid = _review_for_brain()
    monkeypatch.setattr(runner, "_call_with_tools", AsyncMock(return_value=(_decision(mid), {})))
    assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 1
    key = brain_feedback.key(mid)
    state = db.kv_get(key)
    hold = "Daily mission limit reached. Resumes at 00:00 UTC."
    with db.kv_write_scope() as conn:
        db.kv_set(key, {**state, "waiting": hold})
        conn.execute(
            "UPDATE brain_decisions SET outcome_observed='held', action_taken=json_set(action_taken,'$.evidence_wait',?) "
            "WHERE id=?", (hold, state["decision_id"]),
        )
    for count in range(2, 8):
        result = _call_brain_tool("launch_research_mission", _launch_params(title=f"Study {count}"))
        assert result["ok"] and result["daily_used"] == count and result["max_daily"] is None
        with db.get_db_immediate() as conn:
            brain_missions.cancel_mission(conn, result["mission_id"])
    for _ in range(2):
        assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 0
    listed = _call_brain_tool("list_research_missions", {})
    assert listed["max_daily"] is None and listed["daily_used"] == 8
    assert listed["active_count"] == 1 and listed["max_concurrent"] == 3
    active, = [m for m in listed["missions"] if m["state"] == "active"]
    assert active["id"] == db.kv_get(key)["child_id"] and not db.kv_get(key)["waiting"]
    with db.get_db() as conn:
        decision = conn.execute("SELECT * FROM brain_decisions WHERE id=?", (state["decision_id"],)).fetchone()
        assert decision["outcome_observed"] == "dispatched"
        assert "evidence_wait" not in json.loads(decision["action_taken"])


def test_evidence_limits_pause_restart_and_cancel(seeded_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from forven import runtime_worker
    from forven.agents import runner
    from forven.research_missions import brain_feedback

    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "ensure_brain_keepalive", lambda: False)
    mid = _review_for_brain()
    monkeypatch.setattr(runner, "_call_with_tools", AsyncMock(return_value=(_decision(mid), {})))
    assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 1
    dispatch = runtime_worker._dispatch_evidence
    with monkeypatch.context() as limits:
        limits.setattr(brain_missions, "MAX_CONCURRENT_ACTIVE", 0)
        dispatch()
        assert "active mission slot" in db.kv_get(brain_feedback.key(mid))["waiting"]
        with db.get_db_immediate() as conn:
            conn.execute("UPDATE brain_decisions SET outcome_observed='no_action'")
        dispatch()
    with db.get_db() as conn:
        assert conn.execute("SELECT outcome_observed FROM brain_decisions").fetchone()[0] == "held"
    with monkeypatch.context() as limits:
        limits.setattr(billing_guard, "check_daily_cost_cap", lambda: (False, "over cap"))
        dispatch()
    with monkeypatch.context() as limits:
        limits.setattr(runtime_worker, "supervised_paper", lambda: True)
        dispatch()
    db.kv_set("system_state", {"system_mode": "auto", "generation_paused": True})
    dispatch()
    assert not db.kv_get(brain_feedback.key(mid)).get("child_id")
    db.kv_set("system_state", {"system_mode": "auto"})
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agents SET enabled=0 WHERE id='quant-researcher'")
    dispatch()
    assert "enabled" in db.kv_get(brain_feedback.key(mid))["waiting"]
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agents SET enabled=1 WHERE id='quant-researcher'")
    dispatch()
    dispatch()
    child = db.kv_get(brain_feedback.key(mid))["child_id"]
    with db.get_db_immediate() as conn:
        assert conn.execute("SELECT outcome_observed FROM brain_decisions").fetchone()[0] == "dispatched"
        brain_missions.conclude_mission(conn, child, state="cancelled", conclusion="Operator stopped.")
    dispatch()
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 2
        assert conn.execute("SELECT outcome_observed FROM brain_decisions").fetchone()[0] == "stopped"
        assert not brain_feedback.requests(conn)
        assert brain_missions.search_memory(conn)["items"][0]["brain_feedback"]["evidence"][0]["state"] == "cancelled"


def test_evidence_dispatch_race_and_superseded_parent(seeded_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import AsyncMock

    from forven import runtime_worker
    from forven.agents import runner
    from forven.research_missions import brain_feedback

    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "ensure_brain_keepalive", lambda: False)
    mid = _review_for_brain()
    reply = AsyncMock(return_value=(_decision(mid), {}))
    monkeypatch.setattr(runner, "_call_with_tools", reply)
    assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 1
    with ThreadPoolExecutor(max_workers=2) as pool:
        checks = [pool.submit(runtime_worker._dispatch_evidence) for _ in range(2)]
        for check in checks:
            check.result()
    with db.get_db_immediate() as conn:
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 2
        brain_missions.conclude_mission(conn, mid, state="inconclusive", conclusion="Withdrawn findings.")
    child, = db.claim_pending_agent_tasks("quant-researcher")
    result = asyncio.run(runner.run_agent_task({"id": "quant-researcher"}, child))
    assert result["completion_state"] == "incomplete" and "superseded" in result["reason"]
    reply.assert_awaited_once()
    with db.get_db() as conn:
        assert not brain_feedback.requests(conn)
        assert not brain_feedback.brief(conn)


def test_reassessment_requires_reads_and_honors_round_limit() -> None:
    from forven.research_missions import brain_feedback

    data = {"mission_id": "BM-child", "skeptic_status": "reviewed", "skeptic_notes": "Only 12 paired observations.",
            "evidence_request": {"mission_id": "BM-parent", "round": 2}, "read_receipts": []}
    reason = "BM-parent is still missing its original predeclared window."
    with pytest.raises(ValueError, match="Ungrounded"):
        brain_feedback.validate(data, _decision("BM-child", disposition="limited_use", collect_more="no", reason=reason))
    with pytest.raises(ValueError, match="reassessment"):
        brain_feedback.validate(data, _decision("BM-child", collect_more="yes", reason=reason))
    with pytest.raises(ValueError, match="reassessment"):
        brain_feedback.validate(data, _decision("BM-child", collect_more="no"))


@pytest.mark.parametrize(("report", "verdict"), [
    ("## Verdict: Inconclusive\nMeasured 12 overlapping days.", "inconclusive"),
    ("**Verdict: Blocked.** Missing venue snapshot.", "blocked"),
    ("## Outcome: **Blocked** No trace.", "blocked"),
    ("Verdict: contradicted\nObserved the opposite effect.", "contradicted"),
    ("No explicit verdict. A prior example said supported.", "inconclusive"),
])
def test_finished_task_keeps_research_outcome(seeded_env: Path, report: str, verdict: str) -> None:
    launch = _call_brain_tool("launch_research_mission", _launch_params())
    ledger = "=== TOOL EXECUTION LEDGER (ground truth) ===\n[ok] read\n" + "=" * 45 + "\n"
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agent_tasks SET status='done',output_data=? WHERE id=?",
                     (json.dumps({"response": ledger + report}), launch["task_id"]))
        item, = brain_missions.search_memory(conn)["items"]
        assert item["verdict"] == verdict
        assert item["skeptic_status"] == ("pending" if verdict == "inconclusive" else "not_applicable")
        assert conn.execute("SELECT status FROM agent_tasks").fetchone()[0] == "done"


def test_preflight_skips_missing_denied_and_repeated_evidence(seeded_env: Path) -> None:
    from forven.workspace import write_workspace

    def launch(source: str, **extras: str) -> dict:
        return _call_brain_tool("launch_research_mission", _launch_params(evidence_source=source, **extras))

    for source in ("", "unavailable", "workspace:missing.md", "workspace:../outside", "result:missing",
                   "returns:BTC/USDT,ETH/USDT@4h", "trades:open", "strategy:S00000"):
        assert not launch(source)["ok"]
    with db.get_db_immediate() as conn:
        assert not conn.execute("SELECT 1 FROM agent_tasks").fetchone()
        conn.execute("INSERT INTO agent_toolset_overrides(agent_id,context,tool_name,enabled) "
                     "VALUES ('quant-researcher','research','read_file',0)")
    assert not launch("workspace:initial.md")["ok"]
    with db.get_db_immediate() as conn:
        conn.execute("DELETE FROM agent_toolset_overrides WHERE tool_name='read_file'")
    first = launch("workspace:initial.md")
    assert _call_brain_tool("conclude_research_mission", {
        "mission_id": first["mission_id"], "state": "blocked", "conclusion": "Missing venue snapshot.",
    })["ok"]
    assert "new evidence" in launch("workspace:initial.md", title="Reworded request")["detail"]
    write_workspace("initial.md", "New independently observed venue snapshot.")
    assert launch("workspace:initial.md")["ok"]


@pytest.mark.parametrize(("source", "wait"), [
    ("workspace:initial.md", "new evidence"), ("workspace:missing.md", "missing"),
])
def test_legacy_inconclusive_auto_review_hold_and_resume(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch, source: str, wait: str,
) -> None:
    from forven import runtime_worker
    from forven.agents import runner, tools_brain
    from forven.research_missions import brain_feedback
    from forven.workspace import write_workspace

    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "ensure_brain_keepalive", lambda: False)
    monkeypatch.setattr(brain_missions, "SKEPTIC_SETTLE_SECONDS", 0)
    mid = _closed_finding()
    with db.get_db_immediate() as conn:
        brain_missions.conclude_mission(conn, mid, state="inconclusive", conclusion="Measured too few controls.")
        conn.execute("UPDATE brain_mission_memory SET skeptic_status='not_applicable'")
        assert brain_missions.has_skeptic_work(conn)
    calls = []

    async def review(packet: dict) -> tuple[str, str, str]:
        assert packet["verdict"] == "inconclusive"
        calls.append("skeptic")
        return "reviewed", "Only 12 paired observations. Need more controls.", "gpt-6.2-sol"

    async def decide(provider: str, model: str, messages: list, system: str, **kwargs: object) -> tuple[str, dict]:
        packet = json.loads(messages[0]["content"])
        assert packet["verdict"] == "inconclusive" and "evidence_source" in system
        with pytest.raises(ValueError, match="Ungrounded"):
            brain_feedback.validate(packet, _decision(mid, disposition="limited_use"))
        calls.append("brain")
        return _decision(mid, evidence_source=source), {}

    monkeypatch.setattr(tools_brain, "_assess_skeptic_packet", review)
    monkeypatch.setattr(runner, "_call_with_tools", decide)
    for _ in range(4):
        asyncio.run(runtime_worker.process_brain_tasks_once())
    assert calls == ["skeptic", "brain"]
    key = brain_feedback.key(mid)
    assert wait in db.kv_get(key)["waiting"]
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 1
    write_workspace(source.removeprefix("workspace:"), "Updated sample with 52 controls.")
    for _ in range(2):
        asyncio.run(runtime_worker.process_brain_tasks_once())
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 2
        assert conn.execute("SELECT outcome_observed FROM brain_decisions").fetchone()[0] == "dispatched"
        assert db.kv_get(key)["child_id"]
    assert calls == ["skeptic", "brain"]


def test_real_lake_returns_and_holdout(seeded_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np
    import pandas as pd

    from forven import data, research_contract

    monkeypatch.setattr(data, "DATA_DIR", seeded_env.parent / "candles")
    times = pd.date_range("2024-01-01", periods=1510, freq="4h", tz="UTC")
    cutoff = times[1500] + pd.Timedelta(hours=2)
    monkeypatch.setattr(research_contract, "research_read_cutoff", lambda: cutoff)
    symbols = ["BTC/USDT", "ETH/USDT", "XRP/USDT", "DOGE/USDT"]
    for idx, symbol in enumerate(symbols):
        price = 10 + np.arange(len(times)) * 0.1
        price[1500:] = 999999.0
        frame = pd.DataFrame(dict(timestamp=times, open=price, high=price, low=price, close=price, volume=10))
        if idx == 1:
            frame = frame.drop(50)
        path = data.parquet_path(symbol, "4h")
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(path, index=False)
    result = _call_brain_tool("launch_research_mission", _launch_params(
        evidence_source="returns:" + ",".join(symbols) + "@4h",
    ))
    assert result["ok"], result
    with db.get_db() as conn:
        display = conn.execute("SELECT display_id FROM agent_tasks WHERE id=?", (result["task_id"],)).fetchone()[0]
    tokens = agent_context.set_tool_context("quant-researcher", display, tools_context="research")
    try:
        raw = asyncio.run(tool_registry.execute_tool("analyze_local_returns", {"symbols": symbols, "timeframe": "4h"}))
        assert len(raw) < 5000
        report = json.loads(raw)
        from forven.research_missions import brain_feedback

        packet = {}
        link = {"answer": {"evidence_source": "returns:" + ",".join(symbols) + "@4h"}}
        with db.get_db() as conn:
            brain_feedback.add_request(conn, packet, link, result["task_id"])
            assert packet["read_receipts"][0]["primary"]
            link["answer"]["evidence_source"] = "returns:ETH/USDT,BTC/USDT@1h"
            brain_feedback.add_request(conn, packet, link, result["task_id"])
            assert not packet["read_receipts"][0]["primary"]
        assert report["aligned_returns"] == 1497, report
        assert report["last_return_bar"] == times[1499].isoformat()
        assert list(report["pearson"].values()) == [1.0] * 6
        assert report["joint_upper_5pct_count"] == 75
        assert sum(row["discontinuities"] for row in report["coverage"].values()) == 1
        assert "blocked" in asyncio.run(tool_registry.execute_tool(
            "analyze_local_returns", {"symbols": ["BTC/USDT", "BTC-USDT"], "timeframe": "4h"},
        ))
    finally:
        agent_context.reset_tool_context(tokens)


def test_result_evidence_is_exact_and_respects_cutoff(seeded_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import pandas as pd

    from forven import research_contract
    from forven.agents.tools_core import _tool_get_result_evidence

    monkeypatch.setattr(research_contract, "research_read_cutoff", lambda: pd.Timestamp("2025-01-01", tz="UTC"))
    with db.get_db_immediate() as conn:
        conn.execute("INSERT INTO strategies(id,name) VALUES('S1','Test')")
        for rid, end in (("eligible", "2024-01-01"), ("future", "2025-01-02"), ("unknown", None)):
            conn.execute("INSERT INTO backtest_results(result_id,strategy_id,end_date,metrics_json) "
                         "VALUES(?,'S1',?,?)", (rid, end, json.dumps({
                             "in_sample": {"total_trades": 17}, "raw_private": "omitted",
                         })))
        conn.execute("UPDATE backtest_results SET config_json=? WHERE result_id='eligible'", (json.dumps({
            "whole_window": True, "job_id": "bt_fixture", "data_identity": {"source": "fixture"},
            "params": {"private": "omitted"},
        }),))
    assert _call_brain_tool("launch_research_mission", _launch_params(evidence_source="result:eligible"))["ok"]
    result = json.loads(_tool_get_result_evidence("eligible"))
    assert result["strategy_id"] == "S1" and result["reported_metrics"] == {"in_sample": {"total_trades": 17}}
    assert "omitted" not in str(result)
    assert result["whole_window"] and result["job_id"] == "bt_fixture" and result["source"] == "fixture"
    for rid in ("unknown", "future", "missing"):
        assert "blocked" in _tool_get_result_evidence(rid)


def test_reconsider_missing_split_only_for_exact_accessible_job(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import runtime_worker
    from forven.agents import runner
    from forven.research_missions import brain_feedback

    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "ensure_brain_keepalive", lambda: False)
    mid = _closed_finding(category="data_audit")
    with db.get_db_immediate() as conn:
        brain_missions.conclude_mission(conn, mid, state="inconclusive",
                                       conclusion="S123-ada-1234 (bt_123) has no reported split boundaries.")
        claim = brain_missions.claim_skeptic_review(conn, mid)
        brain_missions.record_skeptic_review(
            conn, mid, claim=claim[1], model="gpt-6.2-sol", status="reviewed",
            notes="Only 12 paired observations. Check the job mode and split boundaries.",
        )

    turns = []

    async def decide(provider: str, model: str, messages: list, system: str, **kwargs: object) -> tuple[str, dict]:
        packet = json.loads(messages[0]["content"])
        turns.append(packet)
        if len(turns) == 1:
            assert "receipt_offer" not in packet
            return _decision(mid, disposition="exclude", evidence_source="unavailable",
                             next_step="Get the missing split configuration for bt_123."), {}
        offer = packet["receipt_offer"]
        assert offer["job_id"] == "bt_123" and offer["source"] == "result:S123-ada-1234"
        assert "whole_window" in offer["available_fields"] and "private" not in str(offer)
        assert packet["prior_decision"]["disposition"] == "exclude"
        return _decision(mid, evidence_source=offer["source"],
                         next_step="Read the stored whole-window flag and compare both split counts."), {}

    monkeypatch.setattr(runner, "_call_with_tools", decide)
    assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 1
    key = brain_feedback.key(mid)
    original = db.kv_get(key)["decision_id"]
    with db.get_db_immediate() as conn:
        conn.execute("INSERT INTO strategies(id,name) VALUES('S123','Test')")
        conn.execute("INSERT INTO backtest_results(result_id,strategy_id,end_date,metrics_json,config_json) "
                     "VALUES('S123-ada-1234','S123','2024-01-01',?,?)", (
                         json.dumps({"total_trades": 12}),
                         json.dumps({"whole_window": True, "job_id": "bt_wrong", "private": "omitted"}),
                     ))
    assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 0
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE backtest_results SET config_json=json_set(config_json,'$.job_id','bt_123')")
    assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 1
    for _ in range(2):
        assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 0
    state = db.kv_get(key)
    assert len(turns) == 2 and state["previous_id"] == original and state["child_id"]
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0] == 2


def _blocked_mission(report: str, **params: str) -> str:
    launch = _call_brain_tool("launch_research_mission", _launch_params(**params))
    assert launch["ok"], launch
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agent_tasks SET status='done', output_data=? WHERE id=?",
                     (json.dumps({"response": "Verdict: blocked\n" + report}), launch["task_id"]))
        assert brain_missions.sync_missions(conn) == 1
    return launch["mission_id"]


def _checkpointed_specialist(*, close: bool) -> tuple[str, int]:
    launch = _call_brain_tool("launch_research_mission", _launch_params(
        assigned_agent="risk-manager", category="portfolio_gap",
    ))
    task, = db.claim_pending_agent_tasks("risk-manager")
    tid = task["id"]
    db.kv_set(db.agent_checkpoint_key(tid), {
        "messages": [{"role": "user", "content": "Check the marks."}], "inflight": False,
    })
    with db.get_db_immediate() as conn:
        conn.execute(
            "UPDATE agent_tasks SET status='blocked', completed_at=datetime('now'), output_data=? WHERE id=?",
            (json.dumps({"completion_state": "incomplete", "response": "No marks yet."}), tid),
        )
        if close:
            assert brain_missions.sync_missions(conn) == 1
    return launch["mission_id"], tid


@pytest.mark.parametrize("dispatch_first", [False, True])
def test_closed_checkpoint_and_revisit_cannot_both_run(seeded_env: Path, dispatch_first: bool) -> None:
    from fastapi import HTTPException

    from forven import runtime_worker
    from forven.api_domains import agents_fleet, tasks
    from forven.research_missions import brain_feedback
    from forven.routers.tasks import resume_agent_task
    from forven.workspace import write_workspace

    mid, tid = _checkpointed_specialist(close=True)
    write_workspace("initial.md", "New mark evidence.")
    if dispatch_first:
        runtime_worker._dispatch_evidence()
    with pytest.raises(HTTPException) as exc:
        resume_agent_task(tid)
    assert exc.value.status_code == 409 and "closed" in exc.value.detail
    blocked, = tasks.get_task_containers(status="blocked")["tasks"]
    assert blocked["brain_mission_hold"] == exc.value.detail
    assert agents_fleet.build_fleet()["totals"]["blocked_resumable"] == 0
    runtime_worker._dispatch_evidence()
    child, = db.claim_pending_agent_tasks("risk-manager")
    assert child["id"] != tid and child["id"] == db.kv_get(brain_feedback.revisit_key(mid))["task_id"]
    assert db.kv_get(db.agent_checkpoint_key(tid))["messages"]
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()[0] == "blocked"
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 2


def test_open_assignment_can_still_resume_its_safe_checkpoint(seeded_env: Path) -> None:
    from forven.api_domains import agents_fleet, tasks
    from forven.hypotheses import record_mission_data_gap
    from forven.routers.tasks import resume_agent_task

    mid, tid = _checkpointed_specialist(close=False)
    blocked, = tasks.get_task_containers(status="blocked")["tasks"]
    assert "brain_mission_hold" not in blocked
    assert agents_fleet.build_fleet()["totals"]["blocked_resumable"] == 1
    assert resume_agent_task(tid)["status"] == "pending"
    original, = db.claim_pending_agent_tasks("risk-manager")
    assert original["id"] == tid
    with db.get_db_immediate() as conn:
        gap = record_mission_data_gap(conn, task_id=tid, agent_id="risk-manager", params=_portfolio_gap())
        assert gap["linked_mission_id"] == mid
        conn.execute("UPDATE agent_tasks SET status='done', output_data=? WHERE id=?",
                     (json.dumps({"response": "Verdict: inconclusive\nMissing marks."}), tid))
        item, = brain_missions.search_memory(conn)["items"]
        assert item["verdict"] == "inconclusive" and item["data_gap_ids"] == [gap["id"]]


@pytest.mark.parametrize("dispatch", ["queue", "direct", "already_claimed", "child_already_queued"])
def test_upgrade_parks_a_requeued_closed_assignment_before_dispatch(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch, dispatch: str,
) -> None:
    from forven import runtime_worker
    from forven.agents import runner
    from forven.research_missions import brain_feedback
    from forven.workspace import write_workspace

    mid, tid = _checkpointed_specialist(close=True)
    write_workspace("initial.md", "New mark evidence.")
    if dispatch == "child_already_queued":
        runtime_worker._dispatch_evidence()
        assert db.kv_get(brain_feedback.revisit_key(mid))["child_id"]
    with db.get_db_immediate() as conn:
        if dispatch == "already_claimed":
            conn.execute("UPDATE agent_tasks SET status='running', completed_at=NULL WHERE id=?", (tid,))
        else:
            conn.execute("UPDATE agent_tasks SET status='pending', started_at=NULL, completed_at=NULL WHERE id=?", (tid,))
        stale = dict(conn.execute("SELECT * FROM agent_tasks WHERE id=?", (tid,)).fetchone())
    runtime_worker._dispatch_evidence()
    if dispatch != "child_already_queued":
        assert not db.kv_get(brain_feedback.revisit_key(mid))
    if dispatch in {"direct", "already_claimed"}:
        if dispatch == "already_claimed":
            stale["_queue_claim"] = stale["started_at"]
        monkeypatch.setattr(runner, "_run_claimed_agent_task", lambda *args: pytest.fail("Model work attempted"))
        result = asyncio.run(runner.run_agent_task({"id": "risk-manager"}, stale))
        assert result["stale_claim"] and "closed" in result["error"]
    elif dispatch == "child_already_queued":
        child, = db.claim_pending_agent_tasks("risk-manager", limit=1)
    else:
        assert not db.claim_pending_agent_tasks("risk-manager")
    with db.get_db() as conn:
        original = conn.execute("SELECT * FROM agent_tasks WHERE id=?", (tid,)).fetchone()
        assert original["status"] == "blocked" and "closed" in original["error"]
        assert original["output_data"] == stale["output_data"]
    assert db.kv_get(db.agent_checkpoint_key(tid))["messages"]
    runtime_worker._dispatch_evidence()
    if dispatch != "child_already_queued":
        child, = db.claim_pending_agent_tasks("risk-manager")
    assert child["id"] != tid and child["id"] == db.kv_get(brain_feedback.revisit_key(mid))["task_id"]
    assert not db.claim_pending_agent_tasks("risk-manager")


def test_blocked_watch_rechecks_requested_source_and_decides(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import AsyncMock

    from forven import reporter, runtime_worker
    from forven.agents import runner, tools_brain
    from forven.research_missions import brain_feedback
    from forven.workspace import write_workspace

    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "ensure_brain_keepalive", lambda: False)
    monkeypatch.setattr(brain_missions, "SKEPTIC_SETTLE_SECONDS", 0)
    monkeypatch.setattr(runner, "_provider_has_credentials", lambda _: True)
    monkeypatch.setattr(runner, "append_workspace", lambda *a: None)
    monkeypatch.setattr(reporter, "broadcast_agent_task", AsyncMock())
    mid = _blocked_mission("No controls.\nBlocked on: workspace:controls.md")
    key = brain_feedback.revisit_key(mid)
    poll = runtime_worker.process_brain_tasks_once
    assert asyncio.run(poll()) == 0
    write_workspace("initial.md", "An unrelated edit to the original primary source.")
    assert asyncio.run(poll()) == 0
    assert "missing" in db.kv_get(key)["waiting"]
    write_workspace("controls.md", "52 independent control observations.")
    db.kv_set("system_state", {"system_mode": "auto", "paused": True})
    assert asyncio.run(poll()) == 0
    db.kv_set("system_state", {"system_mode": "auto"})
    with db.get_db_immediate() as conn:
        conn.execute("INSERT INTO agent_toolset_overrides(agent_id,context,tool_name,enabled) "
                     "VALUES ('quant-researcher','research','read_file',0)")
    runtime_worker._dispatch_evidence()
    assert "unavailable" in db.kv_get(key)["waiting"]
    with db.get_db_immediate() as conn:
        conn.execute("DELETE FROM agent_toolset_overrides WHERE tool_name='read_file'")
    with monkeypatch.context() as limits:
        limits.setattr(billing_guard, "check_daily_cost_cap", lambda: (False, "over cap"))
        runtime_worker._dispatch_evidence()
    with monkeypatch.context() as limits:
        limits.setattr(brain_missions, "MAX_CONCURRENT_ACTIVE", 0)
        runtime_worker._dispatch_evidence()
        assert "slot" in db.kv_get(key)["waiting"]
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 1
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(runtime_worker._dispatch_evidence) for _ in range(2)]
        for job in jobs:
            job.result()
    child = db.kv_get(key)["child_id"]
    task, = db.claim_pending_agent_tasks("quant-researcher")
    assert json.loads(task["input_data"])["brain_mission_id"] == child

    async def respond(provider: str, model: str, messages: list, system: str, **kwargs: object) -> tuple[str, dict]:
        if kwargs["agent_id"] == "quant-researcher":
            assert "Read-only evidence collection" in system
            assert {t["name"] for t in kwargs["tools"]} <= brain_feedback.EVIDENCE_TOOLS
            assert "52 independent" in await runner._execute_tool("read_file", {"path": "controls.md"})
            return "Verdict: supported\n52 independent control observations.", {}
        data = json.loads(messages[0]["content"])
        assert data["evidence_request"]["mission_id"] == mid
        assert data["read_receipts"][0]["primary"]
        return _decision(child, disposition="limited_use", collect_more="no",
                         reason=f"{mid} now has the independently recorded control observations.",
                         effect="Use only the matched control sample."), {}

    async def assess(packet: dict) -> tuple[str, str, str]:
        assert packet["evidence_request"]["revisit"] and "No controls" in packet["evidence_request"]["blocked_reason"]
        return "reviewed", "Only 12 paired observations. Controls now present.", "gpt-6.2-sol"

    monkeypatch.setattr(runner, "_call_with_tools", respond)
    monkeypatch.setattr(tools_brain, "_assess_skeptic_packet", assess)
    result = asyncio.run(runner.run_agent_task(
        {"id": "quant-researcher", "model": "openai", "model_id": "gpt-6.2-sol"}, task,
    ))
    assert "52 independent" in result.get("response", ""), result
    assert asyncio.run(poll()) == 0
    assert asyncio.run(poll()) == 1
    write_workspace("controls.md", "More observations after resolution.")
    assert asyncio.run(poll()) == 0
    with db.get_db() as conn:
        items = {r["mission_id"]: r for r in brain_missions.search_memory(conn, sync=False)["items"]}
        assert set(items) == {mid, child}
        assert items[mid]["verdict"] == "blocked" and items[mid]["revisit"]["child_id"] == child
        assert items[child]["revisit"]["previous_id"] == mid
        assert items[child]["brain_feedback"]["answer"]["disposition"] == "limited_use"
        assert "Use only the matched" in brain_feedback.brief(conn)


def test_blocked_followup_waits_for_complete_permitted_window(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from forven import runtime_worker
    from forven.agents import runner, tools_core
    from forven.research_missions import brain_feedback

    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "ensure_brain_keepalive", lambda: False)
    mid = _review_for_brain()
    source = "returns:DOGE/USDT,XRP/USDT,ADA/USDT@4h"
    answer = _decision(mid, evidence_source=source, next_step="Verify candles complete by 2025-01-01 07:54:29 UTC.")
    monkeypatch.setattr(runner, "_call_with_tools", AsyncMock(return_value=(answer, {})))
    assert asyncio.run(runtime_worker.process_brain_tasks_once()) == 1
    market = {"last_return_bar": "2024-09-30T20:00:00+00:00", "holdout_cutoff": "2024-10-01T00:00:00+00:00",
              "timeframe": "4h", "sample_id": "old"}
    monkeypatch.setattr(tools_core, "_market_returns", lambda *_: market)
    dispatch = runtime_worker._dispatch_evidence
    dispatch()
    blocked = db.kv_get(brain_feedback.key(mid))["child_id"]
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agent_tasks SET status='done',output_data=? WHERE id="
                     "(SELECT task_id FROM brain_research_missions WHERE id=?)",
                     (json.dumps({"response": "Verdict: blocked\nCutoff insufficient."}), blocked))
        brain_missions.sync_missions(conn)
    key = brain_feedback.revisit_key(blocked)
    dispatch()
    assert "permitted" in db.kv_get(key)["waiting"]
    market.update(sample_id="changed", holdout_cutoff="2025-01-01T00:00:00+00:00")
    dispatch()
    assert not db.kv_get(key).get("child_id")
    market.update(holdout_cutoff="2025-04-01T00:00:00+00:00", last_return_bar="2024-12-31T20:00:00+00:00")
    dispatch()
    assert "aligned" in db.kv_get(key)["waiting"]
    market.update(last_return_bar="2025-01-01T00:00:00+00:00", sample_id="ready")
    dispatch()
    retry = db.kv_get(key)["child_id"]
    with db.get_db_immediate() as conn:
        request = brain_feedback.parent(conn, retry)
        assert request["round"] == 2 and request["root_id"] == mid
        assert brain_feedback.current_parent(conn, retry, request)
        original = next(x for x in brain_missions.search_memory(conn)["items"] if x["mission_id"] == mid)
        assert [x["id"] for x in original["brain_feedback"]["evidence"]] == [blocked, retry]
        brain_missions.conclude_mission(conn, retry, state="blocked", conclusion="Need another sample.")
    market.update(sample_id="newer")
    dispatch()
    assert "limit" in db.kv_get(brain_feedback.revisit_key(retry))["stopped"]
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 3


def test_blocked_unchanged_missing_and_cancelled_do_not_loop(seeded_env: Path) -> None:
    from forven import runtime_worker
    from forven.research_missions import brain_feedback
    from forven.workspace import write_workspace

    dispatch = runtime_worker._dispatch_evidence
    mid = _blocked_mission("Additional observations are required.")
    key = brain_feedback.revisit_key(mid)
    dispatch()
    assert "new evidence" in db.kv_get(key)["waiting"]
    write_workspace("initial.md", "Additional observations.")
    dispatch()
    child = db.kv_get(key)["child_id"]
    with db.get_db_immediate() as conn:
        brain_missions.cancel_mission(conn, child)
    write_workspace("initial.md", "Still more data after cancellation.")
    dispatch()
    manual = _blocked_mission("Blocked on: unavailable", title="Exchange verification", target_symbol="DOGE/USDT")
    dispatch()
    assert "operator" in db.kv_get(brain_feedback.revisit_key(manual))["stopped"]
    dispatch()
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 3


def test_blocked_watch_stops_when_the_same_question_was_relaunched(seeded_env: Path) -> None:
    from forven import runtime_worker
    from forven.research_missions import brain_feedback
    from forven.workspace import write_workspace

    mid = _blocked_mission("Blocked on: workspace:controls.md")
    runtime_worker._dispatch_evidence()
    replacement = _call_brain_tool("launch_research_mission", _launch_params(evidence_source="workspace:regimes.md"))
    assert replacement["ok"], replacement
    write_workspace("controls.md", "New control data.")
    runtime_worker._dispatch_evidence()
    assert "superseded" in db.kv_get(brain_feedback.revisit_key(mid))["stopped"]
    with db.get_db_immediate() as conn:
        brain_missions.cancel_mission(conn, replacement["mission_id"])
    runtime_worker._dispatch_evidence()
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 2


def test_blocked_watch_does_not_substitute_data_after_the_requested_window() -> None:
    from forven.research_missions import mission_evidence

    end = mission_evidence.required_through("Required through: 2025-01-01 07:54:29 utc")
    assert end == "2025-01-01T07:54:29+00:00"
    with pytest.raises(ValueError, match="aligned"):
        mission_evidence.require_window({
            "timeframe": "4h", "first_return_bar": "2025-01-01T04:00:00+00:00",
            "last_return_bar": "2025-04-01T04:00:00+00:00",
        }, end)
    with pytest.raises(ValueError, match="Invalid"):
        mission_evidence.required_through("Required through: unknown")


@pytest.mark.parametrize("damaged", ["", "{", "[]", "{}", '{"round":"2"}'])
def test_unreadable_evidence_parent_cannot_restart_or_block_unrelated_reviews(
    seeded_env: Path, damaged: str,
) -> None:
    from forven import runtime_worker
    from forven.research_missions import brain_feedback

    healthy = _review_for_brain()
    bad = _review_for_brain(title="Distinct study with a damaged parent link")
    key = brain_feedback.parent_key(bad)
    with db.get_db_immediate() as conn:
        conn.execute("INSERT INTO kv(key,value) VALUES(?,?)", (key, damaged))
        assert brain_feedback.candidate(conn)[0] == healthy
        assert not brain_feedback.requests(conn)
        assert healthy in brain_feedback.brief(conn) and bad in brain_feedback.brief(conn)
        damaged_item = next(item for item in brain_missions.search_memory(conn)["items"] if item["mission_id"] == bad)
        assert damaged_item["brain_feedback"]["status"] == "blocked"
    runtime_worker._enqueue_skeptic_feedback()
    assert db.kv_get(brain_feedback.key(healthy))["task_id"]
    with db.get_db() as conn:
        assert not brain_feedback.candidate(conn)
        assert conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()[0] == damaged


@pytest.mark.parametrize("field", ["watch", "parent"])
@pytest.mark.parametrize("damaged", ["{", "[]", '{"child_id":["old"]}'])
def test_unreadable_evidence_watch_does_not_repeat_or_stall_other_rechecks(
    seeded_env: Path, damaged: str, field: str,
) -> None:
    from forven import runtime_worker
    from forven.research_missions import brain_feedback

    bad = _blocked_mission("More observations required.")
    healthy = _blocked_mission("Blocked on: unavailable", title="Exchange verification", target_symbol="DOGE/USDT")
    bad_key = brain_feedback.revisit_key(bad) if field == "watch" else brain_feedback.parent_key(bad)
    with db.get_db_immediate() as conn:
        conn.execute("INSERT INTO kv(key,value) VALUES(?,?)", (bad_key, damaged))
        assert [row["mission_id"] for row, _, _ in brain_feedback.blocked_requests(conn)] == [healthy]
        items = brain_missions.search_memory(conn)["items"]
        assert len(items) == 2
        assert "unreadable" in next(item for item in items if item["mission_id"] == bad)["revisit"]["waiting"]
    runtime_worker._dispatch_evidence()
    assert "operator" in db.kv_get(brain_feedback.revisit_key(healthy))["stopped"]
    with db.get_db() as conn:
        assert not brain_feedback.blocked_requests(conn)
        assert conn.execute("SELECT value FROM kv WHERE key=?", (bad_key,)).fetchone()[0] == damaged
        assert conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0] == 2


def test_unreadable_evidence_parent_cannot_stall_sync_or_skeptic_claims(seeded_env: Path) -> None:
    from datetime import datetime, timedelta, timezone

    from forven.research_missions import brain_feedback

    bad = _call_brain_tool("launch_research_mission", _launch_params())
    healthy = _call_brain_tool("launch_research_mission", _launch_params(
        title="Separate exposure audit", target_symbol="DOGE/USDT",
    ))
    key = brain_feedback.parent_key(bad["mission_id"])
    with db.get_db_immediate() as conn:
        conn.execute("INSERT INTO kv(key,value) VALUES(?,?)", (key, "{"))
        conn.execute(
            "UPDATE agent_tasks SET status='done', output_data=? WHERE id IN (?,?)",
            (json.dumps({"verdict": "supported", "summary": "No shared losing days."}),
             bad["task_id"], healthy["task_id"]),
        )
        assert brain_missions.sync_missions(conn) == 2
        conn.execute(
            "UPDATE brain_mission_memory SET updated_at='2020-01-01' WHERE mission_id=?", (bad["mission_id"],),
        )
        clock = datetime.now(timezone.utc) + timedelta(hours=1)
        claim = brain_missions.claim_skeptic_review(conn, now=clock)
        assert claim and claim[0]["mission_id"] == healthy["mission_id"]
        assert brain_missions.claim_skeptic_review(conn, now=clock) is None
        with pytest.raises(brain_missions.BrainMissionError, match="unreadable"):
            brain_missions.claim_skeptic_review(conn, bad["mission_id"])
        assert conn.execute(
            "SELECT skeptic_status FROM brain_mission_memory WHERE mission_id=?", (bad["mission_id"],),
        ).fetchone()[0] == "pending"
        assert conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()[0] == "{"


def _portfolio_gap() -> dict:
    return {
        "title": "Live-paper concentration audit lacks mark PnL",
        "category": "portfolio_gap",
        "missing_dataset": "Complete 7-14 day live and paper ledger with marks and costs",
        "missing_fields": ["pnl_usd", "pnl_pct", "fees", "funding", "mark_timestamp"],
        "why_it_matters": "The available ledger does not support a net comparison.",
    }


def test_portfolio_gap_uses_claimed_mission_and_deduplicates(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from forven import reporter
    from forven.agents import runner

    monkeypatch.setattr(runner, "_provider_has_credentials", lambda _: True)
    monkeypatch.setattr(runner, "append_workspace", lambda *a: None)
    monkeypatch.setattr(reporter, "broadcast_agent_task", AsyncMock())
    launch = _call_brain_tool("launch_research_mission", _launch_params(
        assigned_agent="risk-manager", category="portfolio_gap", target_symbol=None,
    ))
    assert launch["ok"], launch
    mid = launch["mission_id"]
    task, = db.claim_pending_agent_tasks("risk-manager")
    results = []

    async def respond(provider: str, model: str, messages: list, system: str, **kwargs: object) -> tuple[str, dict]:
        assert "record_data_gap" in {t["name"] for t in kwargs["tools"]}
        for fields in ({"linked_strategy_id": "S-missing"}, {"linked_mission_id": "BM-forged"},
                       {"missing_fields": "fees"}, {"missing_dataset": None}):
            invalid = json.loads(await runner._execute_tool("record_data_gap", {**_portfolio_gap(), **fields}))
            assert invalid["ok"] is False, invalid
        for title in ("Missing marks", "Same marks requested again"):
            outcome = json.loads(await runner._execute_tool("record_data_gap", {
                **_portfolio_gap(), "title": title, "requested_by_agent_id": "brain",
            }))
            assert outcome["ok"] and outcome["data_gap"]["linked_mission_id"] == mid, outcome
            results.append(outcome["data_gap"]["id"])
        return f"Verdict: inconclusive\nRecorded {results[0]}. The ledger has no marks.", {}

    monkeypatch.setattr(runner, "_call_with_tools", respond)
    result = asyncio.run(runner.run_agent_task(
        {"id": "risk-manager", "name": "Risk Manager", "model": "openai", "model_id": "gpt-6.2-sol"}, task,
    ))
    assert "ledger has no marks" in result.get("response", ""), result
    assert len(results) == 2 and results[0] == results[1]
    with db.get_db_immediate() as conn:
        item, = brain_missions.search_memory(conn)["items"]
        assert item["data_gap_ids"] == [results[0]]
        assert item["verdict"] == "inconclusive" and item["skeptic_status"] == "pending"
        assert conn.execute("SELECT count(*) FROM data_gap_links").fetchone()[0] == 0
        assert conn.execute("SELECT request_count FROM data_gaps").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM data_gaps").fetchone()[0] == 1
    link = db.kv_get("brain:mission_gaps:" + mid)[results[0]]
    assert link["agent_id"] == "risk-manager" and link["task_id"] == task["id"]


def test_gap_repair_requires_exact_audit_and_does_not_replay_work(seeded_env: Path) -> None:
    from forven.hypotheses import record_mission_data_gap
    from forven.research_missions import brain_feedback

    launch = _call_brain_tool("launch_research_mission", _launch_params(
        assigned_agent="risk-manager", category="portfolio_gap",
    ))
    mid = launch["mission_id"]
    task, = db.claim_pending_agent_tasks("risk-manager")
    failure = "Tool error: record_data_gap requires linked_hypothesis_id and/or linked_strategy_id"
    db.log_tool_call(task["display_id"], "risk-manager", "record_data_gap", _portfolio_gap(), failure, 1)
    with db.get_db_immediate() as conn:
        audit_id = conn.execute("SELECT id FROM task_audit_log WHERE tool_name='record_data_gap'").fetchone()[0]
        args = {"task_id": task["id"], "agent_id": "risk-manager", "params": _portfolio_gap()}
        with pytest.raises(ValueError):
            record_mission_data_gap(conn, **{**args, "agent_id": "quant-researcher"})
        with pytest.raises(ValueError):
            record_mission_data_gap(conn, **args, audit_id=audit_id)
        conn.execute("UPDATE agent_tasks SET status='blocked', error=?, completed_at=datetime('now') WHERE id=?",
                     (failure, task["id"]))
        brain_missions.sync_missions(conn)
        with pytest.raises(ValueError):
            record_mission_data_gap(conn, **args)
        with pytest.raises(ValueError):
            record_mission_data_gap(conn, **{**args, "params": {**_portfolio_gap(), "title": "Unrelated"}}, audit_id=audit_id)
        assert not conn.execute("SELECT 1 FROM data_gaps").fetchone()
        one = record_mission_data_gap(conn, **args, audit_id=audit_id)
        two = record_mission_data_gap(conn, **args, audit_id=audit_id)
        assert one["id"] == two["id"] and two["request_count"] == 1
        assert one["linked_mission_id"] == mid
        assert brain_feedback.mission_gap_ids(conn, mid) == [one["id"]]
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=?", (task["id"],)).fetchone()[0] == "blocked"
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 1
    db.kv_set(brain_feedback.revisit_key(mid), {"continued_task_id": 1234, "stopped": "Already rerun."})
    with db.get_db() as conn:
        assert not brain_feedback.blocked_requests(conn)


@pytest.mark.parametrize("change", ["replaced", "read_only", "cancelled"])
def test_mission_gap_rejects_unowned_and_read_only_tasks(seeded_env: Path, change: str) -> None:
    from forven.hypotheses import record_mission_data_gap

    launch = _call_brain_tool("launch_research_mission", _launch_params(assigned_agent="risk-manager"))
    task, = db.claim_pending_agent_tasks("risk-manager")
    with db.get_db_immediate() as conn:
        if change == "replaced":
            conn.execute("UPDATE agent_tasks SET input_data=? WHERE id=?",
                         (json.dumps({"brain_mission_id": "BM-other"}), task["id"]))
        elif change == "read_only":
            conn.execute("UPDATE agent_tasks SET input_data=json_set(input_data, '$.origin_mode', 'skeptic_evidence') "
                         "WHERE id=?", (task["id"],))
        else:
            brain_missions.cancel_mission(conn, launch["mission_id"])
        with pytest.raises(ValueError):
            record_mission_data_gap(conn, task_id=task["id"], agent_id="risk-manager", params=_portfolio_gap())
        assert not conn.execute("SELECT 1 FROM data_gaps").fetchone()


def _gap_row(dataset: str, fields: list[str] | None = None) -> dict:
    from forven.hypotheses import _save_gap, _now

    with db.get_db_immediate() as conn:
        return _save_gap(conn, "Check control sample", "data_audit", dataset, fields,
                         "Verify the matched observations.", 1, _now())


@pytest.mark.parametrize("verified", [True, False])
def test_gap_loop_requires_real_specialist_read_and_both_reviews(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch, verified: bool,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import AsyncMock

    from forven import reporter, runtime_worker
    from forven.agents import runner, tools_brain
    from forven.research_missions import brain_feedback, gap_resolution as gaps
    from forven.workspace import write_workspace

    monkeypatch.setattr(runtime_worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(runtime_worker, "ensure_brain_keepalive", lambda: False)
    monkeypatch.setattr(brain_missions, "SKEPTIC_SETTLE_SECONDS", 0)
    monkeypatch.setattr(runner, "_provider_has_credentials", lambda _: True)
    monkeypatch.setattr(runner, "append_workspace", lambda *a: None)
    monkeypatch.setattr(reporter, "broadcast_agent_task", AsyncMock())
    mid = _blocked_mission("No controls.\nBlocked on: unavailable")
    gid = _gap_row("Controls\nSource: workspace:controls.md")["id"]
    db.kv_set("brain:mission_gaps:" + mid, {gid: {"task_id": 1}})
    db.kv_set("system_state", {"system_mode": "auto", "paused": True})
    poll = runtime_worker.process_brain_tasks_once
    assert asyncio.run(poll()) == 0
    assert not db.kv_get(gaps.key(gid))
    db.kv_set("system_state", {"system_mode": "auto"})
    assert asyncio.run(poll()) == 0
    saved = db.kv_get(gaps.key(gid))
    assert saved["status"] == "operator", saved
    controls = "52 independent control observations. " + "Observations. " * 220 + "End of control record."
    write_workspace("controls.md", controls)
    db.kv_set(gaps.key(gid), {**saved, "next": 0})
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: runtime_worker._process_data_gaps(), range(2)))
    saved = db.kv_get(gaps.key(gid))
    assert saved["status"] == "reviewing", saved
    child = saved["child_id"]
    task, = db.claim_pending_agent_tasks("quant-researcher")
    assert json.loads(task["input_data"])["brain_mission_id"] == child

    async def respond(provider: str, model: str, messages: list, system: str, **kwargs: object) -> tuple[str, dict]:
        if kwargs["agent_id"] == "quant-researcher":
            assert "inspect_gap_evidence" in {t["name"] for t in kwargs["tools"]}
            assert "blocked" in await runner._execute_tool("inspect_gap_evidence", {"gap_id": "GAP-other"})
            result = await runner._execute_tool("inspect_gap_evidence", {"gap_id": gid})
            assert json.loads(result)["evidence"].strip() == controls
            return "Verdict: supported\n52 independent control observations.", {}
        data = json.loads(messages[0]["content"])
        assert data["evidence_request"]["mission_id"] == mid
        assert data["read_receipts"][0]["primary"]
        assert data["primary_evidence"]["evidence"].strip() == controls
        if not verified:
            return _decision(child, disposition="defer", collect_more="no", evidence_source="unavailable",
                             gap_verdict="missing", reason=f"{mid} and {gid} still need the dated raw controls."), {}
        return _decision(child, disposition="limited_use", collect_more="no", evidence_source="unavailable",
                         gap_verdict="verified", reason=f"{mid} and {gid} now have 52 verified sample observations.",
                         effect="Use only the matched control sample."), {}

    async def assess(packet: dict) -> tuple[str, str, str]:
        assert packet["evidence_request"]["gap_id"] == gid and packet["read_receipts"][0]["primary"]
        assert packet["primary_evidence"]["evidence"].strip() == controls
        return "reviewed", "Only 12 paired observations. Controls now present.", "gpt-6.2-sol"

    monkeypatch.setattr(runner, "_call_with_tools", respond)
    monkeypatch.setattr(tools_brain, "_assess_skeptic_packet", assess)
    result = asyncio.run(runner.run_agent_task(
        {"id": "quant-researcher", "model": "openai", "model_id": "gpt-6.2-sol"}, task,
    ))
    assert "52 independent" in result.get("response", ""), result
    assert asyncio.run(poll()) == 0
    assert db.kv_get(gaps.key(gid))["status"] == "reviewing"
    assert asyncio.run(poll()) == 1
    saved = db.kv_get(gaps.key(gid))
    if not verified:
        assert saved["status"] == "operator" and saved["decision_id"]
        db.kv_set(gaps.key(gid), {**saved, "next": 0})
        runtime_worker._process_data_gaps()
        assert db.kv_get(gaps.key(gid))["child_id"] == child
        write_workspace("supplement.md", "New dated individual control observations.")
        with db.kv_write_scope() as conn:
            gaps.supply(conn, gid, "workspace:supplement.md", saved["version"])
        runtime_worker._process_data_gaps()
        next_review = db.kv_get(gaps.key(gid))
        assert next_review["status"] == "reviewing" and next_review["child_id"] != child, next_review
        with db.get_db() as conn:
            link = brain_feedback.parent(conn, next_review["child_id"])
            assert link["round"] == 2 and link["decision_id"] == saved["decision_id"]
            assert brain_feedback.current_parent(conn, next_review["child_id"], link)
        return
    assert saved["status"] == "resolved" and saved["decision_id"]
    with db.get_db() as conn:
        assert "Use only the matched" in brain_feedback.brief(conn)
        assert gaps.listing(conn, "resolved")["total"] == 1
        assert not gaps.due(conn, gaps.links(conn))


def test_gap_receipt_cannot_resolve_without_ai_confirmation() -> None:
    from forven.research_missions import brain_feedback

    data = {"mission_id": "child", "verdict": "completed", "skeptic_status": "reviewed",
            "skeptic_notes": "Only 12 paired observations.", "read_receipts": [{"primary": True}],
            "evidence_request": {"gap_id": "GAP-one", "mission_id": "original", "round": 1}}
    reply = _decision("child", disposition="limited_use", gap_verdict="verified", collect_more="no",
                      reason="GAP-one and original are supported by the verified records.")
    assert brain_feedback.validate(data, reply)["gap_verdict"] == "verified"
    for case in [{"read_receipts": []}, {"skeptic_status": "concern"}, {"verdict": "inconclusive"}]:
        with pytest.raises(ValueError):
            brain_feedback.validate({**data, **case}, reply)


def test_gap_api_and_full_ledger_escalation(seeded_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import runtime_worker
    from forven.hypotheses import _now, _save_gap

    monkeypatch.setenv("FORVEN_API_KEY", "fixture")
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "operator")
    with db.get_db_immediate() as conn:
        row = _save_gap(conn, **_portfolio_gap(), priority_score=5, now_iso=_now())
    runtime_worker._process_data_gaps()
    app = FastAPI()
    app.include_router(router)
    path = "/api/research/brain-gaps"
    with TestClient(app, headers={"x-api-key": "fixture"}) as client:
        assert client.get(path).status_code == 401
        client.headers["x-operator-key"] = "operator"
        page = client.get(path, params={"q": row["id"], "status": "operator"}).json()
        item, = page["items"]
        assert item["source"] == "ledger:14d" and "ledger rows" in item["reason"], item
        path += f"/{row['id']}/source"
        payload = {"version": row["updated_at"], "source": "workspace:reconciled.md"}
        assert client.post(path, json={**payload, "version": "stale"}).status_code == 422
        assert client.post(path, json={**payload, "source": "https://example.org"}).status_code == 422
        assert client.post(path, json=payload).json() == {"status": "pending"}


def test_gap_collection_requires_eligible_series_and_verified_local_data(
    seeded_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from types import SimpleNamespace
    import pandas as pd
    from forven import runtime_worker, data
    from forven.agents import tools_core
    from forven.dataeng import collector, lake
    from forven.research_missions import gap_resolution as gaps

    row = _gap_row("BTC/USDT 4h OHLCV\nRequired through: 2025-02-01T00:00:00Z", ["close"])
    key = gaps.key(row["id"])
    series = SimpleNamespace(stream="ohlcv", venue="canonical", symbol=data.symbol_to_fs("BTC/USDT"),
                             timeframe="4h", frozen=False, delisted=False, id="test-series")
    jobs = []
    monkeypatch.setattr(collector, "get_snapshot", lambda: None)
    monkeypatch.setattr(collector, "build_queue", lambda _: [SimpleNamespace(row=series)])
    monkeypatch.setattr(collector, "collector_settings", lambda: {"enabled": True})
    monkeypatch.setattr(collector, "submit_refresh", lambda **kw: jobs.append(kw) or {"id": "dj-test"})
    monkeypatch.setattr(tools_core, "_mission_cutoff", lambda: None)
    monkeypatch.setattr(lake, "find_series", lambda *a, **k: None)
    series.frozen = True
    runtime_worker._process_data_gaps()
    assert not jobs
    series.frozen = False
    db.kv_set(key, {**db.kv_get(key), "next": 0})
    runtime_worker._process_data_gaps()
    saved = db.kv_get(key)
    assert saved["status"] == "collecting", saved
    assert jobs[0]["series"] == ["test-series"] and jobs[0]["mode"] == "queue"
    runtime_worker._process_data_gaps()
    assert len(jobs) == 1
    with db.get_db_immediate() as conn:
        conn.execute("INSERT INTO data_jobs(id,kind,title,status,created_at,updated_at) "
                     "VALUES ('dj-test','tail_refresh','Test','succeeded',datetime('now'),datetime('now'))")
    db.kv_set(key, {**saved, "next": 0, "attempts": gaps.MAX_JOBS})
    runtime_worker._process_data_gaps()
    assert db.kv_get(key)["status"] == "operator"
    frame = pd.DataFrame({"timestamp": pd.date_range("2025-01-31", periods=6, freq="4h", tz="UTC"),
                          "open": 1, "high": 2, "low": 1, "close": 2, "volume": 3})
    monkeypatch.setattr(lake, "find_series", lambda *a, **k: SimpleNamespace(rows=6, source="sample", market="spot"))
    monkeypatch.setattr(data, "read_lake_frame", lambda *a, **k: frame)
    db.kv_set(key, {**db.kv_get(key), "next": 0})
    runtime_worker._process_data_gaps()
    assert db.kv_get(key)["status"] == "reviewing", db.kv_get(key)
    assert len(jobs) == 1


def test_gap_loop_tracks_legacy_child_only_when_both_receipts_agree(seeded_env: Path) -> None:
    from forven.research_missions import brain_feedback as feedback, gap_resolution as gaps

    original = _review_for_brain()
    child = _review_for_brain(title="Continued audit before sources were recorded")
    gid = _gap_row("workspace:controls.md")["id"]
    answer = json.loads(_decision(original))
    del answer["evidence_source"]
    request = {"mission_id": original, "root_id": original, "round": 1, "decision_id": 101, "answer": answer}
    with db.kv_write_scope() as conn:
        db.kv_set("brain:mission_gaps:" + original, {gid: {"task_id": 1}})
        db.kv_set(feedback.parent_key(child), request)
        for mid in (original, child):
            row = feedback._reviews(conn, mid)[0]
            db.kv_set(feedback.key(mid), {
                "version": feedback.version(row), "decision_id": 101 if mid == original else 102, "open": True,
                "answer": answer, "child_id": child if mid == original else None,
            })
        assert feedback.parent(conn, child)["unreadable"]
        conn.execute("""UPDATE agent_tasks SET brain_decision_id=101,
            input_data=json_set(input_data,'$.evidence_request',json(?))
            WHERE id=(SELECT task_id FROM brain_research_missions WHERE id=?)""", (json.dumps(request), child))
        row, decision, link = gaps.context(conn, gid)
        assert row["id"] == child and decision["decision_id"] == 102 and link["round"] == 1
        conn.execute("UPDATE agent_tasks SET brain_decision_id=NULL WHERE brain_decision_id=101")
        with pytest.raises(ValueError):
            gaps.context(conn, gid)


@pytest.mark.parametrize("tz", ["UTC", None])
def test_gap_collection_reads_only_permitted_derivative_bars(tmp_path: Path, tz: str | None) -> None:
    from types import SimpleNamespace
    import pandas as pd
    from forven import data
    from forven.research_missions import gap_resolution as gaps

    path = tmp_path / "taker.parquet"
    frame = pd.DataFrame({"timestamp": pd.date_range("2025-01-31", periods=4, freq="1h", tz=tz),
                          "taker_buy_sell_ratio": [0.8, 1.2, 1.5, 99.0]})
    frame.to_parquet(path)
    file = SimpleNamespace(rows=4, source="fixture", market="perp", path=path)
    lake = SimpleNamespace(find_series=lambda *a, **kw: file)
    row = {"category": "data_audit", "missing_dataset": "BTC/USDT 1h taker_buy_sell_ratio", "missing_fields": '["taker_buy_sell_ratio"]',
           "created_at": "2025-01-31T04:00:00Z", "why_it_matters": ""}
    source = gaps.source_for(row, {})
    cutoff = pd.Timestamp("2025-01-31T03:00:00Z")
    result = gaps.series_sample(source, row, data, lake, cutoff)
    assert result["rows"] == 3 and result["maximum"]["taker_buy_sell_ratio"] == 1.5
    row["missing_dataset"] += "\nRequired through: 2025-01-31T04:00:00Z"
    with pytest.raises(ValueError, match="held out"):
        gaps.series_sample(source, row, data, lake, cutoff)
