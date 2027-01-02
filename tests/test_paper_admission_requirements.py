"""Paper admission uses measured evidence from the policy in force at review."""

from __future__ import annotations

import json
import socket
from typing import NoReturn

import pytest
from fastapi import HTTPException

from forven import brain, db, notifications, paper_door, policy, research_holdout
from forven.control_plane.approvals import post_approve_approval
from forven.control_plane.models import ApprovalDecisionBody
from forven.engine_provenance import stamp_engine_version
from forven.gauntlet import status, tasks
from forven.gauntlet.settings import build_settings_snapshot
from forven.robustness import engine
from tests.gauntlet_artifact_fixtures import passing_payloads
from tests.test_confirmation_validation_binding import _bind_execution, candidate as candidate
from tests.test_pipeline_stance_transitions import _save

pytestmark = [pytest.mark.gate_plan_defaults, pytest.mark.dsr_gate_default]

_KEY = "forven:pipeline_thresholds"
_DEFAULT = ["walk_forward", "param_jitter", "monte_carlo", "cost_stress"]
_STEPS = ["walk_forward", "parameter_jitter", "monte_carlo", "cost_stress"]


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("Paper admission must not make network calls or use a protected trial")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr(notifications, "_deliver_notification", denied)
    monkeypatch.setattr(research_holdout, "unsealed", denied)
    monkeypatch.setattr(engine, "run_holdout_submit", denied)
    monkeypatch.setattr(engine, "ensure_holdout", denied)
    monkeypatch.setattr(policy, "holdout_gate_reason", denied)


def _prepare(workflow: dict, *, legacy: bool = False) -> dict:
    _bind_execution()
    db.kv_set(_KEY, {})
    snapshot = stamp_engine_version(build_settings_snapshot())
    assert snapshot["gauntlet"]["required_tests"] == _STEPS
    if legacy:
        snapshot.pop("paper_policy_version")
        snapshot.pop("paper_door")
        snapshot["gauntlet"]["required_tests"] = _STEPS[:2]
    frozen = json.dumps(snapshot)
    with db.get_db() as conn:
        conn.execute("UPDATE gauntlet_workflows SET settings_snapshot_json=? WHERE id=?", (frozen, workflow["id"]))
    return {**workflow, "settings_snapshot_json": frozen}


def _replace(kind: str, state: str) -> dict:
    scores = passing_payloads()[kind]
    if state == "absent":
        with db.get_db() as conn:
            conn.execute("DELETE FROM backtest_results WHERE result_id=?", (kind,))
        return {"error": "no measurement"}
    if state == "invalid":
        scores = {"verdict": "PASS"}
    if state == "ungraded":
        del scores["verdict"]
    if state == "failed":
        scores["verdict"] = "FAIL"
        if kind == "monte_carlo":
            scores["percentile_score"] = .05
        else:
            scores["stressed_sharpe"] = scores["stressed"]["sharpe_ratio"] = .1
            scores["degradation_pct"] = 92.3
    with db.get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json=? WHERE result_id=?", (json.dumps(scores), kind))
    return {**scores, "persisted_result_id": kind}


def _assert_stage(workflow: dict, expected: str) -> None:
    with db.get_db() as conn:
        sid = workflow["strategy_id"]
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == expected
        assert conn.execute(
            "SELECT count(*) FROM strategy_events WHERE strategy_id=? AND to_state='paper'", (sid,)
        ).fetchone()[0] == int(expected == "paper")
        assert not conn.execute("SELECT 1 FROM backtest_results WHERE result_type='holdout'").fetchone()
        assert conn.execute(
            "SELECT settings_snapshot_json FROM gauntlet_workflows WHERE id=?", (workflow["id"],)
        ).fetchone()[0] == workflow["settings_snapshot_json"]


@pytest.mark.parametrize("kind", ["monte_carlo", "cost_stress"])
@pytest.mark.parametrize("state", ["absent", "invalid", "ungraded", "failed", "passed"])
@pytest.mark.parametrize("legacy", [False, True])
def test_workflow_status_and_normal_approval_share_the_current_battery(
    candidate: dict, kind: str, state: str, legacy: bool,
) -> None:
    workflow = _prepare(candidate, legacy=legacy)
    sid = workflow["strategy_id"]
    response = _replace(kind, state)
    required = tasks._required_tests(workflow)
    assert required == _STEPS
    step = tasks._robustness_outcome(kind, response, required_tests=required)
    ok, reason = policy.evaluate_promotion(sid, "gauntlet", "paper", dry_run=True)
    panel = status.get_strategy_gauntlet_status(sid)
    readiness = policy.check_promotion_readiness(sid)
    artifacts = next(step for step in readiness["steps"] if step["name"] == "validation_artifacts")
    assert panel["required_tests"] == required
    assert panel["ready_for_paper"] is ok is (state == "passed")
    assert readiness["ready"] is ok
    transition = brain.transition_stage(sid, "paper", actor="system")
    if ok:
        assert step["status"] == "passed" and not panel["missing_required"]
        assert panel["paper_evidence"]["required_tests"] == sorted(required)
        assert transition["reason_code"] == "operator_promotion_approval_required"
        assert post_approve_approval(transition["approval_id"], ApprovalDecisionBody(actor="operator"))["ok"]
        _assert_stage(workflow, "paper")
    else:
        assert not transition.get("approval_id") and kind in panel["missing_required"]
        assert panel["promotion_reason_code"] == transition["gate_reason_code"] == reason.reason_code
        assert artifacts["reason_code"] == reason.reason_code
        if state == "failed":
            assert artifacts["actionable"] is None and not artifacts["validation_steps"]
            assert step["status"] == panel["tests"][kind]["status"] == "failed_gate"
            assert policy.classify_rejection_reason(reason) == ("robustness_reject", "merit")
        else:
            assert step["status"] == "blocked_runtime" and not step.get("merit")
            assert policy.classify_rejection_reason(reason) == ("missing_evidence", "evidence")
            assert reason.validation_steps == (kind,)
        _assert_stage(workflow, "gauntlet")


