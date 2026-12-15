"""The validation that blocked a promotion must still be identifiable downstream."""

from __future__ import annotations

import json

import pytest

from forven import policy
from forven.gauntlet import engine, status
from tests.test_policy_evidence_absence import _insert_rejections, _stage
from tests.test_reason_code_drift import _insert_result, _insert_strategy


def test_repair_steps_are_restricted_to_canonical_validation_names() -> None:
    reason = policy.GateRejection("Rewrite the message", "stale_validation", validation_steps=(
        "parameter_jitter", "param_jitter", "paper_promotion_gate", "cost_stress", "garbage",
    ))
    assert reason.validation_steps == ("parameter_jitter", "cost_stress")
    assert json.dumps(reason) == '"Rewrite the message"'


def test_status_preserves_canonical_pending_test_names(forven_db: object) -> None:
    sid = "S-PENDING-TESTS"
    _insert_strategy(sid, metrics={"total_trades": 300})
    _insert_result(sid, "walk_forward", metrics={"status": "running"})
    _insert_result(sid, "parameter_jitter", config={"status": "queued"})
    report = status.get_strategy_gauntlet_status(sid)
    assert report["ready_for_paper"] is False
    assert report["promotion_reason_code"] == "validation_in_flight"
    assert sorted(report["validation_steps"]) == ["parameter_jitter", "walk_forward"]


def test_missing_rows_identify_only_the_needed_steps(forven_db: object) -> None:
    sid = "S-MISSING-ROWS"
    _insert_strategy(sid)
    ok, reason = policy._check_artifact_rows_exist(sid, ["parameter_jitter", "monte_carlo"])
    assert not ok
    assert reason.reason_code == "missing_evidence"
    assert reason.validation_steps == ("monte_carlo", "parameter_jitter")


def test_ordering_violations_identify_the_stale_test(forven_db: object) -> None:
    sid = "S-STALE-ROW"
    _insert_strategy(sid)
    _insert_result(sid, "cost_stress", metrics={"verdict": "PASS"}, created_at="2023-01-01")
    _insert_result(sid, "optimization", metrics={"best_score": 1.0}, created_at="2023-02-01")
    for check in (policy._check_artifact_ordering, policy._check_validation_freshness):
        ok, reason = check(sid, ["cost_stress"])
        assert not ok
        assert reason.reason_code == "stale_validation"
        assert reason.validation_steps == ("cost_stress",)


@pytest.mark.parametrize("code", [
    "zero_trade", "insufficient_trades", "invalid_evidence", "data_quality_hold", "insufficient_evidence",
    "dead_market", "lifecycle_conflict", "canonical_backtest_required", "wip_cap_exceeded", "verification_failure",
])
def test_repeated_unjudged_gate_reads_never_archive_a_candidate(forven_db: object, code: str) -> None:
    sid = "S-UNMEASURED"
    _insert_strategy(sid)
    _insert_rejections(sid, code, "Different prose", 8)
    policy._check_repeated_failure_auto_archive(sid, "gauntlet", code, "Different prose")
    assert _stage(sid) == "gauntlet"
    assert policy.classify_rejection_reason(policy.GateRejection("x", code)) == (code, "evidence")


def test_every_retryable_block_is_also_exempt_from_strikes() -> None:
    assert engine.RETRYABLE_BLOCK_REASON_CODES <= policy._EVIDENCE_ABSENCE_REASON_CODES


def test_unavailable_market_does_not_require_prose_matching(forven_db: object) -> None:
    _insert_strategy("S-NOSYM", symbol="GENERIC", stage="quick_screen")
    ok, reason = policy.evaluate_promotion("S-NOSYM", "quick_screen", "gauntlet", dry_run=True)
    assert not ok and reason.reason_code == "no_symbol_evidence"
