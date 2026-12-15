"""A gate can only award a pass or a strike for a real, current measurement."""

from __future__ import annotations

import pytest

from forven import policy
from forven.db import get_db
from forven.gauntlet import deflated_sharpe
from forven.gauntlet.legitimacy import validate_robustness_payload
from tests.test_harden_gates import (
    _dsr_gate_cfg,
    _insert_gauntlet,
    _insert_validation_row,
    _paper_strategy,
    _stub_gate_prereqs,
)
from tests.test_two_tier_gate import _wf


def _cost(sharpe: object = 0.74) -> dict:
    return {"verdict": "PASS", "degradation_pct": 26.0,
            "original": {"sharpe_ratio": 1.0, "total_trades": 40},
            "stressed": {"sharpe_ratio": sharpe, "total_trades": 40}}


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), True, "broken", 1.01, -0.01, RuntimeError()])
def test_invalid_dsr_is_evidence_absence_at_each_enforcing_door(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, bad: object,
) -> None:
    _stub_gate_prereqs(monkeypatch)
    with get_db() as conn:
        _insert_gauntlet(conn, "bad-dsr")

    def broken(*args: object, **kwargs: object) -> dict:
        if isinstance(bad, Exception):
            raise RuntimeError("private filename")
        return {"dsr": bad, "n_trials": 30}

    monkeypatch.setattr(deflated_sharpe, "compute_strategy_dsr", broken)
    monkeypatch.setattr(deflated_sharpe, "compute_live_dsr", broken)
    cfg = _dsr_gate_cfg()
    cfg["paper_door"]["mode"] = "strict"
    passed, reason = policy._evaluate_gauntlet_gate("bad-dsr", cfg, dry_run=True)
    assert not passed
    live_reason = policy._live_dsr_reason("bad-dsr", [0.1, -0.04], cfg)
    for message in (reason, live_reason):
        assert isinstance(message, policy.GateRejection)
        assert message.reason_code == "dsr_unavailable"
        assert message.reason_code in policy._EVIDENCE_ABSENCE_REASON_CODES
        assert "private filename" not in message
    cfg["paper_door"]["mode"] = "research"
    passed, reason = policy._evaluate_gauntlet_gate("bad-dsr", cfg, dry_run=True)
    assert passed, reason
    assert "deflated Sharpe not computable" in reason


