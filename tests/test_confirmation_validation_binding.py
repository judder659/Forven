"""The robustness battery must describe the confirmation that the gate scores."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from forven import paper_replay, policy
from forven.db import get_db
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.gauntlet import status, tasks
from forven.robustness import engine
from forven.transition_evidence import validation_artifacts
from forven.util import params_fingerprint
from tests.gauntlet_artifact_fixtures import artifact_config_json, bind_validation_steps, passing_payloads
from tests.test_pipeline_outcome_integrity import _workflow

pytestmark = [pytest.mark.dsr_gate_default, pytest.mark.gate_plan_defaults]

_START = "2025-01-01T00:00:00Z"
_END = "2025-05-01T00:00:00Z"
_PIN = "2025-05-02T00:00:00Z"


def _job(kind: str, baseline: str = "new", source: str = "user") -> dict:
    if kind == "walk_forward":
        request = {
            "symbol": "ETH/USDT", "timeframe": "1h", "as_of": _PIN,
            "start_date": "2024-01-01", "oos_start": _START, "end_date": _END,
        }
        return {"source": source, "baseline_result_id": None, "request": request}
    key = "baseline_result_id" if kind == "cost_stress" else "result_id"
    return {"source": source, "baseline_result_id": baseline, "request": {key: baseline}}


def _write(
    conn: sqlite3.Connection, sid: str, kind: str, rid: str, config: dict, payload: dict,
    *, age: int = 1, symbol: str = "ETH/USDT", timeframe: str = "1h",
) -> None:
    meta = {"status": "succeeded", "params_hash": params_fingerprint("{}"), **config}
    conn.execute(
        """INSERT INTO backtest_results
           (result_id,strategy_id,result_type,symbol,timeframe,start_date,end_date,metrics_json,config_json,created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (rid, sid, kind, symbol, timeframe, _START, _END, json.dumps(payload), artifact_config_json(**meta),
         (datetime.now(timezone.utc) - timedelta(hours=age)).isoformat()),
    )


@pytest.fixture
def candidate(forven_db: object) -> dict:
    workflow = _workflow()
    sid = workflow["strategy_id"]
    metrics = {"total_trades": 60, "sharpe": 1.2, "profit_factor": 1.4, "max_drawdown_pct": .1,
               "win_rate": .55, "total_return_pct": .13, "avg_trade_pct": .002}
    with get_db() as conn:
        conn.execute(
            """UPDATE strategies SET stage='gauntlet',status='gauntlet',metrics=?,params='{}',
               pinned_backtest_id='old' WHERE id=?""", (json.dumps(metrics), sid),
        )
        _write(conn, sid, "optimization", "opt", {}, {"n_trials": 40}, age=9)
        for name, age, tf in (("old", 8, "1h"), ("new", 4, "1h"), ("sweep1", 6, "4h"), ("sweep2", 6, "1d")):
            _write(conn, sid, "backtest", name, {"params": {}, "as_of": _PIN}, metrics, age=age, timeframe=tf)
        conn.execute(
            """UPDATE gauntlet_steps SET status='passed',result_id='new'
               WHERE workflow_id=? AND step_key='confirmation_backtest'""", (workflow["id"],),
        )
        for kind, payload in passing_payloads().items():
            _write(conn, sid, kind, kind, _job(kind, source="gauntlet"), payload, age=3)
        bind_validation_steps(conn, workflow["id"])
    policy.save_pipeline_config({"paper_door": {"mode": "research"}, "gauntlet": {"required_tests": list(passing_payloads())}})
    return workflow


def _bind_execution(folds: dict | None = None, *, trade_mode: str = "long_only") -> None:
    """Upgrade only the promotion cases. Legacy linkage tests exercise their original writer."""
    from forven.data_provenance import stamp_data_fingerprint
    from forven.strategies import registry
    from tests.gauntlet_artifact_fixtures import bound_walk_forward, confirmation_config
    from tests.test_promotion_execution_contract import _contract

    registry.discover(include_custom=False)
    contract = _contract(trade_mode=trade_mode)
    cfg = confirmation_config(contract, "ETH/USDT", params={}, as_of=_PIN, whole_window=True)
    cfg["params_hash"] = params_fingerprint("{}")
    scores, job = bound_walk_forward(
        folds or passing_payloads()["walk_forward"], contract=contract, baseline_result_id="new",
        start=_START, end=_END, as_of=_PIN,
    )
    job = stamp_data_fingerprint({**job, "source": "gauntlet"}, "ETH/USDT", "1h")
    with get_db() as conn:
        conn.execute(
            """UPDATE backtest_results SET config_json=?, metrics_json=json_set(metrics_json,
                 '$.scored_window','whole','$.start_date',?,'$.end_date',?) WHERE result_id='new'""",
            (json.dumps(cfg), _START, _END),
        )
        conn.execute("UPDATE backtest_results SET metrics_json=?, config_json=? WHERE result_id='walk_forward'",
                     (json.dumps(scores), json.dumps(job)))


