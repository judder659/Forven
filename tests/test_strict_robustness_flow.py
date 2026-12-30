"""A new strategy earns robustness in the Gauntlet, before entering paper."""

from __future__ import annotations

import pytest

from forven import brain, pipeline_comparisons, policy
from forven.db import get_db
from tests.gauntlet_artifact_fixtures import insert_gauntlet_artifacts
from tests.test_gauntlet_paper_bypass_fix import _PASS_METRICS, _insert_gauntlet, _stub_prereqs
from tests.test_quick_screen_fair_sample import _insert_strategy, _screen, _slice


def _fresh() -> dict:
    metrics = _screen(_slice(trades=35, sharpe=1.1), _slice(trades=33, sharpe=1.0))
    del metrics["robustness_score"]
    return metrics


@pytest.mark.parametrize("rule", ["strict", "fair_sample"])
def test_unmeasured_score_can_enter_strict_validation_but_is_explicitly_due_before_paper(
    forven_db: object, rule: str,
) -> None:
    metrics = _fresh()
    _insert_strategy("fresh", metrics)
    policy.save_pipeline_config({"pipeline_preset": "strict", "quick_screen": {"rule": rule}})
    cfg = policy.load_pipeline_config()
    assert cfg["quick_screen"]["min_robustness_score"] == 40
    with pipeline_comparisons.capture() as observations:
        ok, reason = policy._evaluate_quick_screen_gate("fresh", cfg)
    assert ok, reason
    assert "40" in reason and "before paper" in reason
    assert all(entry["metric"] != "robustness" for entry in observations)
    assert brain._quick_screen_overfitting_guardrails(metrics)[0]


@pytest.mark.parametrize("rule", ["strict", "fair_sample"])
@pytest.mark.parametrize(("evidence", "passed"), [
    ({"robustness": 0, "gauntlet_score": 100}, False),
    ({"robustness_score": 39.99}, False),
    ({"composite_robustness_score": 0, "robustness": 0.92}, False),
    ({"composite_robustness_score": 1, "robustness": 0.92}, False),
    ({"composite_robustness_score": 40}, True),
    ({"robustness": 0.4}, True),
])
def test_a_measured_score_is_enforced_immediately_in_both_quick_screen_paths(
    forven_db: object, rule: str, evidence: dict, passed: bool,
) -> None:
    metrics = {**_fresh(), **evidence}
    _insert_strategy("measured", metrics)
    policy.save_pipeline_config({"pipeline_preset": "strict", "quick_screen": {"rule": rule}})
    ok, reason = policy._evaluate_quick_screen_gate("measured", policy.load_pipeline_config())
    assert ok is passed, reason
    if not ok:
        assert policy.classify_rejection_reason(reason) == ("robustness_reject", "merit")
    assert brain._quick_screen_overfitting_guardrails(metrics)[0] is passed


def _verdicts() -> dict:
    return {
        "walk_forward": {"status": "pass", "passed": True, "folds": 4, "pass_rate": 1.0},
        "param_jitter": {"status": "fail", "passed": False, "pass_rate": 0.2},
        "cost_stress": {"status": "fail", "passed": False, "stressed_sharpe": 0.15},
    }


@pytest.mark.parametrize(("floor", "passed"), [(33.3, True), (33.31, True), (33.34, False), (40, False)])
def test_paper_rechecks_deferred_floor_on_complete_current_required_battery_even_if_observed(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, floor: float, passed: bool,
) -> None:
    cfg = policy._normalize_pipeline_config({
        "pipeline_preset": "strict",
        "paper_door": {"mode": "research", "param_jitter": "observe", "cost_stress": "observe"},
    })
    # Keep an exact one-in-three score to test the unrounded threshold.
    cfg["gauntlet"]["required_tests"] = ["walk_forward", "param_jitter", "cost_stress"]
    cfg["quick_screen"]["min_robustness_score"] = floor
    _stub_prereqs(monkeypatch, _verdicts(), fill_required=False)
    with get_db() as conn:
        _insert_gauntlet(conn, "stale-high", {**_PASS_METRICS, "robustness_score": 100})
    with pipeline_comparisons.capture() as comparisons:
        ok, reason = policy._evaluate_gauntlet_gate("stale-high", cfg, dry_run=True)
    assert ok is passed, reason
    measured = next(item for item in comparisons if item["metric"] == "quick_screen_robustness")
    assert measured["current"] == pytest.approx(100 / 3) and measured["threshold"] == floor
    assert measured["passed"] is passed and not measured.get("advisory")
    if not passed:
        assert reason.reason_code == "robustness_reject"


@pytest.mark.parametrize("invalid", ["missing", "error", "non_required_failure"])
@pytest.mark.parametrize("mode", ["strict", "research"])
def test_incomplete_battery_is_never_scored_or_counted_as_merit(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, invalid: str, mode: str,
) -> None:
    cfg = policy._normalize_pipeline_config({"pipeline_preset": "strict", "paper_door": {"mode": mode}})
    rows = _verdicts()
    rows["param_jitter"] = {"status": "pass", "passed": True, "pass_rate": 1.0}
    rows["monte_carlo"] = {"status": "pass", "passed": True, "max_dd_p95": 0.2, "n_trades": 60}
    if invalid == "missing":
        del rows["cost_stress"]
    else:
        rows["cost_stress"] = {"status": "fail", "passed": False, invalid: "worker offline"}
    _stub_prereqs(monkeypatch, rows, fill_required=False)
    with get_db() as conn:
        _insert_gauntlet(conn, "incomplete", {**_PASS_METRICS, "robustness_score": 100})
    with pipeline_comparisons.capture() as comparisons:
        ok, reason = policy._evaluate_gauntlet_gate("incomplete", cfg, dry_run=True)
    assert not ok
    assert policy.classify_rejection_reason(reason) == ("missing_evidence", "evidence")
    assert reason.validation_steps == ("cost_stress",)
    if invalid != "missing":
        assert "evidence failed validation" in reason and "Re-run" in reason
    assert not any(c["metric"].endswith("robustness") and c["current"] is not None for c in comparisons)


