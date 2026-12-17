"""Robustness must test the measured trades and the costs of the chosen baseline."""

from __future__ import annotations

from typing import Any

import pandas as pd
import pytest
from fastapi import HTTPException

from forven import api_core, policy
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.gauntlet.legitimacy import validate_robustness_payload
from forven.robustness import engine
from forven.sample_data import btc_sample
from forven.strategies import backtest
from forven.strategies.execution_contract import EXECUTION_WARMUP


def _cost(**overrides: Any) -> engine.CostStressBody:
    return engine.CostStressBody(
        **{"strategy_id": "S", "symbol": "BTC/USDT", "timeframe": "1h", "baseline_result_id": "B", **overrides},
    )


@pytest.fixture
def baseline(monkeypatch: pytest.MonkeyPatch) -> dict:
    params = {"ema_period": 20}
    detail = {
        "strategy_id": "S", "symbol": "BTC/USDT", "timeframe": "1h",
        "start": "2026-01-22T00:00:00+00:00", "end": "2026-04-22T00:00:00+00:00",
        "metrics": {"total_trades": 50, "sharpe_ratio": 2.2, "total_return": 0.15},
        "config": {"params": params, "engine_version": BACKTEST_ENGINE_VERSION, "whole_window": True},
    }
    monkeypatch.setattr(api_core, "get_backtest_result", lambda *a, **kw: detail)
    monkeypatch.setattr(api_core, "get_settings", lambda: {
        "backtest_fee_bps": 4.5, "backtest_slippage_bps": 2.0, "backtest_include_funding": True,
    })
    monkeypatch.setattr(engine, "_load_strategy_row", lambda _: {"strategy_type": "adl", "params": params})
    monkeypatch.setattr(policy, "load_pipeline_config", lambda: {"robustness_thresholds": {}})
    return detail


