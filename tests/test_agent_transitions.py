"""Agent callers retain normal gates, including when the API has operator access."""

import asyncio
import json
from pathlib import Path

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from forven import strategy_lifecycle
from forven.agent import ForvenAgentClient, cli
from forven.agent.promotions import AGENT_TARGETS
from forven.agents.tools_brain import _tool_promote_strategy
from forven.db import get_db, get_strategy_events
from forven.gate_report import strategy_gate_report
from forven.mcp_server.server import build_server
from tests.test_mcp_server import StubClient


@pytest.mark.parametrize("target", ["live", "live_graduated", "probation", "deployed", "unknown"])
def test_research_tools_refuse_live_or_unknown_targets(
    target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    stub = StubClient()
    monkeypatch.setattr(ForvenAgentClient, "post", stub.post)
    monkeypatch.setattr("forven.brain.promote_strategy", lambda *a: pytest.fail("unexpected transition"))
    assert cli.main(["promote", "--strategy", "S1", "--to", target]) == 1
    assert "operator" in json.loads(capsys.readouterr().err)["message"]
    with pytest.raises(ToolError, match="operator"):
        asyncio.run(build_server(client=stub).call_tool(
            "forven_promote_strategy", {"strategy_id": "S1", "to_status": target},
        ))
    assert "operator" in _tool_promote_strategy({"strategy_id": "S1", "new_status": target})
    assert stub.calls == []
    monkeypatch.setattr("forven.brain.transition_stage", lambda *a, **kw: pytest.fail("unexpected transition"))
    response = strategy_lifecycle.promote_strategy(
        "S1", strategy_lifecycle.StrategyPromoteBody(to_status=target, agent_request=True),
    )
    assert response["ok"] is False and "operator" in response["error"]


@pytest.mark.parametrize("target", AGENT_TARGETS)
def test_clients_send_one_restricted_request(target: str, monkeypatch: pytest.MonkeyPatch) -> None:
    stub = StubClient(responses={"/api/strategies/S1/promote": {"ok": True}})
    monkeypatch.setattr(ForvenAgentClient, "post", stub.post)
    assert ForvenAgentClient().promote("S1", target)["ok"]
    _, mcp = asyncio.run(build_server(client=stub).call_tool(
        "forven_promote_strategy", {"strategy_id": "S1", "to_status": target},
    ))
    assert mcp["passed"] is True
    assert stub.calls == [("POST", "/api/strategies/S1/promote", {
        "to_status": target, "agent_request": True, "reason": "", "force": False,
    })] * 2


def test_agent_can_request_paper_and_dedicated_probation_safety_actions() -> None:
    stub = StubClient(responses={"/api/strategies/S1/promote": {"ok": True}})
    server = build_server(client=stub)
    _, response = asyncio.run(server.call_tool("forven_start_paper_session", {"strategy_id": "S1"}))
    assert response["passed"] is True
    assert stub.calls[0][2]["from_status"] == "gauntlet" and stub.calls[0][2]["agent_request"] is True
    for verb in ("pause", "demote"):
        asyncio.run(server.call_tool("forven_reduce_probation_risk", {"strategy_id": "S1", "action": verb}))
        assert stub.calls[-1][1] == f"/api/probation/strategies/S1/{verb}"


def _candidate(*, measured_return: bool = True) -> None:
    evidence = {"sharpe": 0.6, "profit_factor": 1.4, "max_drawdown_pct": 0.05, "total_trades": 50}
    if measured_return:
        evidence["total_return_pct"] = 0.08
    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id,name,type,owner,symbol,timeframe,stage,status,metrics) "
            "VALUES ('S1','Candidate','rsi_momentum','brain','BTC/USDT','1h','quick_screen','quick_screen',?)",
            (json.dumps(evidence),),
        )
        conn.execute(
            "INSERT INTO backtest_results (result_id, strategy_id, result_type, metrics_json, created_at) "
            "VALUES ('BT1', 'S1', 'backtest', ?, datetime('now'))", (json.dumps(evidence),)
        )


def test_research_request_cannot_advance_an_incomplete_measurement(forven_db: Path) -> None:
    _candidate(measured_return=False)
    before = strategy_gate_report("S1")
    assert before["status"] == "waiting_evidence" and not before["agent_may_promote"]
    result = strategy_lifecycle.promote_strategy(
        "S1", strategy_lifecycle.StrategyPromoteBody(to_status="gauntlet", agent_request=True),
    )
    assert not result["ok"] and result["to_status"] == "quick_screen"
    assert "return" in result["error"].lower()
    assert not strategy_gate_report("S1")["failed_gates"]