def _gate(candidate: dict) -> tuple[bool, str]:
    return policy._evaluate_gauntlet_gate(candidate["strategy_id"], policy.load_pipeline_config(), dry_run=True)


@pytest.mark.parametrize("grade,positive,allowed", [
    ("FAIL", 2, False), ("FAIL", 3, True), ("PASS", 2, True), ("PASS", 3, True),
])
def test_paper_walk_forward_uses_both_grades_on_the_same_result(
    candidate: dict, grade: str, positive: int, allowed: bool,
) -> None:
    from forven.pipeline_comparisons import capture

    config = policy.load_pipeline_config()
    config["robustness_thresholds"]["wfa_fold_pass_rate_min"] = .6
    config["paper_door"]["walk_forward"] = "observe"
    policy.save_pipeline_config(config)
    metrics = passing_payloads()["walk_forward"]
    metrics.update(verdict=grade, splits=[
        {"oos_sharpe": 1.2 if i < positive else -.2, "oos_trades": 8} for i in range(5)
    ])
    _bind_execution(metrics)
    with get_db() as conn:
        # A cached label cannot replace the original grade on the measured row.
        conn.execute("UPDATE strategies SET verdict=? WHERE id=?", (
            json.dumps({"tests": {"walk_forward": {"raw_verdict": "PASS", "passed": True}}}), candidate["strategy_id"],
        ))
    with capture() as comparisons:
        passed, reason = _gate(candidate)
    assert passed is allowed, reason
    rate = next(c for c in comparisons if c["metric"] == "wfa_pass_rate")
    assert rate["current"] == positive * 20 and rate["threshold"] == 60
    assert bool(rate.get("advisory")) is (grade == "PASS")
    if not allowed:
        assert policy.classify_rejection_reason(reason) == ("wfa_both_reject", "merit")
        assert policy._extract_reason_code(str(reason)) == "wfa_both_reject"
        assert "original walk-forward test failed" in reason
        assert "40.0%" in reason and "60.0%" in reason


def test_missing_original_walk_forward_grade_is_not_a_measured_failure(candidate: dict) -> None:
    _bind_execution()
    with get_db() as conn:
        conn.execute("""UPDATE backtest_results SET metrics_json=json_remove(metrics_json,'$.verdict')
                        WHERE result_id='walk_forward'""")
    passed, reason = _gate(candidate)
    assert not passed and reason.reason_code == "missing_evidence"


def _selected(candidate: dict) -> set[str]:
    with get_db() as conn:
        return {r["result_id"] for r, _ in validation_artifacts(conn, candidate["strategy_id"], params_fingerprint("{}"))}


@pytest.mark.parametrize("kind", passing_payloads())
def test_other_confirmation_cannot_fill_missing_evidence(candidate: dict, kind: str) -> None:
    _bind_execution()
    sid = candidate["strategy_id"]
    with get_db() as conn:
        conn.execute("DELETE FROM backtest_results WHERE result_id=?", (kind,))
        _write(conn, sid, kind, "previous", _job(kind, "old", "gauntlet"), passing_payloads()[kind], age=7)
    passed, reason = _gate(candidate)
    assert not passed and isinstance(reason, policy.GateRejection)
    assert policy.classify_rejection_reason(reason) == ("missing_evidence", "evidence")
    step = "parameter_jitter" if kind == "param_jitter" else kind
    assert reason.validation_steps == (step,)
    assert status.get_strategy_gauntlet_status(sid)["missing_required"] == [step]
    assert engine.compute_composite_robustness_score(sid)["passed"] == 4


