"""No real in-sample trade can disappear because the headline is the empty OOS slice."""

from __future__ import annotations

import pytest

from forven import brain, policy, quick_screen_rule
from forven.gauntlet import tasks
from tests.test_quick_screen_fair_sample import _insert_strategy, _slice


@pytest.mark.parametrize("left, right, wrapped", [
    ("in_sample", "out_of_sample", False),
    ("is", "oos", False),
    ("in_sample", "out_of_sample", True),
    ("is", "oos", True),
])
def test_fair_sample_uses_real_trades_in_legacy_and_nested_slices(
    forven_db: object, left: str, right: str, wrapped: bool,
) -> None:
    traded = _slice(trades=25, sharpe=1.5)
    empty = {"total_trades": 0, "profit_factor": 0, "sharpe": 0}
    metrics = {**empty, left: {"metrics": traded} if wrapped else traded,
               right: {"metrics": empty} if wrapped else empty}
    _insert_strategy("S-TRADED", metrics)
    ok, reason = policy._evaluate_quick_screen_gate("S-TRADED", policy.load_pipeline_config())
    assert ok, reason
    assert quick_screen_rule.whole_window_trades(metrics) == 25
    assert quick_screen_rule.whole_window(metrics)["total_trades"] == 25
    assert tasks._quick_screen_trade_count(metrics) == 25
    selected, source = tasks._quick_screen_judged_slice(metrics)
    assert source == "in_sample" and selected["profit_factor"] == pytest.approx(1.3)
    assert brain._quick_screen_overfitting_guardrails(metrics)[0]


@pytest.mark.parametrize("count", [None, "NaN", "infinite", -2, 7.25, True, []])
def test_malformed_counts_do_not_become_zero_trade_or_measured_rejections(
    forven_db: object, count: object,
) -> None:
    _insert_strategy("S-BAD", {"total_trades": count, "sharpe": 1.2})
    ok, reason = policy._evaluate_quick_screen_gate("S-BAD", policy.load_pipeline_config())
    assert not ok
    assert reason.reason_code == "no_metrics_error"


@pytest.mark.parametrize("rule", ["strict", "fair_sample"])
@pytest.mark.parametrize("trades, code", [(0, "zero_trade"), (3, "insufficient_trades")])
def test_under_sampled_screens_are_unjudged(
    forven_db: object, rule: str, trades: int, code: str,
) -> None:
    _insert_strategy("S-THIN", {"total_trades": trades, "sharpe": 1.2})
    ok, reason = policy._evaluate_quick_screen_gate("S-THIN", {"quick_screen": {"rule": rule}})
    assert not ok
    assert reason.reason_code == code
    assert policy.classify_rejection_reason(reason) == (code, "evidence")


@pytest.mark.parametrize("minimum, should_pass", [(0.5, True), (0.51, False)])
def test_strict_policy_uses_the_same_configured_is_floor_and_largest_sample_as_brain(
    forven_db: object, minimum: float, should_pass: bool,
) -> None:
    metrics = {
        "is": {"metrics": _slice(trades=16, sharpe=0.5)},
        "oos": {"metrics": _slice(trades=28, sharpe=0.4)},
    }
    _insert_strategy("S-STRICT", metrics)
    policy.save_pipeline_config({"pipeline_preset": "custom", "quick_screen": {
        "rule": "strict", "min_is_sharpe": minimum,
    }})
    passed, reason = policy._evaluate_quick_screen_gate("S-STRICT", policy.load_pipeline_config())
    assert passed is should_pass, reason
    assert brain._quick_screen_overfitting_guardrails(metrics)[0] is should_pass
    if not should_pass:
        assert "0.51" in reason and reason.reason_code == "overfit_reject"


def test_strict_empty_slice_is_missing_evidence_not_bad_profit_factor(forven_db: object) -> None:
    metrics = {"in_sample": _slice(trades=28, sharpe=1.1),
               "out_of_sample": {"sharpe": 0.0, "total_trades": 0, "profit_factor": 0.0}}
    _insert_strategy("S-EMPTY", metrics)
    ok, reason = policy._evaluate_quick_screen_gate("S-EMPTY", {"quick_screen": {"rule": "strict"}})
    assert not ok and reason.reason_code == "insufficient_trades"
    assert "out-of-sample" in reason.lower()


def test_sharpe_aliases_and_outer_counts_survive_nested_metrics() -> None:
    metrics = {
        "is": {"num_trades": 10, "metrics": {"sharpe_ratio": 2.0}},
        "oos": {"trades": 30, "metrics": {"sharpe_ratio": -0.8}},
    }
    whole = quick_screen_rule.whole_window(metrics)
    assert whole["total_trades"] == 40
    assert whole["sharpe"] == pytest.approx(-0.1)
    failures = quick_screen_rule.fair_sample_failures(metrics, {})
    assert any("out-of-sample Sharpe -0.80" in failure for failure in failures)


@pytest.mark.parametrize("left, right", [("in_sample", "out_of_sample"), ("is", "oos")])
def test_nested_lost_leg_is_still_quarantined_and_never_judged(
    forven_db: object, left: str, right: str,
) -> None:
    metrics = {left: {"metrics": _slice(trades=30, sharpe=1.5)}, right: {"metrics": {"total_trades": 0}}}
    _insert_strategy("S-LOST", metrics)
    ok, reason = policy._evaluate_quick_screen_gate("S-LOST", policy.load_pipeline_config())
    assert not ok and reason.reason_code == "data_quality_hold"
    assert policy.classify_rejection_reason(reason) == ("data_quality_hold", "evidence")
    ok, guard = brain._quick_screen_overfitting_guardrails(metrics)
    assert not ok and guard.startswith("DataQualityHold")


def test_restored_screen_preserves_unjudged_metadata_through_transition(forven_db: object) -> None:
    from forven.gauntlet.store import create_or_get_workflow

    _insert_strategy("S-RESTART", {"sharpe": 1.1, "total_trades": 5})
    workflow = create_or_get_workflow(strategy_id="S-RESTART", created_by="pytest")
    result = tasks.run_quick_screen_gate(workflow, {})
    assert result["status"] == "failed_gate" and result["merit"] is False
    assert result["transition"]["gate_reason_code"] == result["reason_code"] == "insufficient_trades"