def test_thin_fold_loss_stays_in_degradation_but_cannot_supply_a_required_fold(
    baseline: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = {"gauntlet": {"wfa_min_folds": 3}, "robustness_thresholds": {"wfa_min_fold_trades": 5}}
    monkeypatch.setattr(policy, "load_pipeline_config", lambda: cfg)
    monkeypatch.setattr(backtest, "walk_forward", lambda **kw: {
        "aggregate_oos": {"total_trades": 21},
        "splits": [
            {"in_sample": {"sharpe": 1.0}, "out_of_sample": {"sharpe": value, "total_trades": count}}
            for value, count in [(1, 10), (1, 10), (-2, 1)]
        ],
    })
    raw = engine._run_walk_forward_analysis(engine.WalkForwardBody(strategy_id="S", symbol=baseline["symbol"]))
    assert raw["avg_oos_sharpe"] == 0.0
    assert raw["degradation"] == 1.0
    projected = policy._validation_row_to_verdict_payload("walk_forward", raw, {}, pipeline=cfg)
    assert projected["folds"] == 2 and projected["pass_rate"] == 1.0
    floors = policy._PAPER_GATE_FLOORS
    reason = policy._wfa_consistency_reason(
        projected, policy._wfa_thresholds(cfg["gauntlet"], floors), cfg["robustness_thresholds"], floors,
    )
    assert isinstance(reason, policy.GateRejection) and reason.reason_code == "wfa_window_insufficient"


@pytest.mark.parametrize("whole", [True, False])
def test_reruns_reproduce_actual_scored_bars_and_resolved_costs(
    baseline: dict, monkeypatch: pytest.MonkeyPatch, whole: bool,
) -> None:
    """Engine 13 stores the requested start and loads indicator history before it."""
    sample = btc_sample()
    assert sample is not None
    frame = pd.read_parquet(sample).set_index("timestamp")
    frame["funding_rate"] = 0.0001
    original = backtest.backtest_strategy(
        strategy_id="S", strategy_type="adl", params=baseline["config"]["params"], asset="BTC/USDT",
        timeframe="1h", leverage=1.5, initial_capital=5000.0, fee_bps=3.0, slippage_bps=1.0,
        candles_df=frame, start_date=baseline["start"], end_date=baseline["end"], whole_window=whole,
        persist_legacy_run=False, sync_strategy_state=False, regime_gate=False,
    )
    assert not original.get("error"), original.get("error")
    baseline["metrics"] = original["metrics"]
    baseline["config"].update(
        whole_window=whole, execution_contract=original["metrics"]["execution_contract"],
        as_of="2026-04-23T20:00:00Z", data_venue="okx:spot",
    )
    loads: list[dict] = []
    results: list[dict] = []
    run = backtest.backtest_strategy

    def load(**kwargs: Any) -> pd.DataFrame:
        loads.append(kwargs)
        return backtest._filter_backtest_frame_to_window(
            frame, start_date=kwargs["start_date"], end_date=kwargs["end_date"], warmup_bars=kwargs["warmup_bars"],
        )

    def rerun(**kwargs: Any) -> dict:
        result = run(**kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(backtest, "load_backtest_candles", load)
    monkeypatch.setattr(backtest, "backtest_strategy", rerun)
    cost = engine._run_cost_stress_analysis(_cost())
    jitter = engine._run_param_jitter_analysis(engine.ParamJitterBody(strategy_id="S", result_id="B", n_iterations=1))
    assert len(loads) == 2
    for args in loads:
        assert args["warmup_bars"] == EXECUTION_WARMUP
        assert args["as_of"] == baseline["config"]["as_of"]
        assert args["data_venue"] == baseline["config"]["data_venue"]
    assert len(results) == 4
    for reference in (results[0], results[2]):
        assert reference["metrics"]["out_of_sample"] == original["metrics"]["out_of_sample"]
        assert reference["trades"] == original["trades"]
    assert results[1]["metrics"]["execution_contract"]["fee_bps"] == 6.0
    assert results[1]["metrics"]["execution_contract"]["slippage_bps"] == 2.0
    assert cost["baseline_fee_source"] == "baseline_result"
    assert jitter["reference_sharpe"] == pytest.approx(original["metrics"]["sharpe"], abs=0.0005)
    assert engine._prepare_cost_stress_context(_cost())["baseline_result_id"] == "B"


@pytest.mark.parametrize("step", ["jitter", "cost"])
def test_missing_dated_candles_never_fall_back_to_unrelated_bars(
    baseline: dict, monkeypatch: pytest.MonkeyPatch, step: str,
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **kw: calls.append(kw) or pd.DataFrame())
    with pytest.raises(HTTPException, match="No candle data"):
        if step == "jitter":
            engine._run_param_jitter_analysis(engine.ParamJitterBody(strategy_id="S", result_id="B"))
        else:
            engine._run_cost_stress_analysis(_cost(start_date=baseline["start"], end_date=baseline["end"]))
    assert len(calls) == 1


def test_missing_selected_cost_baseline_is_not_a_settings_based_run(
    baseline: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(*args: Any, **kwargs: Any) -> None:
        raise HTTPException(404, "No baseline")

    monkeypatch.setattr(api_core, "get_backtest_result", missing)
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **kw: pytest.fail("baseline was unavailable"))
    with pytest.raises(HTTPException, match="No baseline"):
        engine._run_cost_stress_analysis(_cost())


@pytest.mark.parametrize("step", ["jitter", "cost"])
@pytest.mark.parametrize("change", ["owner", "parameters", "funding", "as_of"])
def test_rerun_cannot_bind_different_inputs_to_current_parameters(
    baseline: dict, monkeypatch: pytest.MonkeyPatch, step: str, change: str,
) -> None:
    if change == "owner":
        baseline["strategy_id"] = "some-other-strategy"
    elif change == "parameters":
        baseline["config"]["params"] = {"ema_period": 12}
    elif change == "funding":
        baseline["config"]["execution_contract"] = {"include_funding": False}
    else:
        baseline["config"]["as_of"] = "2026-04-24T00:00:00Z"
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **kw: pytest.fail("different baseline"))
    with pytest.raises(HTTPException):
        if step == "jitter":
            engine._run_param_jitter_analysis(
                engine.ParamJitterBody(strategy_id="S", result_id="B", as_of="2026-04-23T00:00:00Z"),
            )
        else:
            engine._run_cost_stress_analysis(_cost(as_of="2026-04-23T00:00:00Z"))


@pytest.mark.parametrize("change", [{"symbol": "ETH/USDT"}, {"timeframe": "1d"}])
def test_cost_cannot_transplant_baseline_to_another_market(
    baseline: dict, monkeypatch: pytest.MonkeyPatch, change: dict,
) -> None:
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **kw: pytest.fail("different market"))
    with pytest.raises(HTTPException):
        engine._run_cost_stress_analysis(_cost(**change))


