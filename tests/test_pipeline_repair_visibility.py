"""Evidence selection must agree with the work a blocked paper gate schedules."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from forven import policy
from forven.db import get_db, kv_get
from forven.gauntlet import engine, status, store, tasks
from forven.util import params_fingerprint
from tests.test_gauntlet_upgrade_integrity import _candidate
from tests.test_gauntlet_workflow_status import _rescued_walk_forward_setup
from tests.test_pipeline_validation_consistency import _insert
from tests.test_robustness_score_skips_nonresult_rows import _create_strategy


@pytest.mark.parametrize("flag", ["what_if", "offline_example"])
def test_hidden_old_upstream_run_cannot_spend_engine_revalidation_slot(forven_db: object, flag: str) -> None:
    sid, wid = _candidate(kind="backtest")
    with get_db() as conn:
        conn.execute(
            "UPDATE gauntlet_steps SET status='passed', result_id=? WHERE workflow_id=? AND step_key='quick_screen'",
            (f"old-{sid}", wid),
        )
        conn.execute("UPDATE backtest_results SET config_json=json_set(config_json, ?, 1)", (f"$.{flag}",))
        assert not engine._latest_verdict_artifacts_stale(conn, sid)
    assert engine.requeue_stale_engine_artifacts()["reset"] == 0
    assert kv_get(engine._engine_rebaseline_marker_key(sid)) is None


@pytest.mark.parametrize("invalid", ["empty", "non_object", "broken", "error", "pending", "different_params"])
def test_no_result_cannot_reorder_a_genuine_verdict_or_supply_a_freshness_exception(
    forven_db: object, invalid: str,
) -> None:
    sid = _create_strategy()
    _insert(sid, "measured", {"verdict": "PASS"}, {"status": "succeeded"}, kind="walk_forward", seconds=6)
    _insert(sid, "opt", {"best_params": {"rsi_period": 14}}, {}, kind="optimization", seconds=3)
    config = {"status": "succeeded", "params_hash": params_fingerprint({"rsi_period": 14})}
    metrics = {"verdict": "PASS"}
    if invalid == "empty":
        metrics.update(splits=[], total_oos_trades=0)
    if invalid == "error":
        config["status"] = "failed"
    elif invalid == "pending":
        config["status"] = "running"
    elif invalid == "different_params":
        config["params_hash"] = "different"
    _insert(sid, "invalid", metrics, config, kind="walk_forward")
    if invalid in {"non_object", "broken"}:
        with get_db() as conn:
            conn.execute("UPDATE backtest_results SET metrics_json=? WHERE result_id='invalid'",
                         ("[]" if invalid == "non_object" else "{",))
    for gate in (policy._check_artifact_ordering, policy._check_validation_freshness):
        ok, reason = gate(sid, ["walk_forward"])
        assert not ok and "walk_forward" in reason
    _insert(sid, "real", {"verdict": "PASS"}, {}, kind="walk_forward")
    assert policy._check_artifact_ordering(sid, ["walk_forward"])[0]
    assert policy._check_validation_freshness(sid, ["walk_forward"])[0]


@pytest.mark.parametrize("state", ["failed", "submitted", "running", "cancelled"])
def test_only_genuine_jobs_supply_gate_artifact_counts(forven_db: object, state: str) -> None:
    sid = _create_strategy()
    _insert(sid, "opt", {}, {"status": state}, kind="optimization")
    _insert(sid, "walk", {"status": state}, {}, kind="walk_forward")
    _insert(sid, "empty", {"splits": []}, {"status": "succeeded"}, kind="walk_forward")
    assert policy._load_gauntlet_artifact_counts(sid) == {"optimization": 0, "walk_forward": 0}
    if state in {"submitted", "running"}:
        ok, reason = policy._evaluate_gauntlet_gate(sid, policy.DEFAULT_PIPELINE_CONFIG)
        assert not ok and reason.reason_code == "validation_in_flight"
    _insert(sid, "m", {"verdict": "PASS"}, {"status": "succeeded"}, kind="walk_forward")
    assert policy._load_gauntlet_artifact_counts(sid) == {"optimization": 0, "walk_forward": 1}


@pytest.mark.parametrize("case", ["expired", "failed", "hidden", "cancelled", "hidden_output", "cancelled_output", "missing"])
def test_old_passed_step_cannot_rescue_a_missing_draw_and_wait_forever(
    forven_db: object, case: str,
) -> None:
    sid = _rescued_walk_forward_setup({"rescued_by_fold_pass_rate": True, "wfa_verdict_raw": "FAIL"})
    workflow = store.get_latest_workflow_for_strategy(sid)
    output_only = case.endswith("_output")
    case = case.removesuffix("_output")
    with get_db() as conn:
        if output_only:
            conn.execute(
                "UPDATE gauntlet_steps SET result_id=NULL, output_json=json_set(output_json,'$.result_id','WF-R1') "
                "WHERE workflow_id=? AND step_key='walk_forward'", (workflow["id"],),
            )
        if case == "missing":
            conn.execute("DELETE FROM backtest_results WHERE result_id='WF-R1'")
        elif case == "hidden":
            conn.execute("INSERT INTO backtest_result_trash VALUES ('WF-R1', datetime('now'))")
        else:
            stamp = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
            config = {"status": "running" if case == "expired" else case}
            conn.execute("UPDATE backtest_results SET config_json=?, created_at=? WHERE result_id='WF-R1'",
                         (json.dumps(config), stamp))
    assert policy._check_validation_in_flight(sid)[0]
    current = status.get_strategy_gauntlet_status(sid)
    assert current["tests_passed"] == 0 and "walk_forward" in current["missing_required"]
    assert not current["tests"]["walk_forward"].get("rescued_by_fold_pass_rate")
    action = tasks.run_paper_promotion_gate(workflow, {})
    detail = store.get_workflow_detail(workflow["id"])
    step = next(step for step in detail["steps"] if step["step_key"] == "walk_forward")
    assert action["merit"] is False
    if case in {"hidden", "cancelled"}:
        assert action["status"] == "blocked_operator" and not action["retryable"]
        assert action["validation_reruns"]["walk_forward"] == "removed"
        assert step["status"] == "passed"
        assert step["result_id"] == (None if output_only else "WF-R1")
        if output_only:
            assert json.loads(step["output_json"])["result_id"] == "WF-R1"
        assert "restore" in action["message"].lower()
    else:
        assert action["status"] == "blocked_runtime"
        assert action["validation_reruns"]["walk_forward"] == "scheduled"
        assert step["status"] == "queued"


def test_recent_unfinished_result_cannot_be_turned_into_a_historical_rescue_or_requeued(forven_db: object) -> None:
    sid = _rescued_walk_forward_setup({"rescued_by_fold_pass_rate": True, "wfa_verdict_raw": "FAIL"})
    workflow = store.get_latest_workflow_for_strategy(sid)
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET config_json=?, created_at=? WHERE result_id='WF-R1'",
                     (json.dumps({"status": "running"}), datetime.now(timezone.utc).isoformat()))
    current = status.get_strategy_gauntlet_status(sid)
    assert current["tests_passed"] == 0 and current["tests"]["walk_forward"]["status"] == "running"
    action = tasks.run_paper_promotion_gate(workflow, {})
    assert action["status"] == "blocked_runtime" and not action["validation_reruns"]


def test_prior_live_worker_survives_a_second_completed_submission_until_it_finishes(forven_db: object) -> None:
    sid = _create_strategy()
    _insert(sid, "first", {"status": "running"}, {}, kind="parameter_jitter", seconds=5)
    _insert(sid, "second", {"verdict": "PASS", "n_iterations": 30, "pass_rate": 1.0}, {"status": "succeeded"})
    current = status.get_strategy_gauntlet_status(sid)
    assert current["tests"]["parameter_jitter"]["status"] == "running"
    assert current["tests_passed"] == 0
    ok, rejection = policy._check_validation_in_flight(sid)
    assert not ok and rejection.validation_steps == ("parameter_jitter",)
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json=? WHERE result_id='first'",
                     (json.dumps({"status": "cancelled"}),))
    assert policy._check_validation_in_flight(sid)[0]
    current = status.get_strategy_gauntlet_status(sid)
    assert current["tests"]["parameter_jitter"]["result_id"] == "second"
    assert current["tests_passed"] == 1


@pytest.mark.parametrize("stamp,fresh", [
    ("2026-12-14T10:59:59+01:00", False),
    ("2026-12-14T09:00:01-01:00", True),
    ("2026-12-14T10:00:00.000101Z", True),
    ("2026-12-14T10:00:00.000099Z", False),
])
def test_confirmation_and_validation_ordering_agree_across_utc_offsets_and_submilliseconds(
    forven_db: object, stamp: str, fresh: bool,
) -> None:
    sid = _create_strategy()
    _insert(sid, "opt", {"best_params": {"rsi_period": 14}}, {}, kind="optimization")
    _insert(sid, "bt", {"total_trades": 15}, {}, kind="backtest")
    _insert(sid, "val", {"verdict": "PASS"}, {"status": "succeeded"}, kind="walk_forward")
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET created_at=? WHERE result_id='opt'", ("2026-12-14T10:00:00.000100Z",))
        conn.execute("UPDATE backtest_results SET created_at=? WHERE result_id IN ('val','bt')", (stamp,))
    assert policy._check_artifact_ordering(sid, ["walk_forward"])[0] is fresh
    assert policy._check_validation_freshness(sid, ["walk_forward"])[0] is fresh
    assert policy._check_confirmation_backtest(sid)[0] is fresh


@pytest.mark.parametrize("field", ["result_id", "attempt_count", "updated_at"])
def test_repair_cannot_clear_an_attempt_completed_after_the_gate_read(forven_db: object, field: str) -> None:
    sid = _rescued_walk_forward_setup({"rescued_by_fold_pass_rate": True, "wfa_verdict_raw": "FAIL"})
    workflow = store.get_latest_workflow_for_strategy(sid)
    current = status.get_strategy_gauntlet_status(sid)
    with get_db() as conn:
        change = {"result_id": "'new-result'", "attempt_count": "attempt_count+1", "updated_at": "'2026-12-24'"}[field]
        conn.execute(
            f"UPDATE gauntlet_steps SET {field}={change} WHERE workflow_id=? AND step_key='walk_forward'",
            (workflow["id"],),
        )
    decision = tasks._validation_wait(
        workflow, "stale_validation", "Old gate snapshot.", ["walk_forward"], gauntlet_status=current,
    )
    assert decision["validation_reruns"]["walk_forward"] == "changed"
    assert decision["merit"] is False and decision["retryable"] is True
    detail = store.get_workflow_detail(workflow["id"])
    step = next(step for step in detail["steps"] if step["step_key"] == "walk_forward")
    assert step["status"] == "passed" and step["result_id"] == ("new-result" if field == "result_id" else "WF-R1")


@pytest.mark.parametrize("verdict", ["PASS", "FAIL"])
def test_changed_data_supplies_neither_a_pass_nor_a_failure(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, verdict: str,
) -> None:
    from forven.robustness.engine import _collect_succeeded_validation_types, compute_composite_robustness_score

    sid = _rescued_walk_forward_setup({})
    workflow = store.get_latest_workflow_for_strategy(sid)
    with get_db() as conn:
        conn.execute(
            """UPDATE backtest_results SET config_json=json_set(config_json, '$.data_fingerprint', 'old'),
                   metrics_json=json_set(metrics_json, '$.verdict', ?) WHERE result_id='WF-R1'""", (verdict,),
        )
    monkeypatch.setattr("forven.data_provenance.data_fingerprint", lambda *_: ("current", {}))
    current = status.get_strategy_gauntlet_status(sid)
    assert current["tests"]["walk_forward"]["stale_data"] is True
    assert current["tests_passed"] == 0 and "walk_forward" in current["missing_required"]
    assert not _collect_succeeded_validation_types(sid)
    assert compute_composite_robustness_score(sid)["measured_total"] == 0
    action = tasks.run_paper_promotion_gate(workflow, {})
    assert action["status"] == "blocked_runtime" and action["merit"] is False
    assert action["reason_code"] == "stale_data_artifacts"
    assert action["validation_reruns"] == {"walk_forward": "scheduled"}


@pytest.mark.parametrize("conflict", ["approval", "held", "owner", "status"])
def test_repair_cannot_take_a_held_candidate_after_the_gate_read(forven_db: object, conflict: str) -> None:
    sid = _rescued_walk_forward_setup({})
    workflow = store.get_latest_workflow_for_strategy(sid)
    with get_db() as conn:
        if conflict == "approval":
            conn.execute("""INSERT INTO approvals(approval_type,target_id,created_at,updated_at)
                            VALUES('promotion',?,datetime('now'),datetime('now'))""", (sid,))
        elif conflict == "held":
            conn.execute("""UPDATE gauntlet_steps SET status='blocked_operator'
                            WHERE workflow_id=? AND step_key='cost_stress'""", (workflow["id"],))
        elif conflict == "owner":
            conn.execute("UPDATE strategies SET owner='system' WHERE id=?", (sid,))
        else:
            conn.execute("UPDATE strategies SET status='live' WHERE id=?", (sid,))
    before = store.get_workflow_detail(workflow["id"])
    assert tasks._rearm_validation(workflow, "walk_forward") == "unavailable"
    assert store.get_workflow_detail(workflow["id"]) == before


def test_operator_rechecks_the_gate_only_after_recovering_removed_evidence(forven_db: object) -> None:
    from forven.routers.gauntlet import retry_gauntlet_step

    sid = _rescued_walk_forward_setup({})
    workflow = store.get_latest_workflow_for_strategy(sid)
    with get_db() as conn:
        conn.execute("INSERT INTO backtest_result_trash VALUES ('WF-R1', datetime('now'))")
        conn.execute("""UPDATE gauntlet_steps SET status='passed' WHERE workflow_id=?
                        AND step_key<>'paper_promotion_gate'""", (workflow["id"],))
    gate = engine.claim_next_step(workflow["id"])
    action = tasks.run_paper_promotion_gate(workflow, gate)
    assert action["validation_reruns"] == {"walk_forward": "removed"}
    engine.block_step(gate["id"], "blocked_operator", message=action["message"], payload=action)
    recovery = status.get_strategy_gauntlet_status(sid)["operator_recovery"]
    assert recovery["action"] is None and recovery["message"] == action["message"]
    with pytest.raises(ValueError, match="Restore"):
        engine.retry_step(gate["id"], actor="api")
    with get_db() as conn:
        conn.execute("DELETE FROM backtest_result_trash WHERE result_id='WF-R1'")
    recovery = status.get_strategy_gauntlet_status(sid)["operator_recovery"]
    assert recovery["action"] == "retry_gate"
    with pytest.raises(ValueError, match="not retryable"):
        engine.retry_step(gate["id"])
    retried = retry_gauntlet_step(gate["id"], expected_updated_at=recovery["updated_at"])["step"]
    assert retried["status"] == "queued" and retried["step_key"] == "paper_promotion_gate"
    with get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "gauntlet"
        assert conn.execute("SELECT count(*) FROM backtest_results WHERE result_type='holdout'").fetchone()[0] == 0


def test_retry_is_bound_to_the_hold_the_operator_reviewed(forven_db: object) -> None:
    from tests.test_gauntlet_separation_upgrade import _old_workflow

    workflow, steps = _old_workflow(None)
    sid = workflow["strategy_id"]
    step_id = steps["timeframe_sweep"]["id"]
    engine.block_step(step_id, "blocked_operator", message="Wait for new dates.",
                      payload={"reason_code": "prior_research_overlap"})
    recovery = status.get_strategy_gauntlet_status(sid)["operator_recovery"]
    assert recovery["step_id"] == step_id and recovery["action"] == "restart_screen"
    assert recovery["message"] == "Wait for new dates."
    engine.block_step(step_id, "blocked_operator", message="Review the held-back test.",
                      payload={"reason_code": "holdout_review"})
    assert status.get_strategy_gauntlet_status(sid)["operator_recovery"] is None
    with pytest.raises(ValueError, match="held step has changed"):
        engine.retry_step(step_id, actor="api", expected_updated_at=recovery["updated_at"])
    with pytest.raises(ValueError, match="not retryable"):
        engine.retry_step(step_id, actor="api")