def test_gate_uses_one_verdict_snapshot_for_scoring_and_decision(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = policy.load_pipeline_config()
    _stub_prereqs(monkeypatch, {})
    with get_db() as conn:
        _insert_gauntlet(conn, "snapshot", _PASS_METRICS)
    extractor = policy._extract_gauntlet_verdict_payloads
    calls = []

    def counted(sid: str, row: object, metrics: dict) -> tuple:
        calls.append(sid)
        return extractor(sid, row, metrics)

    monkeypatch.setattr(policy, "_extract_gauntlet_verdict_payloads", counted)
    ok, reason = policy._evaluate_gauntlet_gate("snapshot", cfg, dry_run=True)
    assert ok, reason
    assert calls == ["snapshot"]


@pytest.mark.parametrize(("cached", "floor", "passed"), [
    (100, 70.0, False), (0, 66.69, False), (0, 66.66, True),
])
def test_live_door_enforces_the_current_unrounded_score_without_consulting_the_saved_high_water_mark(
    monkeypatch: pytest.MonkeyPatch, cached: float, floor: float, passed: bool,
) -> None:
    cfg = policy._normalize_pipeline_config({"gauntlet": {
        "required_tests": ["walk_forward", "param_jitter", "monte_carlo"], "min_robustness_score": floor,
    }})
    current = {
        "walk_forward": {"status": "pass", "folds": 4, "pass_rate": 1.0},
        "param_jitter": {"status": "pass", "pass_rate": 0.8},
        "monte_carlo": {"status": "fail", "passed": False},
    }
    monkeypatch.setattr(policy, "_extract_gauntlet_verdict_payloads", lambda *_: (current, "fail"))
    with pipeline_comparisons.capture() as rows:
        reason = policy._paper_door_checks_at_live("live-score", {}, {"robustness_score": cached}, cfg)
    assert (reason is None) is passed
    if not passed:
        assert isinstance(reason, policy.GateRejection)
        assert reason.reason_code == "robustness_reject"
    score = next(row for row in rows if row["metric"] == "robustness")
    assert score["current"] == pytest.approx(200 / 3) and score["passed"] is passed


@pytest.mark.parametrize("broken", [None, {}, {"error": "unavailable"}, {"non_required_failure": True}])
def test_missing_required_jitter_never_disappears_from_the_live_denominator(
    monkeypatch: pytest.MonkeyPatch, broken: dict | None,
) -> None:
    cfg = policy._normalize_pipeline_config({})
    current = {
        "walk_forward": {"status": "pass", "folds": 4, "pass_rate": 1.0},
        "monte_carlo": {"status": "pass", "passed": True, "max_dd_p95": 0.2, "n_trades": 60},
        "cost_stress": {"status": "pass", "passed": True, "stressed_sharpe": 0.5},
    }
    if broken is not None:
        current["param_jitter"] = broken
    monkeypatch.setattr(policy, "_extract_gauntlet_verdict_payloads", lambda *_: (current, "pass"))
    with pipeline_comparisons.capture() as rows:
        reason = policy._paper_door_checks_at_live("live-score", {}, {"robustness_score": 100}, cfg)
    assert isinstance(reason, policy.GateRejection)
    assert policy.classify_rejection_reason(reason) == ("missing_evidence", "evidence")
    assert reason.validation_steps == ("parameter_jitter",)
    assert all(row["metric"] != "robustness" for row in rows)
    cfg["gauntlet"]["required_tests"] = ["walk_forward"]
    assert policy._paper_door_checks_at_live("live-score", {}, {}, cfg) is None


def test_negative_oos_retention_is_a_real_loss_not_an_unmeasured_candidate() -> None:
    # run_backtest writes OOS Sharpe divided by positive IS Sharpe, including
    # negative values. Only the legacy ratio has this domain.
    reason, _ = policy.quick_screen_robustness({"robustness": -0.5}, {"min_robustness_score": 40})
    assert policy.classify_rejection_reason(reason) == ("robustness_reject", "merit")
    bad, _ = policy.quick_screen_robustness({"robustness_score": -0.5}, {"min_robustness_score": 40})
    assert policy.classify_rejection_reason(bad) == ("no_metrics_error", "evidence")


@pytest.mark.gate_plan_defaults
def test_a_deleted_jitter_rerun_cannot_inflate_the_live_score(forven_db: object) -> None:
    cfg = policy.load_pipeline_config()
    sid = "paper-with-real-jitter"
    with get_db() as conn:
        _insert_gauntlet(conn, sid, _PASS_METRICS)
        insert_gauntlet_artifacts(conn, sid)
        conn.execute("UPDATE strategies SET stage = 'paper', status = 'paper' WHERE id = ?", (sid,))
        conn.commit()
    row = policy._load_strategy_row_for_gate(sid)
    assert policy._paper_door_checks_at_live(sid, row, _PASS_METRICS, cfg) is None
    with get_db() as conn:
        changed = conn.execute(
            "UPDATE backtest_results SET deleted_at = CURRENT_TIMESTAMP "
            "WHERE strategy_id = ? AND result_type = 'param_jitter'", (sid,),
        )
        assert changed.rowcount == 1
        conn.commit()
    reason = policy._paper_door_checks_at_live(sid, row, _PASS_METRICS, cfg)
    assert isinstance(reason, policy.GateRejection)
    assert reason.reason_code == "missing_evidence" and reason.validation_steps == ("parameter_jitter",)