@pytest.mark.parametrize("sharpe", [None, True, float("inf"), float("nan")])
def test_unmeasured_cost_does_not_issue_a_merit_verdict(
    baseline: dict, monkeypatch: pytest.MonkeyPatch, sharpe: object,
) -> None:
    monkeypatch.setattr(engine, "_load_rerun_candles", lambda *a, **kw: pd.DataFrame({"close": [10.0]}))
    monkeypatch.setattr(backtest, "backtest_strategy", lambda **kw: {"metrics": {"total_trades": 5, "sharpe": sharpe}})
    with pytest.raises(HTTPException, match="Sharpe"):
        engine._run_cost_stress_analysis(_cost())


def test_cost_verdict_uses_numeric_sharpe_before_display_rounding(
    baseline: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine, "_load_rerun_candles", lambda *a, **kw: pd.DataFrame({"close": [10.0]}))
    sharpes = iter((1.0, 0.29996))
    monkeypatch.setattr(backtest, "backtest_strategy", lambda **kw: {"metrics": {"total_trades": 5, "sharpe": next(sharpes)}})
    result = engine._run_cost_stress_analysis(_cost())
    assert result["stressed"]["sharpe"] == 0.29996
    assert result["degradation_pct"] == pytest.approx(70.004)
    assert result["verdict"] == "FAIL"


@pytest.mark.parametrize("fee,slip", [(1, 1), (0.5, 2), (2, float("inf"))])
def test_cost_stress_requires_a_real_increase(
    baseline: dict, monkeypatch: pytest.MonkeyPatch, fee: float, slip: float,
) -> None:
    monkeypatch.setattr(engine, "_load_rerun_candles", lambda *a, **kw: pytest.fail("no valid stress"))
    with pytest.raises(HTTPException, match="increase"):
        engine._run_cost_stress_analysis(_cost(fee_multiplier=fee, slippage_multiplier=slip))


@pytest.mark.parametrize("count", [True, 50.5, float("inf")])
def test_malformed_trade_counts_never_describe_a_complete_sample(baseline: dict, count: object) -> None:
    baseline["metrics"]["total_trades"] = count
    with pytest.raises(HTTPException, match="trade count"):
        engine._run_monte_carlo_analysis(engine.MonteCarloBody(result_id="B"))


@pytest.mark.parametrize("value,pct", [(1, 0), (0, 10)])
def test_jitter_cannot_grade_unchanged_parameters(
    baseline: dict, monkeypatch: pytest.MonkeyPatch, value: int, pct: float,
) -> None:
    baseline["config"]["params"]["ema_period"] = value
    monkeypatch.setattr(engine, "_load_rerun_candles", lambda *a, **kw: pytest.fail("no perturbation"))
    with pytest.raises(HTTPException, match="perturbation"):
        engine._run_param_jitter_analysis(engine.ParamJitterBody(strategy_id="S", result_id="B", jitter_pct=pct))


def test_regime_legitimacy_only_counts_qualifying_buckets() -> None:
    payload = {"n_regimes": 0, "regimes": [{"name": "TREND_UP"}, {"name": "TREND_DOWN"}]}
    assert validate_robustness_payload("regime_split", payload)["ok"] is False


