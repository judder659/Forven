"""A malformed confirmation cannot be scored as a loss or clear a safety threshold."""

from __future__ import annotations

import copy
import json

import pytest

from forven import pipeline_comparisons, policy
from forven.db import get_db
from tests.test_gauntlet_paper_bypass_fix import _PASS_METRICS, _insert_gauntlet, _stub_prereqs


def _evaluate(monkeypatch: pytest.MonkeyPatch, metrics: dict, mode: str = "research") -> tuple[bool, str]:
    _stub_prereqs(monkeypatch, {})
    with get_db() as conn:
        _insert_gauntlet(conn, "confirmation", metrics)
    cfg = policy._normalize_pipeline_config({"paper_door": {"mode": mode}})
    return policy._evaluate_gauntlet_gate("confirmation", cfg, dry_run=True)


@pytest.mark.parametrize(("field", "value"), [
    ("sharpe", None), ("sharpe", "nan"), ("sharpe", True),
    ("profit_factor", None), ("profit_factor", "NaN"), ("profit_factor", "missing"),
    ("profit_factor", True), ("max_drawdown_pct", "NaN"), ("max_drawdown_pct", "bad"),
    ("total_return_pct", "nan"), ("total_return_pct", "bad"),
])
def test_bad_confirmation_fields_are_evidence_absence(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, field: str, value: object,
) -> None:
    metrics = copy.deepcopy(_PASS_METRICS)
    metrics["out_of_sample"][field] = value
    with pipeline_comparisons.capture() as observations:
        passed, reason = _evaluate(monkeypatch, metrics)
    assert not passed
    assert isinstance(reason, policy.GateRejection)
    assert policy.classify_rejection_reason(reason) == ("no_metrics_error", "evidence")
    assert "confirmation" in reason.lower()
    assert not any(item["passed"] is False for item in observations)
    json.dumps(observations, allow_nan=False)


@pytest.mark.parametrize(("value", "code"), [
    (None, "no_metrics_error"), (True, "no_metrics_error"), (20.5, "no_metrics_error"),
    (-1, "no_metrics_error"), (0, "zero_trade"), (7, "insufficient_trades"),
])
def test_a_bad_or_small_confirmation_count_cannot_issue_a_strike(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, value: object, code: str,
) -> None:
    metrics = {**_PASS_METRICS, "total_trades": value}
    passed, reason = _evaluate(monkeypatch, metrics)
    assert not passed, reason
    assert isinstance(reason, policy.GateRejection)
    assert policy.classify_rejection_reason(reason) == (code, "evidence")


@pytest.mark.parametrize("bad_count", [True, "NaN", -5, 25.5])
def test_corrupt_split_cannot_borrow_a_healthy_headline_count(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, bad_count: object,
) -> None:
    metrics = copy.deepcopy(_PASS_METRICS)
    metrics["in_sample"] = {"total_trades": 26}
    metrics["out_of_sample"]["total_trades"] = bad_count
    passed, reason = _evaluate(monkeypatch, metrics)
    assert not passed
    assert policy.classify_rejection_reason(reason) == ("no_metrics_error", "evidence")


@pytest.mark.parametrize("mode", ["strict", "research"])
def test_no_losing_trades_and_nested_samples_survive_serialized_aggregate_fields(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    oos = {**_PASS_METRICS["out_of_sample"], "profit_factor": None, "profit_factor_is_infinite": True}
    metrics = {"is": {"num_trades": 12}, "oos": {"metrics": oos, "trades": 11}}
    with pipeline_comparisons.capture() as comparisons:
        passed, reason = _evaluate(monkeypatch, metrics, mode)
    assert passed, reason
    assert next(c for c in comparisons if c["metric"] == "trades")["current"] == 23
    pf = next(c for c in comparisons if c["metric"] == "oos_profit_factor")
    assert pf["current"] is None and pf["passed"] is True and pf["unbounded"] is True
    json.dumps(comparisons, allow_nan=False)


def test_explicit_losing_profit_factor_still_fails_on_merit(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    metrics = copy.deepcopy(_PASS_METRICS)
    metrics["out_of_sample"]["profit_factor"] = 0.0
    passed, reason = _evaluate(monkeypatch, metrics)
    assert not passed
    assert isinstance(reason, policy.GateRejection)
    assert policy.classify_rejection_reason(reason) == ("profit_factor_reject", "merit")
