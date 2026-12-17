"""Only measured, current verdicts can authorize a probation admission."""

from __future__ import annotations

import json

import pytest

from forven import brain, policy, probation
from forven.db import get_db
from tests.gauntlet_artifact_fixtures import passing_payloads
from tests.test_probation import _strategy as _paper_strategy
from tests.test_probation import _trade
from tests.test_probation import admission_env as admission_env

_real_robustness_verdicts = probation.robustness_verdicts


def _strategy() -> None:
    _paper_strategy()
    with get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results
               (result_id,strategy_id,result_type,symbol,timeframe,start_date,end_date,metrics_json,config_json,created_at)
               VALUES ('validated','S1','backtest','BTC/USDT','4h','2024-01-01','2024-07-01',
                       '{"total_trades":60}', '{}', '2026-11-01T14:00:00Z')"""
        )


def _put(
    rid: str, metrics: dict, *, kind: str = "cost_stress", config: dict | None = None, ms: int = 123,
) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO backtest_results (result_id, strategy_id, result_type, symbol, timeframe, "
            "metrics_json, config_json, created_at) VALUES (?, 'S1', ?, 'BTC/USDT', '4h', ?, ?, ?)",
            (rid, kind, json.dumps(metrics), json.dumps({"baseline_result_id": "validated", **(config or {})}),
             f"2026-11-01T15:00:00.{ms:03d}Z"),
        )


def _verdict(kind: str = "cost_stress") -> dict:
    return probation.robustness_verdicts("S1", [kind], contract={"result_id": "validated"})[kind]


@pytest.mark.parametrize(("metrics", "config"), [
    ({"verdict": "PASS"}, {}),
    ({"verdict": "FAIL"}, {}),
    ({"status": "queued"}, {}),
    ({"status": "running", "verdict": "PASS"}, {}),
    ({"status": "succeeded", "verdict": "PASS"}, {"status": "running"}),
    ({"status": "succeeded"}, {}),
    ({"status": "succeeded", "verdict": "NOT_APPLICABLE"}, {}),
    ({"status": "succeeded", "verdict": "SKIPPED"}, {}),
    ({"status": "succeeded", "verdict": "PASS"}, {"error": "worker crashed"}),
    ({"verdict": "PASS", "non_required_failure": True}, {}),
    ({"verdict": "PASS"}, {"what_if": True}),
    ({"verdict": "PASS"}, {"offline_example": True}),
    ({"error": "missing data"}, {}),
    ({"stressed": {"sharpe": 1.2}, "verdict": "PASS", "original": {}}, {}),
])
def test_pending_or_unusable_artifact_cannot_satisfy_probation(
    forven_db: object, metrics: dict, config: dict,
) -> None:
    _strategy()
    _put("pending", metrics, config=config)
    assert _verdict()["status"] == "missing"


def test_trash_and_subsecond_precision_take_precedence_over_result_id(forven_db: object) -> None:
    _strategy()
    costs = passing_payloads()["cost_stress"]
    _put("Z-pass", costs, ms=10)
    _put("A-fail", {**costs, "verdict": "FAIL", "degradation_pct": 98}, ms=900)
    assert _verdict()["status"] == "fail"
    _put("ZZ-trash", costs, ms=980)
    with get_db() as conn:
        conn.execute("INSERT INTO backtest_result_trash (result_id, deleted_at) VALUES ('ZZ-trash', datetime('now'))")
    assert _verdict()["status"] == "fail"


def test_stale_data_claims_its_verdict_and_blocks_fallback(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("forven.data_provenance.data_fingerprint", lambda symbol, tf: ("current", {}))
    _strategy()
    _put("A-legacy", passing_payloads()["cost_stress"], ms=10)
    _put("B-stale", passing_payloads()["cost_stress"], config={"data_fingerprint": "prior"}, ms=800)
    result = _verdict()
    assert result["status"] == "missing" and result["stale"]


def test_jitter_aliases_share_one_order_and_only_explicit_not_applicable_passes(forven_db: object) -> None:
    _strategy()
    jitter = passing_payloads()["param_jitter"]
    _put("older", jitter, kind="param_jitter", ms=10)
    _put("newer", {**jitter, "pass_rate": 0.0, "verdict": "FAIL"}, kind="parameter_jitter", ms=500)
    assert _verdict("param_jitter")["status"] == "fail"
    _put("latest", {"verdict": "NOT_APPLICABLE", "not_applicable": True}, kind="parameter_jitter", ms=900)
    assert _verdict("param_jitter")["status"] == "pass"


@pytest.mark.parametrize("metrics", [
    {"verdict": "NOT_APPLICABLE"},
    {"verdict": "NOT_APPLICABLE", "not_applicable": True, "pass_rate": 0.0},
    {"verdict": "PASS", "pass_rate": 0.99},
])
def test_jitter_requires_real_evidence_not_a_request_budget(forven_db: object, metrics: dict) -> None:
    _strategy()
    _put("jitter", metrics, kind="param_jitter", config={"n_iterations": 30})
    assert _verdict("param_jitter")["status"] == "missing"


@pytest.mark.parametrize("change", [
    "other_baseline", "no_link", "conflicting_link", "verdict_only", "missing_confirmation", "trashed_confirmation",
])
def test_unverified_robustness_never_submits_a_held_back_test(
    admission_env: object, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from forven.util import params_fingerprint

    submitted = []
    monkeypatch.setattr(probation, "robustness_verdicts", _real_robustness_verdicts)
    monkeypatch.setattr(probation, "_holdout_missing", lambda sid: True)
    monkeypatch.setattr(policy, "holdout_gate_reason", lambda sid, submit, stage: submitted.append(submit))
    _strategy()
    for i in range(5):
        _trade("S1", tid=f"proof-{i}")
    scores = passing_payloads()
    for kind in ("param_jitter", "monte_carlo"):
        _put(kind, scores[kind], kind=kind)
    job = {"source": "user", "params_hash": params_fingerprint({})}
    if change == "other_baseline":
        job["baseline_result_id"] = "other"
    if change == "no_link":
        job["baseline_result_id"] = None
    if change == "conflicting_link":
        job["request"] = {"baseline_result_id": "other"}
    if change == "missing_confirmation":
        with get_db() as conn:
            conn.execute("DELETE FROM backtest_results WHERE result_id='validated'")
    if change == "trashed_confirmation":
        with get_db() as conn:
            conn.execute("INSERT INTO backtest_result_trash VALUES ('validated',datetime('now'))")
    _put("costs", {"verdict": "PASS"} if change == "verdict_only" else scores["cost_stress"], config=job)
    cfg = policy.load_pipeline_config()
    cfg["paper_door"]["mode"] = "research"
    for flag in ("submit_holdout", "submit_holdout_when_clear"):
        report = probation.entry_check("S1", cfg, **{flag: True})
        assert not report["eligible"] and not report["holdout_submitted"]
        failed = next(c for c in report["failing"] if c["key"] == "robustness")
        assert failed["ok"] is None and failed["code"] == "robustness_missing"
        assert "Cost stress" in failed["missing_tests"]
    assert submitted == [False, False]


def test_latest_measured_failure_is_not_hidden_by_a_different_baseline_or_an_incomplete_retry(
    forven_db: object,
) -> None:
    from forven.util import params_fingerprint

    _strategy()
    costs = passing_payloads()["cost_stress"]
    job = {"source": "user", "params_hash": params_fingerprint({})}
    _put("original", costs, config=job, ms=10)
    assert _verdict()["status"] == "pass"
    _put("bad", {**costs, "degradation_pct": 97, "verdict": "FAIL"}, ms=200)
    _put("unrelated", costs, config={**job, "baseline_result_id": "another"}, ms=300)
    _put("retry", {**costs, "status": "running"}, config=job, ms=400)
    _put("summary", {"verdict": "PASS"}, config=job, ms=500)
    assert _verdict()["status"] == "fail"
    _put("measured", costs, config=job, ms=600)
    assert _verdict()["status"] == "pass"
    _put("started", {"status": "queued"}, config=job, ms=700)
    assert _verdict()["status"] == "missing"


def test_probation_uses_accepted_step_links_across_workflow_generations(forven_db: object) -> None:
    from forven.gauntlet.store import create_or_get_workflow
    from tests.gauntlet_artifact_fixtures import bind_validation_steps

    _strategy()
    wid = create_or_get_workflow(strategy_id="S1")["id"]
    for kind in ("walk_forward", "cost_stress"):
        _put(kind, passing_payloads()[kind], kind=kind)
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET config_json='{}' WHERE result_type!='backtest'")
        conn.execute("UPDATE gauntlet_steps SET status='passed',result_id='validated' "
                     "WHERE workflow_id=? AND step_key='confirmation_backtest'", (wid,))
        bind_validation_steps(conn, wid)
        conn.execute(
            """INSERT INTO gauntlet_workflows(id,strategy_id,definition_version,created_at,updated_at)
               SELECT 'newer',strategy_id,definition_version+1,created_at,updated_at
               FROM gauntlet_workflows WHERE id=?""", (wid,),
        )
    assert _verdict()["status"] == "pass"
    assert _verdict("walk_forward")["status"] == "pass"
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_steps SET result_id='different' WHERE workflow_id=? "
                     "AND step_key='confirmation_backtest'", (wid,))
    assert _verdict()["status"] == "missing"
    assert _verdict("walk_forward")["status"] == "missing"


@pytest.mark.parametrize(("kind", "metrics", "threshold", "value"), [
    ("cost_stress", {"original": {"sharpe": 1}, "stressed": {"sharpe_ratio": 0.8, "total_trades": 30},
                     "degradation_pct": 20}, "cost_stress_min_sharpe", 0.81),
    ("cost_stress", {"original": {"sharpe": 1}, "stressed": {"sharpe_ratio": 0.8, "total_trades": 30},
                     "degradation_pct": 20}, "cost_stress_max_degradation_pct", 19),
    ("param_jitter", {"n_iterations": 40, "pass_rate": 0.7}, "param_jitter_pass_rate_min", 0.75),
    ("monte_carlo", {"percentile_score": 0.8, "n_trades": 60, "max_dd_p95_ratio": 0.2,
                     "n_simulations": 1000}, "monte_carlo_percentile_min", 0.81),
])
def test_tightening_a_measured_requirement_rechecks_existing_pass_before_probation(
    forven_db: object, kind: str, metrics: dict, threshold: str, value: float,
) -> None:
    _strategy()
    _put("previous-pass", {"verdict": "PASS", **metrics}, kind=kind)
    assert _verdict(kind)["status"] == "pass"
    policy.save_pipeline_config({"robustness_thresholds": {threshold: value}})
    rejected = _verdict(kind)
    assert rejected["status"] == "fail"
    assert rejected.get("detail")


@pytest.mark.parametrize("change", ["none", "changed", "discarded", "newer_fail"])
def test_commit_rechecks_required_robustness_evidence(
    admission_env: object, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    monkeypatch.setattr(probation, "robustness_verdicts", _real_robustness_verdicts)
    monkeypatch.setattr(brain, "verify_backtest_exists_for_stage_transition", lambda *a: (True, "ok"))
    monkeypatch.setattr("forven.strategies.registry.runtime_unloadable_reason", lambda *a: None)
    _strategy()
    for i in range(5):
        _trade("S1", tid=f"match-{i}")
    for kind in ("cost_stress", "param_jitter", "monte_carlo"):
        _put(kind, passing_payloads()[kind], kind=kind)
    report = probation.entry_check("S1")
    assert report["eligible"], report["failing"]
    context = {"version": report["version"], "size": probation.knobs()["start_size_pct"], "bypassed": []}
    with get_db() as conn:
        if change == "changed":
            conn.execute("UPDATE backtest_results SET metrics_json = ? WHERE result_id='cost_stress'",
                         (json.dumps({"verdict": "FAIL"}),))
        if change == "discarded":
            conn.execute("INSERT INTO backtest_result_trash (result_id, deleted_at) "
                         "VALUES ('cost_stress', datetime('now'))")
    if change == "newer_fail":
        _put("negative", {**passing_payloads()["cost_stress"], "verdict": "FAIL", "degradation_pct": 98}, ms=800)
    result = brain.transition_stage("S1", "live_graduated", actor="probation", probation_entry=True,
                                    probation_context=context)
    with get_db() as conn:
        stage = conn.execute("SELECT stage FROM strategies WHERE id='S1'").fetchone()[0]
    if change == "none":
        assert stage == "live_graduated", result
        assert probation.order_scale("S1")[0] == context["size"] / 100
    else:
        assert stage == "paper", result
        assert "evidence changed" in result["blocked_reason"].lower()
        assert probation.get_record("S1") is None


def test_stale_approval_and_ready_cache_expire_after_threshold_edits(
    admission_env: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.db import kv_set

    monkeypatch.setattr(brain, "verify_backtest_exists_for_stage_transition", lambda *a: (True, "ok"))
    monkeypatch.setattr("forven.strategies.registry.runtime_unloadable_reason", lambda *a: None)
    _strategy()
    for i in range(5):
        _trade("S1", tid=f"proof-{i}")
    report = probation.entry_check("S1")
    assert report["eligible"], report["failing"]
    payload = probation._ready_payload([report], probation.knobs())
    kv_set(probation.READY_KV_KEY, payload)
    assert probation.current_ready_entries()[0]["strategy_id"] == "S1"
    context = {"version": report["version"], "size": probation.knobs()["start_size_pct"], "bypassed": []}
    cfg = policy.load_pipeline_config()
    cfg["robustness_thresholds"]["cost_stress_min_sharpe"] = 1.5
    policy.save_pipeline_config(cfg)
    assert probation.current_ready_entries() == []
    result = brain.transition_stage("S1", "live_graduated", actor="probation", probation_entry=True,
                                    probation_context=context)
    assert "evidence changed" in result["blocked_reason"].lower()
    assert probation.get_record("S1") is None


def test_no_holdout_is_spent_on_an_incomplete_manual_probation_review(
    admission_env: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    submitted = []
    monkeypatch.setattr(policy, "holdout_gate_reason",
                        lambda sid, submit, stage: (submitted.append(submit), None)[1])
    _strategy()
    cfg = policy.load_pipeline_config()
    cfg["paper_door"]["mode"] = "research"
    blocked = probation.entry_check("S1", cfg, submit_holdout=True)
    assert not blocked["eligible"] and not blocked["holdout_submitted"]
    assert submitted == [False]
    for i in range(5):
        _trade("S1", tid=f"match-{i}")
    ready = probation.entry_check("S1", cfg, submit_holdout=True)
    assert ready["eligible"] and ready["holdout_submitted"]
    assert submitted == [False, True]