@pytest.mark.parametrize("source", ["user", "gauntlet"])
@pytest.mark.parametrize("current_fails", [True, False])
def test_newer_unrelated_result_cannot_replace_a_measured_pass_or_failure(
    candidate: dict, source: str, current_fails: bool,
) -> None:
    _bind_execution()

    def evidence(failed: bool) -> dict:
        return {**passing_payloads()["monte_carlo"], "verdict": "FAIL" if failed else "PASS",
                "max_dd_p95_ratio": .8 if failed else .15}

    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json=? WHERE result_id='monte_carlo'",
                     (json.dumps(evidence(current_fails)),))
        _write(conn, candidate["strategy_id"], "monte_carlo", "unrelated", _job("monte_carlo", "old", source),
               evidence(not current_fails))
    passed, reason = _gate(candidate)
    assert passed is not current_fails, reason
    if current_fails:
        assert policy.classify_rejection_reason(reason) == ("monte_carlo_reject", "merit")


def test_new_failure_on_this_confirmation_supersedes_a_workflow_pass(candidate: dict) -> None:
    _bind_execution()
    with get_db() as conn:
        _write(conn, candidate["strategy_id"], "monte_carlo", "retry", _job("monte_carlo"),
               {**passing_payloads()["monte_carlo"], "verdict": "FAIL", "max_dd_p95_ratio": .8})
    passed, reason = _gate(candidate)
    assert not passed and policy.classify_rejection_reason(reason) == ("monte_carlo_reject", "merit")


@pytest.mark.parametrize("stale_confirmation", [False, True])
def test_old_engine_verdict_is_remeasurable_but_never_scores(candidate: dict, stale_confirmation: bool) -> None:
    sid = candidate["strategy_id"]
    old_version = BACKTEST_ENGINE_VERSION - 1
    with get_db() as conn:
        if stale_confirmation:
            conn.execute("UPDATE backtest_results SET config_json=json_set(config_json,'$.engine_version',?) "
                         "WHERE result_id='new'", (old_version,))
        _write(conn, sid, "monte_carlo", "old-math", {**_job("monte_carlo"), "engine_version": old_version},
               passing_payloads()["monte_carlo"])
        assert policy._stale_validation_versions(conn, sid) == {"monte_carlo": old_version}
    assert (tasks._workflow_baseline(candidate) is None) is stale_confirmation
    assert not _gate(candidate)[0]
    assert "monte_carlo" not in engine._collect_succeeded_validation_types(sid)
    score = engine.compute_composite_robustness_score(sid)
    assert score["measured_total"] == score["passed"] == (0 if stale_confirmation else 4)


@pytest.mark.parametrize(("change", "valid"), [
    ({"baseline_result_id": None}, True),  # legacy writer kept only request.baseline_result_id
    ({"request": {"baseline_result_id": "old"}}, False),
    ({"baseline_result_id": None, "request": {"baseline_result_id": None}}, False),
    ({"request": {"baseline_result_id": "new", "start_date": "2023-01-01"}}, False),
    ({"request": {"baseline_result_id": "new", "as_of": "2025-05-03"}}, False),
    ({"request": {"baseline_result_id": "new", "symbol": "BTC/USDT"}}, False),
    ({"request": {"baseline_result_id": "new", "timeframe": "4h"}}, False),
    ({"request": {"baseline_result_id": "new", "strategy_id": "foreign"}}, False),
    ({"request": []}, False),
])
def test_cost_request_and_stored_baseline_must_agree(candidate: dict, change: dict, valid: bool) -> None:
    with get_db() as conn:
        _write(conn, candidate["strategy_id"], "cost_stress", "manual", {**_job("cost_stress"), **change},
               passing_payloads()["cost_stress"], symbol="ethusdt")
    assert ("manual" in _selected(candidate)) is valid


@pytest.mark.parametrize(("change", "valid"), [
    ({"oos_start": "2024-12-31T20:00:00-04:00"}, True), ({"oos_start": "2024-12-31"}, False),
    ({"end_date": "2025-04-30"}, False), ({"symbol": "BTC"}, False),
    ({"as_of": None}, False), ({"as_of": "2025-04-01"}, False),
])
def test_walk_forward_manual_run_needs_the_same_oos_window_and_snapshot(
    candidate: dict, change: dict, valid: bool,
) -> None:
    job = _job("walk_forward")
    job["request"].update(change)
    with get_db() as conn:
        _write(conn, candidate["strategy_id"], "walk_forward", "manual", job, passing_payloads()["walk_forward"])
    assert ("manual" in _selected(candidate)) is valid