def test_server_applies_the_real_gate_and_records_the_restricted_actor(forven_db: Path) -> None:
    _candidate()
    assert strategy_gate_report("S1")["agent_may_promote"]
    request = strategy_lifecycle.StrategyPromoteBody(to_status="gauntlet", from_status="quick_screen", agent_request=True)
    outcome = strategy_lifecycle.promote_strategy("S1", request)
    assert outcome["ok"] and outcome["to_status"] == "gauntlet"
    assert any(event.get("actor") == "research_agent" for event in get_strategy_events("S1"))
    assert not strategy_lifecycle.promote_strategy("S1", request)["ok"]
    result = strategy_lifecycle.promote_strategy(
        "S1", strategy_lifecycle.StrategyPromoteBody(to_status="paper", agent_request=True),
    )
    assert result["ok"] is False and result["to_status"] == "gauntlet"


def test_server_preserves_existing_operator_review(forven_db: Path) -> None:
    _candidate()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO approvals(approval_type, target_type, target_id, requested_status, status, actor, "
            "created_at, updated_at) VALUES ('strategy_promotion_approval','strategy','S1','gauntlet',"
            "'pending_approval','system',datetime('now'),datetime('now'))"
        )
    assert not strategy_gate_report("S1")["agent_may_promote"]
    outcome = strategy_lifecycle.promote_strategy(
        "S1", strategy_lifecycle.StrategyPromoteBody(to_status="gauntlet", agent_request=True),
    )
    assert outcome["ok"] is False and outcome["to_status"] == "quick_screen"
    assert outcome.get("approval_id")


def test_agent_does_not_race_the_scheduler_or_advance_a_cancelled_workflow(forven_db: Path) -> None:
    from forven.gauntlet import store

    _candidate()
    workflow = store.create_or_get_workflow(strategy_id="S1")
    for status in ("pending", "running", "cancelled", "failed_gate"):
        with get_db() as conn:
            conn.execute("UPDATE gauntlet_workflows SET status=? WHERE id=?", (status, workflow["id"]))
            assert store.has_active_workflow_for_strategy("S1", conn=conn) == (status in {"pending", "running"})
        assert not strategy_gate_report("S1")["agent_may_promote"]
        outcome = strategy_lifecycle.promote_strategy(
            "S1", strategy_lifecycle.StrategyPromoteBody(to_status="gauntlet", agent_request=True),
        )
        assert not outcome["ok"] and outcome["reason_code"] == "workflow_owns_transition"
        assert outcome["to_status"] == "quick_screen"
        assert "workflow" in _tool_promote_strategy({"strategy_id": "S1", "new_status": "gauntlet"})


def test_review_arriving_during_gate_checks_still_blocks_commit(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import brain

    _candidate()
    original = brain._quick_screen_overfitting_guardrails

    def concurrent_review(metrics: dict) -> tuple[bool, str]:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO approvals(approval_type, target_type, target_id, requested_status, status, actor, "
                "created_at, updated_at) VALUES ('strategy_promotion_approval','strategy','S1','gauntlet',"
                "'pending_approval','system',datetime('now'),datetime('now'))"
            )
        return original(metrics)

    monkeypatch.setattr(brain, "_quick_screen_overfitting_guardrails", concurrent_review)
    outcome = strategy_lifecycle.promote_strategy(
        "S1", strategy_lifecycle.StrategyPromoteBody(to_status="gauntlet", agent_request=True),
    )
    assert outcome["ok"] is False and outcome["approval_id"] and outcome["to_status"] == "quick_screen"


def test_probation_risk_schema_refuses_live_resumption_and_ambiguous_ids() -> None:
    stub = StubClient()
    server = build_server(client=stub)
    tool = next(t for t in asyncio.run(server.list_tools()) if t.name == "forven_reduce_probation_risk")
    assert set(tool.inputSchema["properties"]["action"]["enum"]) == {"pause", "demote"}
    assert "Only the operator can resume" in tool.description
    for action in ("resume", " RESUME ", "unpause", "restart", "start", "enabled", "false", "graduate", ""):
        with pytest.raises(ToolError, match="Only the operator can resume"):
            asyncio.run(server.call_tool(tool.name, {"strategy_id": "S1", "action": action}))
    for sid in ("", "..", "other/S1", "S1\\other"):
        with pytest.raises(ToolError, match="single ID"):
            asyncio.run(server.call_tool(tool.name, {"strategy_id": sid, "action": "pause"}))
    assert not stub.calls
    asyncio.run(server.call_tool(tool.name, {"strategy_id": "S 1", "action": " PAUSE "}))
    assert stub.calls == [("POST", "/api/probation/strategies/S%201/pause", {"paused": True})]


@pytest.mark.parametrize("bad_flag", ["false", "true", 1, None])
def test_clients_refuse_non_boolean_authority(monkeypatch: pytest.MonkeyPatch, bad_flag: object) -> None:
    stub = StubClient(responses={
        "/api/lifecycle/strategies/S1/gate-report": {"strategy_id": "S1", "ok": True, "agent_may_promote": bad_flag},
    })
    monkeypatch.setattr(ForvenAgentClient, "get", stub.get)
    with pytest.raises(ValueError, match="did not match"):
        ForvenAgentClient().get_gate_report("S1")
    with pytest.raises(ToolError, match="did not match"):
        asyncio.run(build_server(client=stub).call_tool("forven_get_gate_report", {"strategy_id": "S1"}))
