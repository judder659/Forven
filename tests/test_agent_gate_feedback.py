"""REST, stdlib agent, in-app assistant and MCP agree on the current transition."""

import asyncio
import json
from pathlib import Path

import pytest

from forven.agent import ForvenAPIError, ForvenAgentClient
from forven.db import get_db
from forven.gauntlet.store import create_or_get_workflow
from forven.pipeline_explain import explain_strategy
from forven.routers import lifecycle
from tests.test_mcp_server import StubClient


def _strategy(stage: str, reason: str = "", metrics: dict | None = None) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id, name, type, owner, symbol, timeframe, stage, status, status_reason, metrics) "
            "VALUES ('S1', 'Candidate', 'rsi_momentum', 'brain', 'BTC/USDT', '1h', ?, ?, ?, ?)",
            (stage, stage, reason, json.dumps(metrics or {})),
        )


def test_waiting_report_matches_across_agent_cli_mcp_and_in_app(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from forven.agent import cli
    from forven.agents.tools_assistant import _tool_get_gate_report
    from forven.mcp_server.server import build_server

    _strategy("quick_screen")
    create_or_get_workflow(strategy_id="S1")
    report = lifecycle.read_strategy_gate_report("S1")
    path = "/api/lifecycle/strategies/S1/gate-report"
    assert report["status"] == "queued"
    assert report["target_stage"] == "gauntlet" and report["promotion_ready"] is False
    assert report["failed_gates"] == [] and report["latest_gate_failure"] is None
    assert report["blockers"][0]["reason_code"] == "validation_queued"
    assert report["next_action"]["key"] == "wait" and not report["agent_may_promote"]
    client = StubClient(responses={path: report})
    monkeypatch.setattr(ForvenAgentClient, "get", client.get)
    assert ForvenAgentClient().get_gate_report("S1") == report
    assert cli.main(["gate-report", "S1"]) == 0
    assert json.loads(capsys.readouterr().out) == report
    _, mcp = asyncio.run(build_server(client=client).call_tool("forven_get_gate_report", {"strategy_id": "S1"}))
    assert mcp == report
    assert client.calls == [("GET", path, None)] * 3
    assistant = json.loads(_tool_get_gate_report("S1"))
    for key in ("stage", "status", "target_stage", "promotion_ready", "blockers", "next_action", "failed_gates"):
        assert assistant[key] == report[key]


def test_untestable_archive_is_not_a_merit_failure_or_a_candidate(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.dataeng import contracts

    _strategy("archived", "untestable:insufficient_history: Funding snapshots start too late")
    fix = {"label": "Collect funding history", "request": {"symbol": "BTC-USDT", "stream": "funding"}}
    monkeypatch.setattr(contracts, "strategy_contract", lambda sid: {
        "verdict": "needs_data", "summary": "Funding is missing", "requirements": [
            {"key": "candles", "status": "ready"},
            {"key": "stream:funding", "stream": "funding", "status": "missing", "fix": fix},
        ],
    })
    report = lifecycle.read_strategy_gate_report("S1")
    assert report["stage"] == "archived"
    assert report["status"] == "untestable"
    assert report["target_stage"] is None and report["promotion_ready"] is False
    assert report["untestable_code"] == "insufficient_history"
    assert report["failed_gates"] == []
    assert report["blockers"][0]["kind"] == "untestable"
    assert report["next_action"]["key"] == "fix_data"
    assert report["data_readiness"]["requirements"] == [
        {"key": "stream:funding", "stream": "funding", "status": "missing", "fix": fix},
    ]
    assert not report["agent_may_promote"]


def test_missing_return_never_becomes_a_measured_loss_in_the_agent_report(forven_db: Path) -> None:
    _strategy("quick_screen", metrics={
        "sharpe": -0.2, "profit_factor": 1.1, "max_drawdown_pct": 0.05, "total_trades": 50,
    })
    report = lifecycle.read_strategy_gate_report("S1")
    assert report["status"] == "waiting_evidence"
    assert report["gate_reason_code"] == "no_metrics_error"
    assert not report["agent_may_promote"] and not report["failed_gates"]
    assert report["latest_gate_failure"] is None


def test_rejected_measurement_is_actionable_and_does_not_write_strikes(forven_db: Path) -> None:
    _strategy("quick_screen", metrics={
        "sharpe": -0.2, "profit_factor": 1.1, "total_return_pct": -0.01, "max_drawdown_pct": 0.05, "total_trades": 50,
    })
    report = lifecycle.read_strategy_gate_report("S1")
    assert report["status"] == "blocked_merit"
    assert report["latest_gate_failure"]["kind"] == "merit"
    assert any(c["metric"] == "sharpe" and c["current"] == -0.2 and c["passed"] is False
               for c in report["comparisons"])
    assert not report["promotion_ready"] and not report["agent_may_promote"]
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM gate_rejections").fetchone()[0] == 0


def test_data_failure_reports_the_missing_stream_and_repair(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.dataeng import contracts
    from forven.gauntlet.engine import block_step, claim_next_step

    _strategy("quick_screen")
    step = claim_next_step(create_or_get_workflow(strategy_id="S1")["id"])
    block_step(step["id"], "blocked_data", message="Blocked on open interest")
    monkeypatch.setattr(contracts, "strategy_contract", lambda sid: {
        "verdict": "blocked", "summary": "Collect open interest snapshots",
        "requirements": [{"key": "stream:oi", "status": "blocked", "stream": "oi", "detail": "Missing history"}],
    })
    report = lifecycle.read_strategy_gate_report("S1")
    assert report["failed_gates"] == []
    assert report["data_readiness"]["requirements"][0]["stream"] == "oi"
    assert "open interest" in report["next_actions"][0].lower()
    assert report["next_action"]["key"] == "fix_data"


def test_approval_beats_a_dry_run_pass(forven_db: Path) -> None:
    _strategy("quick_screen", metrics={
        "sharpe": 0.6, "profit_factor": 1.4, "total_return_pct": 0.08, "max_drawdown_pct": 0.05, "total_trades": 50,
    })
    with get_db() as conn:
        conn.execute(
            "INSERT INTO backtest_results (result_id, strategy_id, result_type, metrics_json, created_at) "
            "VALUES ('BT1', 'S1', 'backtest', ?, datetime('now'))", (json.dumps({"total_trades": 50}),)
        )
    ready = lifecycle.read_strategy_gate_report("S1")
    assert ready["promotion_ready"] and ready["agent_may_promote"]
    with get_db() as conn:
        conn.execute(
            "INSERT INTO approvals(approval_type, target_type, target_id, requested_status, status, actor, "
            "created_at, updated_at) VALUES ('strategy_promotion_approval','strategy','S1','gauntlet',"
            "'pending_approval','system',datetime('now'),datetime('now'))"
        )
    report = lifecycle.read_strategy_gate_report("S1")
    assert report["status"] == "awaiting_operator"
    assert report["agent_may_promote"] is False and report["promotion_ready"] is False
    assert report["next_action"]["key"] == "review_approval"
    assert not report["failed_gates"]


def test_gate_failure_or_missing_report_cannot_trigger_legacy_promotion_advice(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def outage(path: str, params: dict | None = None) -> dict:
        calls.append(path)
        raise ForvenAPIError(500, "Unavailable", "GET", path)

    client = ForvenAgentClient()
    monkeypatch.setattr(client, "get", outage)
    with pytest.raises(ForvenAPIError):
        client.get_gate_report("S1")
    assert calls == ["/api/lifecycle/strategies/S1/gate-report"]


def test_failed_gauntlet_lookup_is_unknown_not_merit(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _strategy("gauntlet")
    monkeypatch.setattr("forven.gauntlet.status.get_strategy_gauntlet_status", lambda sid: {
        "ok": True, "ready_for_paper": False, "promotion_reason": "Promotion gate unavailable: storage busy",
    })
    strategy = explain_strategy("S1")["strategy"]
    assert strategy["status"] == "waiting_evidence"
    assert strategy["blockers"][0]["kind"] == "evidence"
    assert strategy["blockers"][0]["code"] == "gate_unavailable"
    assert strategy["next_action"]["key"] == "retry"


def test_queue_inventory_matches_agent_cli_and_mcp(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from forven.agent import cli
    from forven.mcp_server.server import build_server

    _strategy("quick_screen")
    create_or_get_workflow(strategy_id="S1")
    data = lifecycle.read_pipeline_activity()
    client = StubClient(responses={"/api/lifecycle/pipeline/activity": data})
    monkeypatch.setattr(ForvenAgentClient, "get", client.get)
    assert cli.main(["pipeline"]) == 0
    assert json.loads(capsys.readouterr().out) == data
    _, mcp = asyncio.run(build_server(client=client).call_tool("forven_get_gate_report", {}))
    assert mcp == data
    assert data["workflows"]["queued"] == 1


def test_eligible_for_probation_never_authorizes_an_agent(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _strategy("paper")
    monkeypatch.setattr("forven.probation.entry_check", lambda sid: {
        "eligible": True, "failing": [], "confirmation": {"matched": 5},
        "need_trades": 5, "need_days": 0, "paper_days": 12, "paper_return_pct": 1.0, "last_matched_at": None,
    })
    report = lifecycle.read_strategy_gate_report("S1")
    assert report["promotion_ready"] is True and report["target_stage"] == "probation"
    assert report["next_action"]["key"] == "start_probation"
    assert not report["agent_may_promote"] and "operator" in report["next_actions"][-1]


def test_unknown_evidence_is_not_a_pass_or_a_rejection(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _strategy("quick_screen")

    def unavailable(*args: object, **kwargs: object) -> None:
        raise RuntimeError("Cannot evaluate the strategy")

    monkeypatch.setattr("forven.policy.evaluate_promotion", unavailable)
    report = lifecycle.read_strategy_gate_report("S1")
    assert report["ok"] is False and report["error"] == "evidence_unavailable"
    assert report["promotion_ready"] is None and not report["agent_may_promote"]
    assert "retry" in report["next_actions"][0]


def test_client_never_promotes_from_a_legacy_or_mismatched_report(monkeypatch: pytest.MonkeyPatch) -> None:
    client = ForvenAgentClient()
    responses = {
        "/api/lifecycle/strategies/S1/gate-report": {},
        "/api/strategies/S1/container": {"configuration": {"stage": "paper"}, "strategy": {"stage": "gauntlet"}},
        "/api/lifecycle/strategies/S1/paper-live-readiness": {"ready": True},
    }
    monkeypatch.setattr(client, "get", lambda path: responses[path])
    report = client.get_gate_report("S1")
    assert report["legacy"] and report["stage"] == "paper"
    assert not report["agent_may_promote"]
    responses["/api/lifecycle/strategies/S1/gate-report"] = {
        "ok": True, "strategy_id": "S2", "agent_may_promote": True,
    }
    with pytest.raises(ValueError, match="did not match"):
        client.get_gate_report("S1")


def test_gate_report_requires_a_successful_untrashed_backtest(forven_db: Path) -> None:
    _strategy("quick_screen", metrics={
        "sharpe": 0.6, "profit_factor": 1.4, "total_return_pct": 0.08, "max_drawdown_pct": 0.05, "total_trades": 50,
    })
    with get_db() as conn:
        for rid, payload in (("failed", {"total_trades": 2, "status": "failed"}),
                             ("empty", {"total_trades": 0}), ("trashed", {"total_trades": 2}),
                             ("invalid", {"total_trades": "Infinity"})):
            conn.execute(
                "INSERT INTO backtest_results (result_id, strategy_id, result_type, metrics_json, created_at) "
                "VALUES (?, 'S1', 'backtest', ?, datetime('now'))", (rid, json.dumps(payload)),
            )
        conn.execute("INSERT INTO backtest_result_trash VALUES ('trashed', datetime('now'))")
    report = lifecycle.read_strategy_gate_report("S1")
    assert not report["agent_may_promote"]
    assert report["status"] == "waiting_evidence"
    assert report["blockers"][0]["reason_code"] == "canonical_backtest_required"
    assert not report["failed_gates"]
    with get_db() as conn:
        conn.execute("DELETE FROM backtest_result_trash WHERE result_id='trashed'")
    assert lifecycle.read_strategy_gate_report("S1")["agent_may_promote"]


def test_affected_validation_steps_survive_transition_and_report(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import brain, policy

    _strategy("gauntlet", metrics={"total_trades": 60, "sharpe": 1.4})

    reason = policy.GateRejection(
        "Rerun stale validation", reason_code="missing_evidence", validation_steps=("walk_forward", "parameter_jitter"),
    )
    monkeypatch.setattr(brain, "evaluate_promotion", lambda *args, **kwargs: (False, reason))
    monkeypatch.setattr("forven.strategies.registry.runtime_unloadable_reason", lambda *args, **kwargs: None)
    monkeypatch.setattr("forven.gauntlet.status.get_strategy_gauntlet_status", lambda sid: {
        "ok": True, "ready_for_paper": False, "promotion_reason": str(reason),
        "promotion_reason_code": "missing_evidence", "validation_steps": list(reason.validation_steps),
    })
    result = brain.transition_stage("S1", "paper")
    assert result["validation_steps"] == list(reason.validation_steps)
    with get_db() as conn:
        details = conn.execute(
            "SELECT details_json FROM strategy_events WHERE strategy_id='S1' ORDER BY id DESC LIMIT 1",
        ).fetchone()
    assert json.loads(details["details_json"])["validation_steps"] == list(reason.validation_steps)
    report = lifecycle.read_strategy_gate_report("S1")
    assert report["blockers"][0]["reason_code"] == "missing_evidence"
    assert report["blockers"][0]["validation_steps"] == list(reason.validation_steps)


def test_reports_do_not_present_a_newer_example_or_what_if_as_gate_evidence(forven_db: Path) -> None:
    from forven.pipeline_explain import explain_pipeline

    _strategy("quick_screen")
    with get_db() as conn:
        for rid, config, result_type in [
            ("baseline", {}, "backtest"), ("alternate", {"what_if": True}, "backtest"),
            ("offline", {"offline_example": True}, "backtest"), ("example", {}, "example"),
            ("trashed", {}, "backtest"),
        ]:
            conn.execute(
                "INSERT INTO backtest_results (result_id, strategy_id, result_type, metrics_json, config_json, created_at) "
                "VALUES (?, 'S1', ?, ?, ?, datetime('now'))",
                (rid, result_type, json.dumps({"total_trades": 10}), json.dumps(config)),
            )
        conn.execute("INSERT INTO backtest_result_trash VALUES ('trashed', datetime('now'))")
    assert lifecycle.read_strategy_gate_report("S1")["latest_result"]["result_id"] == "baseline"
    assert explain_pipeline()["strategies"][0]["evidence"]["last_backtest_id"] == "baseline"


@pytest.mark.parametrize(("reruns", "action", "text"), [
    ({"walk_forward": "scheduled", "parameter_jitter": "scheduled"}, "wait", "scheduled"),
    ({"walk_forward": "scheduled", "parameter_jitter": "exhausted"}, "run_validation_suite", "parameter jitter (exhausted)"),
    ({"walk_forward": "held", "parameter_jitter": "scheduled"}, "run_validation_suite", "walk forward (held)"),
])
def test_current_workflow_distinguishes_scheduled_repairs_from_manual_holds(
    forven_db: Path, reruns: dict[str, str], action: str, text: str,
) -> None:
    from forven.gauntlet.engine import block_step, claim_next_step

    _strategy("quick_screen")
    step = claim_next_step(create_or_get_workflow(strategy_id="S1")["id"])
    block_step(step["id"], "blocked_runtime", message="Evidence no longer matches the current run", payload={
        "reason_code": "stale_validation", "validation_reruns": reruns,
        "transition": {"validation_steps": ["walk_forward"]},
    })
    report = lifecycle.read_strategy_gate_report("S1")
    assert report["status"] == "waiting_evidence" and report["failed_gates"] == []
    assert report["blockers"][0]["validation_reruns"] == reruns
    assert report["blockers"][0]["validation_steps"] == ["walk_forward", "parameter_jitter"]
    assert report["next_action"]["key"] == action
    assert text in report["next_action"]["label"]


def test_pending_holdout_nested_in_a_legacy_gate_failure_is_never_merit(forven_db: Path) -> None:
    from forven.gauntlet.engine import block_step, claim_next_step

    _strategy("quick_screen")
    step = claim_next_step(create_or_get_workflow(strategy_id="S1")["id"])
    block_step(step["id"], "failed_gate", message="Evaluation has not returned", payload={
        "transition": {"reason_code": "gate_failure", "gate_reason_code": "holdout_pending"},
    })
    report = lifecycle.read_strategy_gate_report("S1")
    assert report["status"] == "waiting_evidence" and report["failed_gates"] == []
    assert report["blockers"][0]["reason_code"] == "holdout_pending"
    assert report["next_action"]["key"] == "wait"


def test_measured_holdout_failure_does_not_recommend_retuning(forven_db: Path) -> None:
    from forven.gauntlet.engine import block_step, claim_next_step

    _strategy("quick_screen")
    step = claim_next_step(create_or_get_workflow(strategy_id="S1")["id"])
    block_step(step["id"], "failed_gate", message="Held-back check failed", payload={"reason_code": "holdout_reject"})
    report = lifecycle.read_strategy_gate_report("S1")
    assert report["status"] == "blocked_merit" and report["failed_gates"]
    assert report["next_action"]["key"] == "new_candidate"
    assert "Do not tune" in report["next_action"]["label"]


@pytest.mark.parametrize(("args", "tool", "payload", "path"), [
    (["result", "BT 1"], "forven_get_result", {"result_id": "BT 1"}, "/api/results/BT%201"),
    (["readiness", "--strategy", "S 1"], "forven_get_data_readiness", {"strategy_id": "S 1"}, "/api/data/readiness/strategy/S%201"),
    (["robustness-result", "R 1"], "forven_get_robustness_result", {"result_id": "R 1"}, "/api/robustness/results/R%201"),
    (["probation"], "forven_get_probation", {}, "/api/probation"),
    (["probation", "S 1"], "forven_get_probation", {"strategy_id": "S 1"}, "/api/probation/strategies/S%201"),
])
def test_agent_validation_and_probation_reads_match_mcp(
    args: list[str], tool: str, payload: dict[str, str], path: str,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from forven.agent import cli
    from forven.mcp_server.server import build_server

    response = {"ok": True, "checked": "current"}
    client = StubClient(responses={path: response})
    monkeypatch.setattr(ForvenAgentClient, "get", client.get)
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == response
    _, mcp = asyncio.run(build_server(client=client).call_tool(tool, payload))
    assert mcp == response
    assert client.calls == [("GET", path, None)] * 2


@pytest.mark.parametrize(("target", "authority", "ready"), [
    ("gauntlet", True, None), ("paper", True, True), ("paper", False, True),
    ("probation", False, None), ("live_graduated", False, None), (None, False, None),
])
def test_mcp_paper_readiness_never_relabels_another_decision(
    target: str | None, authority: bool, ready: bool | None,
) -> None:
    from forven.mcp_server.server import build_server

    report = {
        "ok": True, "strategy_id": "S1", "target_stage": target,
        "agent_may_promote": authority, "promotion_ready": True,
    }
    client = StubClient(responses={"/api/lifecycle/strategies/S1/gate-report": report})
    _, result = asyncio.run(build_server(client=client).call_tool("forven_get_paper_readiness", {"strategy_id": "S1"}))
    assert result["target_status"] == target
    assert result["paper_ready"] is ready
    assert result["agent_may_start_paper"] is (target == "paper" and authority)
    assert client.calls == [("GET", "/api/lifecycle/strategies/S1/gate-report", None)]