def test_regime_split_reuses_causal_kernel_labels_even_if_the_lake_is_unavailable(
    baseline: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline["trades"] = [
        {"entry_time": stamp.isoformat(), "regime": "TREND_UP" if i < 25 else "TREND_DOWN", "return_pct": 1.0}
        for i, stamp in enumerate(pd.date_range(baseline["start"], periods=50, freq="h"))
    ]
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **kw: pytest.fail("causal labels already persisted"))
    result = engine._run_regime_split_analysis(engine.RegimeSplitBody(result_id="B"))
    assert result["n_regimes"] == 2 and result["n_classified_trades"] == 50
    assert result["profitable_regime_share"] == 1.0


def test_unlabelled_trades_can_only_see_history_before_their_fill_and_never_bridge_a_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dates = pd.date_range("2026-01-01", periods=240, freq="h", tz="UTC")
    frame = pd.DataFrame({"close": 1.0}, index=dates).drop(dates[235])
    fill = dates[228]
    frame.loc[fill, "close"] = 5000.0
    trades = [
        {"entry_time": stamp.isoformat(), "return_pct": 0.4}
        for stamp in (fill, dates[235], dates[-1] + pd.Timedelta(hours=1))
    ]
    seen: list[pd.Timestamp] = []

    def classify(window: pd.DataFrame) -> str:
        seen.append(window.index[-1])
        return "HIGH_VOL" if window["close"].max() > 100.0 else "TREND_UP"

    monkeypatch.setattr(backtest, "_detect_entry_regime", classify)
    result = engine._regime_classify_trades_worker(frame, trades)
    assert seen == [dates[227]]
    assert result["by_regime_returns"] == {"TREND_UP": [0.004]}
    assert result["unresolved_trades"] == 2


@pytest.mark.parametrize("step", ["monte_carlo", "regime_split"])
def test_truncated_trade_files_cannot_supply_a_profitable_subset(baseline: dict, step: str) -> None:
    baseline["trades"] = [
        {"entry_time": stamp.isoformat(), "return_pct": 1.0, "regime": "TREND_UP"}
        for stamp in pd.date_range(baseline["start"], periods=49, freq="h")
    ]
    with pytest.raises(HTTPException, match="trade rows"):
        if step == "monte_carlo":
            engine._run_monte_carlo_analysis(engine.MonteCarloBody(result_id="B"))
        else:
            engine._run_regime_split_analysis(engine.RegimeSplitBody(result_id="B"))


def test_monte_carlo_measured_zero_cannot_be_overwritten_by_a_pnl_fallback(baseline: dict) -> None:
    baseline["trades"] = [{"return_pct": 0, "pnl": 100.0}] * 50
    result = engine._run_monte_carlo_analysis(engine.MonteCarloBody(result_id="B", n_simulations=100))
    assert result["prob_profitable"] == 0
    assert result["verdict"] == "FAIL"


def test_monte_carlo_tail_drawdown_uses_full_precision_for_gate_comparison() -> None:
    result = engine._monte_carlo_bootstrap_worker(
        [-0.40004], n_simulations=100, original_sharpe=0.0, original_return=0.0,
        initial_capital=10_000, mc_profitable_min=0.0, max_dd_p95_limit_pct=40.0,
    )
    assert result["drawdown_distribution"]["p95"] == 40.0
    assert result["max_dd_p95_ratio"] == pytest.approx(0.40004)
    assert result["verdict"] == "FAIL"


def test_jitter_needs_a_measured_same_window_reference(
    baseline: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine, "_load_rerun_candles", lambda *a, **kw: pd.DataFrame({"close": [10.0]}))

    def rerun(**kwargs: Any) -> dict:
        if kwargs["params"] == baseline["config"]["params"]:
            return {"error": "Reference execution failed"}
        return {"metrics": {"total_trades": 12, "sharpe": 2.0}}

    monkeypatch.setattr(backtest, "backtest_strategy", rerun)
    with pytest.raises(HTTPException, match="reference"):
        engine._run_param_jitter_analysis(engine.ParamJitterBody(strategy_id="S", result_id="B"))
