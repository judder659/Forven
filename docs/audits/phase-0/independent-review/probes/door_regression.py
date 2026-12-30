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
from forven.gauntlet import status, tasks
from forven.gauntlet.settings import build_settings_snapshot
from forven.robustness import engine
from tests.gauntlet_artifact_fixtures import passing_payloads
from tests.test_confirmation_validation_binding import _bind_execution, candidate as candidate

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


@pytest.mark.parametrize("step", ["monte_carlo", "cost_stress"])
@pytest.mark.parametrize("evidence", ["absent", "failed", "passed"])
@pytest.mark.parametrize("profile", ["defaults", "explicit_all"])
def test_enforced_paper_tests(
    candidate: dict, step: str, evidence: str, profile: str,
) -> None:
    _bind_execution()
    sid = candidate["strategy_id"]
    # The repository's candidate fixture explicitly requires every test.
    # Restore the empty profile to exercise the actual shipped defaults.
    if profile == "defaults":
        kv_set("forven:pipeline_thresholds", {})
    config = policy.load_pipeline_config()
    assert paper_door.resolve(config)[step] == "enforce"
    snapshot = stamp_engine_version(build_settings_snapshot())
    with get_db() as conn:
        conn.execute(
            "UPDATE gauntlet_workflows SET settings_snapshot_json=? WHERE id=?",
            (json.dumps(snapshot), candidate["id"]),
        )
        if evidence == "absent":
            conn.execute("DELETE FROM backtest_results WHERE result_id=?", (step,))
        elif evidence == "failed":
            scores = passing_payloads()[step]
            scores["verdict"] = "FAIL"
            if step == "monte_carlo":
                scores["percentile_score"] = 0.05
            else:
                scores["stressed_sharpe"] = scores["stressed"]["sharpe_ratio"] = 0.1
                scores["degradation_pct"] = 92.3
            conn.execute(
                "UPDATE backtest_results SET metrics_json=? WHERE result_id=?",
                (json.dumps(scores), step),
            )
    passed, reason = policy.evaluate_promotion(sid, "gauntlet", "paper", dry_run=True)
    panel = status.get_strategy_gauntlet_status(sid)
    assert panel["ready_for_paper"] is passed, panel.get("promotion_reason")
    result = brain.transition_stage(sid, "paper", actor="system")
    approval = result.get("approval_id")
    if approval:
        assert result["reason_code"] == "operator_promotion_approval_required", result
        assert post_approve_approval(approval, ApprovalDecisionBody(actor="operator"))["ok"]
    with get_db() as conn:
        stage = conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0]
        events = conn.execute(
            "SELECT COUNT(*) FROM strategy_events WHERE strategy_id=? AND to_state='paper'", (sid,),
        ).fetchone()[0]
        assert not conn.execute("SELECT 1 FROM backtest_results WHERE result_type='holdout'").fetchone()
    assert (stage == "paper") is passed, (reason, result)
    assert events == int(passed)
    assert (stage == "paper") is (evidence == "passed"), (
        snapshot["gauntlet"]["required_tests"], reason, approval, stage, events,
    )


@pytest.mark.parametrize("step", ["monte_carlo", "cost_stress"])
def test_default_workflow_must_block_missing_evidence(
    forven_db: object, step: str,
) -> None:
    snapshot = build_settings_snapshot()
    result = tasks._robustness_outcome(
        step, {"error": "synthetic evidence unavailable"},
        required_tests=snapshot["gauntlet"]["required_tests"],
    )
    assert result.get("status") == "blocked_runtime", result