def test_measured_dsr_failure_is_structured_and_counts_as_merit(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_gate_prereqs(monkeypatch)
    with get_db() as conn:
        _insert_gauntlet(conn, "low-dsr")
    for fn in ("compute_live_dsr", "compute_strategy_dsr"):
        monkeypatch.setattr(deflated_sharpe, fn, lambda *a, **k: {"dsr": 0.0, "n_trials": 12})
    cfg = _dsr_gate_cfg(min_deflated_sharpe=0.71)
    cfg["paper_door"]["mode"] = "strict"
    passed, reason = policy._evaluate_gauntlet_gate("low-dsr", cfg, dry_run=True)
    assert not passed
    for message in (reason, policy._live_dsr_reason("low-dsr", [0.1, -0.04], cfg)):
        assert isinstance(message, policy.GateRejection)
        assert message.reason_code not in policy._EVIDENCE_ABSENCE_REASON_CODES
        assert "0.00" in message and "0.71" in message


@pytest.mark.parametrize(("backtest", "forward", "missing"), [
    ([], [0.1, -0.1, 0.2, -0.05], "backtest"),
    ([0.12, 0.12], [0.1, -0.1, 0.2, -0.05], "backtest"),
    ([0.1, -0.1, 0.2, -0.05], [], "forward"),
    ([0.1, -0.1, 0.2, -0.05], [0.2, 0.2], "forward"),
])
def test_combined_dsr_never_scores_an_incomplete_sample(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, backtest: list[float], forward: list[float], missing: str,
) -> None:
    monkeypatch.setattr(deflated_sharpe, "load_backtest_trade_returns", lambda *a: (backtest, {}))
    info = deflated_sharpe.compute_live_dsr("partial", forward, pipeline_config=_dsr_gate_cfg())
    assert info["dsr"] is None and info["unavailable"]
    assert missing in info["reason"]


@pytest.mark.parametrize("sharpe", [0, 0.01, -0.5])
def test_real_cost_rerun_dominates_flat_and_cached_labels(forven_db: object, sharpe: float) -> None:
    sid = "cost-rerun"
    row = _paper_strategy(sid)
    _insert_validation_row(sid, "walk_forward", _wf())
    _insert_validation_row(sid, "cost_stress", {**_cost(sharpe), "stressed_sharpe": 1.5})
    metrics = {"verdict_tests": {"cost_stress": {"stressed_sharpe": 1.7}}}
    reason = policy._strict_robustness_reject(sid, row, metrics, policy.load_pipeline_config())
    assert isinstance(reason, policy.GateRejection)
    assert reason.reason_code not in policy._EVIDENCE_ABSENCE_REASON_CODES
    assert f"{sharpe:.2f}" in reason and "cost-stressed Sharpe" in reason


@pytest.mark.parametrize("field", ["stressed", "degradation_pct"])
def test_missing_cost_measurement_is_not_a_zero_or_a_cached_pass(forven_db: object, field: str) -> None:
    sid = "partial-cost"
    row = _paper_strategy(sid)
    _insert_validation_row(sid, "walk_forward", _wf())
    cost = _cost()
    del cost[field]
    _insert_validation_row(sid, "cost_stress", cost)
    stale = {"verdict_tests": {"cost_stress": {"stressed_sharpe": 1.3, "degradation_pct": 5.0}}}
    reason = policy._strict_robustness_reject(sid, row, stale, policy.load_pipeline_config())
    assert isinstance(reason, policy.GateRejection)
    assert reason.reason_code == "missing_evidence"
    assert reason.validation_steps == ("cost_stress",)


@pytest.mark.parametrize(("key", "bad"), [
    ("sharpe_ratio", True), ("sharpe_ratio", "inf"), ("total_trades", "bad"),
    ("total_trades", False), ("total_trades", 0), ("total_trades", -1),
])
def test_cost_rerun_needs_finite_sharpe_and_actual_trades(key: str, bad: object) -> None:
    cost = _cost()
    cost["stressed"][key] = bad
    assert not validate_robustness_payload("cost_stress", cost)["ok"]


def test_zero_observations_survive_fallback_aliases_and_nested_cache_values(forven_db: object) -> None:
    sid = "zero-alias"
    row = _paper_strategy(sid)
    _insert_validation_row(sid, "walk_forward", {
        **_wf(), "total_oos_trades": 0, "degradation": 0, "avg_oos_sharpe": 0,
        "sharpe_degradation": 0.75, "aggregate_oos": {"sharpe": 1.9, "total_trades": 55},
    })
    _insert_validation_row(sid, "monte_carlo", {
        "verdict": "PASS", "n_trades": 40, "n_simulations": 150, "max_dd_p95_ratio": 0,
        "percentile_score": 0, "robustness_pct": 0.99,
    })
    metrics = {"verdict_tests": {
        "walk_forward": {"avg_oos_sharpe": 1.6, "total_oos_trades": 65, "notes": {"old": True}},
        "monte_carlo": {"max_dd_p95": 0.3, "percentile_score": 0.8, "paths": [[1, 2]]},
    }}
    payloads, _ = policy._extract_gauntlet_verdict_payloads(sid, row, metrics)
    assert payloads["walk_forward"]["avg_oos_sharpe"] == 0
    assert payloads["walk_forward"]["total_oos_trades"] == 0
    assert payloads["walk_forward"]["degradation"] == 0
    assert payloads["monte_carlo"]["percentile_score"] == 0
    assert payloads["monte_carlo"]["max_dd_p95"] == 0


@pytest.mark.parametrize("has_stale_cache", [False, True])
def test_current_walk_forward_baseline_reaches_live_gate_and_rechecks_current_thresholds(
    forven_db: object, has_stale_cache: bool,
) -> None:
    sid = "actual-hurdle"
    stale = {"verdict_tests": {"walk_forward": {
        "baseline_hurdle": {"n_days": 365, "alpha_pct": -4, "alpha_t": -1.1},
    }}} if has_stale_cache else {}
    row = _paper_strategy(sid, metrics=stale)
    measured = {"n_days": 365, "alpha_pct": 1.5, "alpha_t": 0.8, "status": "pass"}
    _insert_validation_row(sid, "walk_forward", {**_wf(), "baseline_hurdle": measured})
    _insert_validation_row(sid, "cost_stress", _cost())
    cfg = policy.load_pipeline_config()
    assert policy._strict_robustness_reject(sid, row, stale, cfg) is None
    cfg["gauntlet"]["wfa_baseline_min_alpha_pct"] = 2.0
    reason = policy._strict_robustness_reject(sid, row, stale, cfg)
    assert isinstance(reason, policy.GateRejection)
    assert reason.reason_code == "baseline_hurdle_reject"
    assert "+1.5%" in reason and "+2.0%" in reason
    cfg["gauntlet"]["wfa_baseline_hurdle_live"] = "observe"
    assert policy._strict_robustness_reject(sid, row, stale, cfg) is None
