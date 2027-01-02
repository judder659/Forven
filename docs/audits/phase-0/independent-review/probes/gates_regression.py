"""Paper admission must enforce the seven advertised gates under the shipped policy."""

from __future__ import annotations

import json
import socket
from typing import NoReturn

import pytest

from forven import brain, notifications, paper_door, policy, research_holdout
from forven.control_plane.approvals import post_approve_approval
from forven.control_plane.models import ApprovalDecisionBody
from forven.db import get_db, kv_set
from forven.engine_provenance import stamp_engine_version
from forven.exchange import hyperliquid
from forven.gauntlet import status
from forven.gauntlet.settings import build_settings_snapshot
from forven.robustness import engine
from tests.gauntlet_artifact_fixtures import passing_payloads
from tests.test_confirmation_validation_binding import _bind_execution, candidate as candidate
from tests import test_promotion_execution_contract as contract_fixture
from tests.test_paper_evidence import _fit

pytestmark = [pytest.mark.dsr_gate_default, pytest.mark.gate_plan_defaults]


@pytest.fixture(autouse=True)
def deny_network_and_holdout(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("No network or holdout evaluation permitted")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr(policy, "holdout_gate_reason", denied)
    monkeypatch.setattr(research_holdout, "unsealed", denied)
    for name in ("ensure_holdout", "run_holdout_submit", "_run_holdout_analysis"):
        monkeypatch.setattr(engine, name, denied)
    for name in ("market_order", "limit_order", "cancel_order", "cancel_all_orders", "close_position"):
        monkeypatch.setattr(hyperliquid, name, denied)
    monkeypatch.setattr(notifications, "_deliver_notification", denied)


@pytest.mark.parametrize("step", [
    "walk_forward", "param_jitter", "cost_coverage", "portfolio_correlation", "side_expectancy",
])
@pytest.mark.parametrize("evidence", ["absent", "failed", "passed"])
def test_additional_paper_gates(
    candidate: dict, monkeypatch: pytest.MonkeyPatch, step: str, evidence: str,
) -> None:
    sid = candidate["strategy_id"]
    if step == "side_expectancy":
        contract = contract_fixture._contract
        monkeypatch.setattr(contract_fixture, "_contract", lambda: contract(trade_mode="both"))
    if step == "walk_forward" and evidence == "failed":
        scores = passing_payloads()[step]
        scores["verdict"] = "FAIL"
        for fold in scores["splits"]:
            fold["oos_sharpe"] = -0.5
        _bind_execution(scores)
    else:
        _bind_execution()
    kv_set("forven:pipeline_thresholds", {})
    config = policy.load_pipeline_config()
    assert paper_door.resolve(config)[step] == "enforce"
    snapshot = stamp_engine_version(build_settings_snapshot())
    with get_db() as conn:
        conn.execute(
            "UPDATE gauntlet_workflows SET settings_snapshot_json=? WHERE id=?",
            (json.dumps(snapshot), candidate["id"]),
        )
        if step in ("walk_forward", "param_jitter") and evidence == "absent":
            conn.execute("DELETE FROM backtest_results WHERE result_id=?", (step,))
        elif step == "param_jitter" and evidence == "failed":
            conn.execute(
                """UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.pass_rate',0.1,
                '$.verdict','FAIL') WHERE result_id='param_jitter'""",
            )
        elif step == "cost_coverage" and evidence != "passed":
            conn.execute(
                "UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.avg_trade_pct',?) WHERE result_id='new'",
                (None if evidence == "absent" else 0,),
            )
        elif step == "portfolio_correlation" and evidence != "passed":
            if evidence == "absent":
                _fit(monkeypatch, status="unavailable", reason="incomplete_peer_coverage")
            else:
                _fit(monkeypatch, status="measured", reason=None, verdict="FAIL", max_peer_corr=0.97)
        elif step == "side_expectancy" and evidence != "absent":
            sides = {
                "long": {"total_trades": 30, "total_return_pct": 0.2, "profit_factor": 1.7},
                "short": {"total_trades": 30, "total_return_pct": -0.07 if evidence == "failed" else 0.07,
                          "profit_factor": 0.2 if evidence == "failed" else 1.6},
            }
            conn.execute(
                "UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.by_side',json(?)) WHERE result_id='new'",
                (json.dumps(sides),),
            )
    passed, reason = policy.evaluate_promotion(sid, "gauntlet", "paper", dry_run=True)
    assert passed is (evidence == "passed"), reason
    panel = status.get_strategy_gauntlet_status(sid)
    assert panel["ready_for_paper"] is passed, panel.get("promotion_reason")
    result = brain.transition_stage(sid, "paper", actor="system")
    approval = result.get("approval_id")
    if approval:
        assert passed and result["reason_code"] == "operator_promotion_approval_required", result
        assert post_approve_approval(approval, ApprovalDecisionBody(actor="operator"))["ok"]
    with get_db() as conn:
        stage = conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0]
        events = conn.execute(
            "SELECT COUNT(*) FROM strategy_events WHERE strategy_id=? AND to_state='paper'", (sid,),
        ).fetchone()[0]
        assert not conn.execute("SELECT 1 FROM backtest_results WHERE result_type='holdout'").fetchone()
    assert (stage == "paper") is passed, (reason, result)
    assert events == int(passed)
