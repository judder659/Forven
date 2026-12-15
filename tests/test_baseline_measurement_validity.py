"""The baseline hurdle re-evaluates the actual measurement, not an old caption."""

from __future__ import annotations

import json

import pytest

from forven import pipeline_comparisons, policy
from forven.baseline_hurdle import evaluate_baseline_hurdle
from tests.test_baseline_hurdle import _live_gate_payloads


def test_lowering_the_horizon_rechecks_stored_alpha_instead_of_reusing_the_old_shortfall() -> None:
    original = {"n_days": 90, "alpha_pct": -2.0, "alpha_t": -0.5}
    prior = evaluate_baseline_hurdle(original, {"wfa_baseline_min_oos_days": 120})
    assert prior["status"] == "insufficient_evidence"
    current = evaluate_baseline_hurdle(prior, {"wfa_baseline_min_oos_days": 60})
    assert current["status"] == "fail"
    assert "insufficient_reason" not in current
    assert "insufficient_reason" in prior
    assert current["reasons"] and "-2.0%" in current["reasons"][0]


@pytest.mark.parametrize(("field", "bad"), [
    ("alpha_pct", "nan"), ("alpha_pct", "bad"), ("alpha_pct", True),
    ("alpha_pct", float("nan")), ("alpha_t", float("inf")), ("alpha_t", None), ("alpha_t", "inf"), ("n_days", "unknown"), ("n_days", 60.9),
])
def test_corrupt_stored_baseline_waits_for_repair_instead_of_passing_or_issuing_a_strike(
    field: str, bad: object,
) -> None:
    measurement = {"n_days": 300, "alpha_pct": 2.0, "alpha_t": 1.5, field: bad}
    cfg = policy._normalize_pipeline_config({"gauntlet": {"wfa_baseline_min_alpha_t": 1.0}})
    result = evaluate_baseline_hurdle(measurement, cfg["gauntlet"])
    assert result["status"] == "invalid_evidence"
    json.dumps(result, allow_nan=False)
    with pipeline_comparisons.capture() as comparisons:
        reason = policy.measured_live_robustness_rejection(_live_gate_payloads(measurement), cfg)
    assert isinstance(reason, policy.GateRejection)
    assert policy.classify_rejection_reason(reason) == ("missing_evidence", "evidence")
    assert reason.validation_steps == ("walk_forward",)
    assert "baseline" in reason.lower()
    json.dumps(comparisons, allow_nan=False)
    missing = next(c for c in comparisons if c["metric"] == ("oos_alpha_days" if field == "n_days" else f"oos_{field}"))
    assert missing["current"] is None and missing["passed"] is None
    cfg["gauntlet"]["wfa_baseline_hurdle_live"] = "observe"
    assert policy.measured_live_robustness_rejection(_live_gate_payloads(measurement), cfg) is None


def test_baseline_comparison_includes_units_and_its_strict_boundary() -> None:
    current = _live_gate_payloads({"n_days": 90, "alpha_pct": 1.5, "alpha_t": 1.0})
    cfg = policy._normalize_pipeline_config({"gauntlet": {
        "wfa_baseline_min_oos_days": 90, "wfa_baseline_min_alpha_pct": 1.5, "wfa_baseline_min_alpha_t": 1.0,
    }})
    with pipeline_comparisons.capture() as rows:
        reason = policy.measured_live_robustness_rejection(current, cfg)
    assert isinstance(reason, policy.GateRejection) and reason.reason_code == "baseline_hurdle_reject"
    by_metric = {row["metric"]: row for row in rows}
    assert by_metric["oos_alpha_pct"]["threshold"] == by_metric["oos_alpha_pct"]["current"] == 1.5
    assert by_metric["oos_alpha_pct"]["passed"] is False
    assert by_metric["oos_alpha_pct"]["unit"] == "%/yr"
    assert by_metric["oos_alpha_t"]["passed"] is True
    assert by_metric["oos_alpha_days"]["passed"] is True


def test_corrupt_measurement_is_reported_at_paper_only_when_enforced() -> None:
    bad = {"baseline_hurdle": {"n_days": 88, "alpha_pct": "pending"}}
    cfg = {"wfa_baseline_hurdle_paper": "enforce"}
    reason = policy._baseline_hurdle_rejection(bad, cfg, stage="paper")
    assert isinstance(reason, policy.GateRejection)
    assert policy.classify_rejection_reason(reason) == ("missing_evidence", "evidence")
    assert reason.validation_steps == ("walk_forward",)
    assert policy._baseline_hurdle_rejection(bad, {}, stage="paper") is None