def test_inflight_job_is_still_visible_even_across_baselines(candidate: dict) -> None:
    with get_db() as conn:
        _write(conn, candidate["strategy_id"], "monte_carlo", "pending",
               {**_job("monte_carlo", "old"), "status": "running"}, {}, age=0)
    passed, reason = _gate(candidate)
    assert not passed and reason.reason_code == "validation_in_flight"


def test_workflow_uses_the_column_and_never_borrows_a_pin_on_corruption(candidate: dict) -> None:
    assert tasks._workflow_baseline(candidate)["result_id"] == "new"
    with get_db() as conn:
        conn.execute("""UPDATE gauntlet_steps SET output_json='{"result_id":"old"}'
                        WHERE step_key='confirmation_backtest'""")
    assert tasks._workflow_baseline(candidate) is None
    assert not _selected(candidate)


def test_replay_links_validated_cache_to_the_scratch_workflow(candidate: dict) -> None:
    _bind_execution()
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_steps SET status='pending',result_id=NULL WHERE step_key!='confirmation_backtest'")
        conn.execute(
            """UPDATE backtest_results SET config_json=json_set(config_json,'$.gauntlet_attempt',
               json_object('step_id','origin-step','attempt',1)) WHERE result_type='walk_forward'""",
        )
    assert "walk_forward" not in _selected(candidate)
    measured = paper_replay._battery(candidate, set(passing_payloads()))
    assert set(measured) == set(passing_payloads())
    assert _gate(candidate)[0]


def test_manual_diagnostics_without_a_saved_workflow_keep_the_pinned_baseline(candidate: dict) -> None:
    with get_db() as conn:
        conn.execute("DELETE FROM gauntlet_workflows WHERE id=?", (candidate["id"],))
    assert tasks._workflow_baseline({"strategy_id": candidate["strategy_id"]})["result_id"] == "old"
    assert _selected(candidate) == set(passing_payloads())


def test_new_workflow_cannot_inherit_a_previous_generation_or_an_old_pin(candidate: dict) -> None:
    with get_db() as conn:
        conn.execute(
            """INSERT INTO gauntlet_workflows(id,strategy_id,definition_version,created_at,updated_at)
               SELECT 'next',strategy_id,definition_version+1,created_at,updated_at
               FROM gauntlet_workflows WHERE id=?""", (candidate["id"],),
        )
    assert tasks._workflow_baseline(candidate) is None
    assert tasks._workflow_baseline({**candidate, "id": "next"}) is None
    assert not _selected(candidate)
    passed, reason = _gate(candidate)
    assert not passed and policy.classify_rejection_reason(reason)[1] == "evidence"


@pytest.mark.parametrize(("change", "usable"), [
    ({}, True), ({"step_id": "older-step"}, False), ({"attempt": 1}, False),
    ({"started_at": "2025-01-01"}, False),
])
def test_dispatch_on_same_confirmation_must_belong_to_current_attempt(
    candidate: dict, change: dict, usable: bool,
) -> None:
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_steps SET attempt_count=2,started_at=? WHERE step_key='cost_stress'", (_PIN,))
        step = conn.execute("SELECT id FROM gauntlet_steps WHERE step_key='cost_stress'").fetchone()
        claim = {"step_id": step["id"], "attempt": 2, "started_at": _PIN, **change}
        conn.execute("UPDATE backtest_results SET config_json=json_set(config_json,'$.gauntlet_attempt',json(?)) "
                     "WHERE result_id='cost_stress'", (json.dumps(claim),))
    assert ("cost_stress" in _selected(candidate)) is usable


def test_failed_dispatch_can_retain_the_poll_result_id(candidate: dict) -> None:
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_steps SET status='failed_gate', attempt_count=1 WHERE step_key='walk_forward'")
        step = conn.execute("SELECT id FROM gauntlet_steps WHERE step_key='walk_forward'").fetchone()
        conn.execute(
            """UPDATE backtest_results SET
               config_json=json_set(config_json,'$.gauntlet_attempt',json_object('step_id',?,'attempt',1)),
               metrics_json=json_set(metrics_json,'$.verdict','FAIL')
               WHERE result_id='walk_forward'""", (step["id"],),
        )
    assert "walk_forward" in _selected(candidate)


def test_missing_step_cannot_inherit_an_unlinked_legacy_verdict(candidate: dict) -> None:
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET config_json='{}' WHERE result_id='regime_split'")
    assert "regime_split" in _selected(candidate)
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_steps SET result_id=NULL WHERE step_key='regime_split'")
    assert "regime_split" not in _selected(candidate)
