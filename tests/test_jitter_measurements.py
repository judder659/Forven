"""A jitter verdict requires ten genuinely measured perturbations."""

from __future__ import annotations

import math

import pytest
from fastapi import HTTPException

from forven import policy
from forven.gauntlet import tasks
from forven.gauntlet.legitimacy import PARAM_JITTER_MIN_RERUNS
from forven.robustness import engine
from forven.robustness.models import ParamJitterBody
from tests.test_param_jitter_sweep import BASE_PARAMS, _strategy, _wire


@pytest.mark.parametrize("bad", [None, "nan", True, float("inf")])
def test_missing_measurements_cannot_supply_the_minimum_sample(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, bad: object,
) -> None:
    strategy_id = _strategy()
    _wire(monkeypatch, strategy_id)

    def rerun(**kwargs: object) -> dict:
        return {"metrics": {"total_trades": 5, "sharpe": 1.0 if kwargs["params"] == BASE_PARAMS else bad}}

    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", rerun)
    with pytest.raises(HTTPException) as caught:
        engine._run_param_jitter_analysis(ParamJitterBody(strategy_id=strategy_id, result_id="base"))
    assert "jitter" in caught.value.detail.lower()


@pytest.mark.parametrize("cap", [1, PARAM_JITTER_MIN_RERUNS - 1])
def test_a_legacy_tiny_cap_blocks_before_reruns_and_names_the_exact_settings_repair(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, cap: int,
) -> None:
    sid = _strategy()
    calls = _wire(monkeypatch, sid, thresholds={"param_jitter_max_iterations": cap})
    monkeypatch.setattr(tasks, "_workflow_baseline", lambda workflow: {"result_id": "base"})
    monkeypatch.setattr(tasks, "_run_parameter_jitter", engine._run_param_jitter_analysis)
    monkeypatch.setattr(tasks, "_required_tests", lambda workflow: ["parameter_jitter"])
    outcome = tasks.run_parameter_jitter({"strategy_id": sid}, {})
    assert outcome["status"] == "blocked_operator" and not outcome["retryable"]
    assert outcome["merit"] is False
    assert "Max reruns" in outcome["message"] and "10" in outcome["message"]
    assert not calls


def test_a_short_manual_probe_reports_insufficient_evidence_instead_of_a_pass(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = _strategy()
    calls = _wire(monkeypatch, sid)
    result = engine._run_param_jitter_analysis(ParamJitterBody(strategy_id=sid, result_id="base", n_iterations=5))
    assert len(calls) == 6
    assert result["verdict"] == "INSUFFICIENT" and result["n_measured"] == 5


def test_old_zero_means_default_reruns_while_zero_deadline_keeps_the_worker_timeout(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = _strategy()
    thresholds = {"param_jitter_max_iterations": 0, "param_jitter_deadline_seconds": 0}
    calls = _wire(monkeypatch, sid, thresholds=thresholds)
    seen: list[float] = []
    real = engine._run_backtests_chunked_parallel

    def run(thunks: list, *, workers: int, deadline_s: float) -> tuple:
        seen.append(deadline_s)
        return real(thunks, workers=workers, deadline_s=deadline_s)

    monkeypatch.setattr(engine, "_run_backtests_chunked_parallel", run)
    result = engine._run_param_jitter_analysis(ParamJitterBody(strategy_id=sid, result_id="base"), outer_budget_s=600)
    assert len(calls) == 31 and result["n_measured"] == 30
    assert len(seen) == 1 and math.isfinite(seen[0]) and 0 < seen[0] < 600
    displayed = policy.pipeline_thresholds_for_display({"robustness_thresholds": thresholds})
    assert displayed["robustness_thresholds"]["param_jitter_max_iterations"] == 30
    assert thresholds["param_jitter_max_iterations"] == 0
