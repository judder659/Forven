"""Read-only gate status remains actionable in the agent, CLI and MCP."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from forven.agent import ForvenAgentClient, ForvenAPIError, cli
from forven.db import get_db
from forven.gate_report import strategy_gate_report
from forven.gauntlet.engine import block_step, claim_next_step
from forven.gauntlet.store import create_or_get_workflow
from tests.test_agent_gate_feedback import _strategy
from tests.test_mcp_server import StubClient


@pytest.mark.parametrize(("state", "status", "retryable", "action"), [
    ("scheduled", "blocked_runtime", True, "wait"),
    ("changed", "blocked_runtime", True, "wait"),
    ("exhausted", "blocked_runtime", False, "run_validation_suite"),
    ("removed", "blocked_operator", False, "review_strategy"),
])
def test_workflow_repair_details_survive_rest_cli_mcp_and_polling(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    state: str, status: str, retryable: bool, action: str,
) -> None:
    from fastapi.testclient import TestClient

    from forven.api import app
    from forven.mcp_server.server import build_server

    _strategy("quick_screen")
    step = claim_next_step(create_or_get_workflow(strategy_id="S1")["id"])
    block_step(step["id"], status, message="Check the current validation", retryable=retryable, payload={
        "reason_code": "missing_evidence",
        "validation_reruns": {"timeframe_sweep": state, "invalid_step": "scheduled"},
        "transition": {"validation_steps": ["timeframe_sweep"]},
    })
    path = "/api/lifecycle/strategies/S1/gate-report"
    response = TestClient(app).get(path)
    assert response.status_code == 200
    report = response.json()
    assert report["gate_reason_code"] == "missing_evidence"
    assert report["manual_action_required"] is (not retryable)
    assert not report["agent_may_promote"] and report["failed_gates"] == []
    assert report["next_action"]["key"] == action
    blocker = report["blockers"][0]
    assert blocker["retryable"] is retryable
    assert blocker["validation_reruns"] == {"timeframe_sweep": state}
    assert blocker["validation_steps"] == ["timeframe_sweep"]
    stub = StubClient(responses={path: report})
    monkeypatch.setattr(ForvenAgentClient, "get", stub.get)
    assert cli.main(["gate-report", "S1"]) == 0
    assert json.loads(capsys.readouterr().out) == report
    _, mcp = asyncio.run(build_server(client=stub).call_tool("forven_get_gate_report", {"strategy_id": "S1"}))
    assert mcp == report
    snapshot = ForvenAgentClient().get_status("S1")
    assert snapshot["gate_reason_code"] == "missing_evidence"
    assert snapshot["blockers"] == report["blockers"]
    assert snapshot["manual_action_required"] is (not retryable)
    assert snapshot["next_action"] == report["next_action"]


@pytest.mark.parametrize("status", ["blocked_data", "blocked_runtime"])
def test_wait_returns_the_nonretryable_decision_without_claiming_paper(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], status: str,
) -> None:
    _strategy("quick_screen")
    step = claim_next_step(create_or_get_workflow(strategy_id="S1")["id"])
    block_step(step["id"], status, message="Review the data", retryable=False, payload={
        "reason_code": "insufficient_evidence",
    })
    report = strategy_gate_report("S1")
    monkeypatch.setattr(ForvenAgentClient, "get", lambda *a, **kw: report)
    monkeypatch.setattr("forven.agent.client.time.sleep", lambda _: pytest.fail("scheduler will not retry"))
    assert cli.main(["wait-paper", "--strategies", "S1", "--timeout", "2"]) == 0
    row = json.loads(capsys.readouterr().out)["S1"]
    assert row["stage"] == "quick_screen"
    assert row["gate_status"] == "waiting_evidence"
    assert row["manual_action_required"] and row["wait_outcome"] == "manual_action_required"
    assert row["gate_reason_code"] == "insufficient_evidence" and "timed_out" not in row


@pytest.mark.parametrize("error", ["http", "evidence"])
def test_poll_keeps_last_observed_stage_after_transient_failure(monkeypatch: pytest.MonkeyPatch, error: str) -> None:
    client = ForvenAgentClient()
    now = [0.0]
    seen = []

    def read(path: str, *, timeout: float) -> dict:
        seen.append(path)
        if len(seen) == 1:
            return {"ok": True, "strategy_id": "S1", "stage": "gauntlet", "status": "waiting_evidence",
                    "agent_may_promote": False, "manual_action_required": False}
        if error == "http":
            raise ForvenAPIError(503, "unavailable", "GET", path)
        return {"ok": False, "strategy_id": "S1", "error": "evidence_unavailable", "agent_may_promote": False}

    monkeypatch.setattr(client, "get", read)
    monkeypatch.setattr("forven.agent.client.time.monotonic", lambda: now[0])
    monkeypatch.setattr("forven.agent.client.time.sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    result = client.wait_for_paper(["S1"], timeout=2, interval=1)["S1"]
    assert len(seen) == 2
    assert result["stage"] == "gauntlet" and result["timed_out"] and result["error"]
    assert result["wait_outcome"] == "timed_out"


def test_gate_report_includes_live_engine_hold_without_account_or_review_data(forven_db: Path) -> None:
    from forven.engine_provenance import BACKTEST_ENGINE_VERSION
    from forven.strategies import registry
    from tests.test_execution_review import _engine_hold

    registry.discover(include_custom=False)
    sid, _ = _engine_hold()
    report = strategy_gate_report(sid)
    assert report["stage"] == "live_graduated" and not report["agent_may_promote"]
    assert report["execution"]["kind"] == "engine_changed"
    assert report["execution"]["accepted_engine_version"] == BACKTEST_ENGINE_VERSION - 1
    assert report["execution"]["engine_version"] == BACKTEST_ENGINE_VERSION
    assert report["execution"]["paper_revalidation"] is None
    assert "operator" in report["execution"]["next_action"]["label"].lower()
    assert report["manual_action_required"] and report["next_action"] == report["execution"]["next_action"]
    assert "review_id" not in json.dumps(report) and "account_scope" not in json.dumps(report)
    with get_db() as conn:
        assert conn.execute("SELECT count(*) FROM strategy_events WHERE strategy_id=?", (sid,)).fetchone()[0] == 2


def test_paper_recheck_is_visible_without_leaking_live_baseline_permissions(forven_db: Path) -> None:
    from forven import paper_revalidation
    from forven.strategies import registry
    from tests.test_paper_revalidation import _seed

    registry.discover(include_custom=False)
    with get_db() as conn:
        _seed(conn, "S01")
        conn.commit()
        assert paper_revalidation.discover(conn) == 1
    report = strategy_gate_report("S01")
    assert report["execution"]["paper_revalidation"]["status"] == "queued"
    assert report["execution"]["next_action"]["key"] == "wait"
    assert report["next_action"]["key"] == "wait" and not report["manual_action_required"]
    assert not any("run a backtest" in label.lower() for label in report["next_actions"])
    assert not report["agent_may_promote"] and report["target_stage"] == "probation"
    with get_db() as conn:
        conn.execute("UPDATE paper_engine_revalidation SET status='held',reason_code='missing_data'")
    held = strategy_gate_report("S01")
    assert held["execution"]["next_action"]["key"] == "fix_data"
    assert held["next_action"]["key"] == "fix_data" and held["manual_action_required"]
    assert held["execution"]["paper_revalidation"]["reason_code"] == "missing_data"
    assert not held["agent_may_promote"]


@pytest.mark.parametrize(("stage", "outcome"), [("paper_trading", "paper"), ("live", "live"), ("rejected", "decision")])
def test_wait_polls_automatic_retries_and_observes_legacy_terminal_stages(
    stage: str, outcome: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []
    client = ForvenAgentClient()

    def read(path: str, *, timeout: float) -> dict:
        calls.append(path)
        return {
            "ok": True, "strategy_id": "S1", "stage": "gauntlet" if len(calls) == 1 else stage,
            "status": "waiting_evidence" if len(calls) == 1 else stage, "manual_action_required": False,
            "agent_may_promote": False,
        }

    monkeypatch.setattr(client, "get", read)
    monkeypatch.setattr("forven.agent.client.time.sleep", lambda _: None)
    result = client.wait_for_paper(["S1"], timeout=2)["S1"]
    assert len(calls) == 2
    assert result["wait_outcome"] == outcome and result["stage"] == stage and "timed_out" not in result


@pytest.mark.parametrize("exhausted", [False, True])
def test_rearmed_earlier_step_keeps_the_actual_promotion_block(
    forven_db: Path, exhausted: bool,
) -> None:
    from forven.gauntlet.tasks import _validation_wait
    from forven.pipeline_explain import explain_pipeline, explain_strategy

    _strategy("gauntlet")
    workflow = create_or_get_workflow(strategy_id="S1")
    with get_db() as conn:
        conn.execute(
            """UPDATE gauntlet_steps SET status='passed', attempt_count=1
               WHERE workflow_id=? AND step_key!='paper_promotion_gate'""", (workflow["id"],),
        )
        if exhausted:
            conn.execute(
                """UPDATE gauntlet_steps SET attempt_count=max_attempts
                   WHERE workflow_id=? AND step_key='cost_stress'""", (workflow["id"],),
            )
    step = claim_next_step(workflow["id"])
    assert step["step_key"] == "paper_promotion_gate"
    outcome = _validation_wait(workflow, "stale_validation", "Refresh the measurements", ["walk_forward", "cost_stress"])
    expected = {"walk_forward": "scheduled", "cost_stress": "exhausted" if exhausted else "scheduled"}
    assert outcome["validation_reruns"] == expected
    state = block_step(step["id"], outcome["status"], message=outcome["message"], payload=outcome)
    assert state["status"] == "blocked_runtime" and state["current_step_key"] == "walk_forward"

    with get_db() as conn:
        before = conn.execute("SELECT * FROM gauntlet_steps ORDER BY order_index").fetchall()
    for card in (explain_strategy("S1")["strategy"], explain_pipeline()["strategies"][0]):
        assert card["workflow"]["current_step"] == "walk_forward"
        blocker = card["blockers"][0]
        assert blocker["code"] == "stale_validation" and blocker["step"] == "paper_promotion_gate"
        assert blocker["validation_reruns"] == expected
        assert blocker["retryable"] is (not exhausted)
    report = strategy_gate_report("S1")
    assert report["blockers"][0]["id"] == "paper_promotion_gate"
    assert report["next_action"]["key"] == ("run_validation_suite" if exhausted else "wait")
    assert report["manual_action_required"] is exhausted
    assert not report["agent_may_promote"] and not report["failed_gates"]
    with get_db() as conn:
        assert conn.execute("SELECT * FROM gauntlet_steps ORDER BY order_index").fetchall() == before