@pytest.mark.parametrize("kind", ["monte_carlo", "cost_stress"])
@pytest.mark.parametrize("state", ["absent", "failed"])
def test_loss_of_required_evidence_after_approval_request_holds_the_entry(
    candidate: dict, kind: str, state: str,
) -> None:
    workflow = _prepare(candidate, legacy=True)
    requested = brain.transition_stage(workflow["strategy_id"], "paper", actor="system")
    _replace(kind, state)
    with pytest.raises(HTTPException):
        post_approve_approval(requested["approval_id"], ApprovalDecisionBody(actor="operator"))
    _assert_stage(workflow, "gauntlet")


def test_policy_change_during_final_approval_invalidates_the_grade(
    candidate: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _prepare(candidate)
    requested = brain.transition_stage(workflow["strategy_id"], "paper", actor="system")
    original = brain.evaluate_promotion
    changes = []

    def change_after_grading(*args: object, **kwargs: object) -> tuple[bool, str]:
        decision = original(*args, **kwargs)
        assert decision[0], decision[1]
        changes.append("cutoff")
        broken = {"enabled": True, "roll": "manual", "cutoff": ""}
        db.kv_set("forven:settings", {"research_settings": {"research_holdout": broken}})
        return decision

    monkeypatch.setattr(brain, "evaluate_promotion", change_after_grading)
    with pytest.raises(HTTPException, match="evidence"):
        post_approve_approval(requested["approval_id"], ApprovalDecisionBody(actor="operator"))
    assert changes == ["cutoff"]
    _assert_stage(workflow, "gauntlet")


@pytest.mark.parametrize("kind", ["monte_carlo", "cost_stress"])
def test_observe_allows_only_a_measured_failure_and_strict_still_blocks(candidate: dict, kind: str) -> None:
    workflow = _prepare(candidate)
    sid = workflow["strategy_id"]
    _save(paper_door={kind: "observe"})
    response = _replace(kind, "failed")
    assert tasks._robustness_outcome(kind, response, required_tests=tasks._required_tests(workflow))["recorded_at_paper_door"]
    assert policy.evaluate_promotion(sid, "gauntlet", "paper", dry_run=True)[0]
    assert policy.check_promotion_readiness(sid)["ready"]
    _save(paper_door={"mode": "strict"})
    assert not policy.evaluate_promotion(sid, "gauntlet", "paper", dry_run=True)[0]
    _save(paper_door={"mode": "research"})
    _replace(kind, "absent")
    ok, reason = policy.evaluate_promotion(sid, "gauntlet", "paper", dry_run=True)
    assert not ok and reason.reason_code == "missing_evidence"
    _assert_stage(workflow, "gauntlet")


@pytest.mark.parametrize("invalid", [" ", None, "unknown"])
def test_damaged_default_cannot_drop_unmeasured_requirements(candidate: dict, invalid: object) -> None:
    workflow = _prepare(candidate)
    _replace("monte_carlo", "absent")
    _replace("cost_stress", "absent")
    db.kv_set(_KEY, {"pipeline_preset": "default", "gauntlet": {"required_tests": [*_DEFAULT[:2], invalid]}})
    assert set(_DEFAULT) <= policy.required_paper_tests(db.kv_get(_KEY))
    ok, reason = policy.evaluate_promotion(workflow["strategy_id"], "gauntlet", "paper", dry_run=True)
    assert not ok and reason.reason_code == "missing_evidence"
    _assert_stage(workflow, "gauntlet")


def test_upgrade_of_materialized_defaults_does_not_overwrite_an_explicit_subset(forven_db: object) -> None:
    policy_now = _save(paper_pool={"max_strategies": 7})
    assert policy_now["pipeline_preset"] == "default"
    assert set(paper_door.describe(policy_now)["enforced_at_paper"]) == {
        *_DEFAULT, "cost_coverage", "portfolio_correlation", "side_expectancy",
    }
    # Reconstruct the prior Default as persisted by the same unrelated edit.
    old = db.kv_get(_KEY)
    old["gauntlet"]["required_tests"] = _DEFAULT[:2]
    db.kv_set(_KEY, old)
    assert policy.required_paper_tests(old) == set(_DEFAULT)
    for _ in range(2):
        saved = _save(gauntlet_auto_quick_screen_enabled=False)
        assert saved["gauntlet"]["required_tests"] == _DEFAULT
        assert saved["paper_pool"]["max_strategies"] == 7
        assert db.kv_get(_KEY)["gauntlet"]["required_tests"] == _DEFAULT
        assert build_settings_snapshot()["gauntlet"]["required_tests"] == _STEPS
    for chosen in (_DEFAULT[:2], ["walk_forward", "parameter_generator"], []):
        _save(gauntlet={"required_tests": chosen})
        saved = _save(gauntlet_auto_quick_screen_enabled=True)
        assert saved["pipeline_preset"] == "custom"
        assert saved["gauntlet"]["required_tests"] == chosen
        expected = set(_DEFAULT[:2]) if chosen else {*_DEFAULT, "regime_split"}
        assert policy.required_paper_tests(db.kv_get(_KEY)) == expected
        assert {paper_door.test_for_step(key) for key in tasks._required_tests({
            "settings_snapshot_json": json.dumps(build_settings_snapshot()),
        })} == expected
    assert _save(pipeline_preset="default")["gauntlet"]["required_tests"] == _DEFAULT
