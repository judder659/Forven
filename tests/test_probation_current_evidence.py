"""Only measured, current verdicts can authorize a probation admission."""

from __future__ import annotations

import json

import pytest

from forven import brain, policy, probation
from forven.db import get_db
from tests.test_probation import _strategy, _trade
from tests.test_probation import admission_env as admission_env

_real_robustness_verdicts = probation.robustness_verdicts


def _put(
    rid: str, metrics: dict, *, kind: str = "cost_stress", config: dict | None = None, ms: int = 123,
) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO backtest_results (result_id, strategy_id, result_type, symbol, timeframe, "
            "metrics_json, config_json, created_at) VALUES (?, 'S1', ?, 'BTC/USDT', '4h', ?, ?, ?)",
            (rid, kind, json.dumps(metrics), json.dumps(config or {}), f"2026-11-01T15:00:00.{ms:03d}Z"),
        )


def _verdict(kind: str = "cost_stress") -> dict:
    return probation.robustness_verdicts("S1", [kind])[kind]


@pytest.mark.parametrize(("metrics", "config"), [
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
    _put("Z-pass", {"verdict": "PASS"}, ms=10)
    _put("A-fail", {"verdict": "FAIL"}, ms=900)
    assert _verdict()["status"] == "fail"
    _put("ZZ-trash", {"verdict": "PASS"}, ms=980)
    with get_db() as conn:
        conn.execute("INSERT INTO backtest_result_trash (result_id, deleted_at) VALUES ('ZZ-trash', datetime('now'))")
    assert _verdict()["status"] == "fail"


def test_stale_data_claims_its_verdict_and_blocks_fallback(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("forven.data_provenance.data_fingerprint", lambda symbol, tf: ("current", {}))
    _strategy()
    _put("A-legacy", {"verdict": "PASS"}, ms=10)
    _put("B-stale", {"verdict": "PASS"}, config={"data_fingerprint": "prior"}, ms=800)
    result = _verdict()
    assert result["status"] == "missing" and result["stale"]


def test_jitter_aliases_share_one_order_and_only_explicit_not_applicable_passes(forven_db: object) -> None:
    _strategy()
    _put("older", {"verdict": "PASS"}, kind="param_jitter", ms=10)
    _put("newer", {"verdict": "FAIL"}, kind="parameter_jitter", ms=500)
    assert _verdict("param_jitter")["status"] == "fail"
    _put("latest", {"verdict": "NOT_APPLICABLE"}, kind="parameter_jitter", ms=900)
    assert _verdict("param_jitter")["status"] == "pass"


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
        _put(kind, {"verdict": "PASS"}, kind=kind)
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
        _put("negative", {"verdict": "FAIL"}, ms=800)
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
