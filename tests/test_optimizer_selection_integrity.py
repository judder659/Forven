"""Selection, paired comparison and confirmation use distinct chronological evidence."""

from __future__ import annotations

from collections.abc import Iterator

import numpy as np
import pandas as pd
import pytest

from forven.strategies import backtest, optimizer
from forven.strategies.optimization_acceptance import (
    evaluate_optimization_candidate,
    valid_optimization_windows,
    wfa_matches_comparison,
)
from tests.test_optimization_acceptance import _wfa


def _trial(sharpe: float, *, trades: int = 30, net: float = .1, train_net: float = .1) -> dict:
    oos = {"sharpe": sharpe, "total_trades": trades, "total_return_pct": net}
    return {
        "metrics": {
            **oos, "out_of_sample": dict(oos),
            "in_sample": {"sharpe": .7, "total_trades": 50, "total_return_pct": train_net},
        },
    }


def test_sharpe_support_is_only_a_diagnostic_and_search_keeps_objective(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trials = {
        1: _trial(10, trades=1), 2: _trial(4, train_net=-.1),
        3: _trial(1.5), 4: _trial(6, net=-.2), 5: _trial(3, trades=10),
        6: _trial(float("nan")), 7: _trial(float("inf")), 8: {"metrics": {}},
    }
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **kw: pd.DataFrame())
    monkeypatch.setattr(optimizer, "backtest_strategy", lambda **kw: trials[kw["params"]["period"]])
    monkeypatch.setattr(optimizer, "score_strategy", lambda _: 42.)
    args = ("S-grid", "BTC", "rsi_momentum", {"period": list(trials)})
    ranked = optimizer.grid_search(*args, allow_partial_on_timeout=False)
    assert [r["params"]["period"] for r in ranked] == [1, 4, 2, 5, 3]
    assert [r["selection_support"] for r in ranked] == [
        "exploratory", "exploratory", "reliable", "thin", "consistent",
    ]
    assert all(r["trials_evaluated"] == 8 for r in ranked)
    assert optimizer.grid_search(*args)[0]["params"] == {"period": 1}
    assert optimizer.grid_search(*args, objective="total_return_pct")[0]["objective_value"] == .1


def test_ties_retain_current_parameters_then_sampling_order_even_when_workers_finish_backwards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **kw: pd.DataFrame())
    monkeypatch.setattr(optimizer, "backtest_strategy", lambda **kw: _trial(.9))
    monkeypatch.setattr(optimizer, "score_strategy", lambda _: 42.)
    monkeypatch.setattr(optimizer, "as_completed", lambda jobs, timeout: reversed(list(jobs)))
    ranked = optimizer.grid_search(
        "S-grid", "BTC", "rsi_momentum", {"period": [3, 7, 12, 14]},
        base_params={"period": 12}, allow_partial_on_timeout=False,
    )
    assert [r["params"]["period"] for r in ranked] == [12, 3, 7, 14]


def test_interrupted_gauntlet_cannot_use_a_partial_grid(monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(jobs: dict, timeout: float) -> Iterator[object]:
        yield next(iter(jobs))
        raise TimeoutError

    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **kw: pd.DataFrame())
    monkeypatch.setattr(optimizer, "backtest_strategy", lambda **kw: _trial(.9))
    monkeypatch.setattr(optimizer, "score_strategy", lambda _: 42.)
    monkeypatch.setattr(optimizer, "as_completed", interrupted)
    with pytest.raises(TimeoutError, match="1 valid"):
        optimizer.grid_search("S-grid", "BTC", "rsi_momentum", {"period": [8, 14]}, allow_partial_on_timeout=False)


@pytest.mark.parametrize("key,tf,bars", [("timeframe", "15m", 2880), ("_timeframe", "4h", 180)])
def test_implicit_duration_uses_the_declared_interval_for_grid_and_validation(
    monkeypatch: pytest.MonkeyPatch, key: str, tf: str, bars: int,
) -> None:
    calls = {}
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {"backtest_duration_days": 30})
    monkeypatch.setattr("forven.quant_skills_extractor.record_backtest_for_learning", lambda **kw: None)
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **kw: pd.DataFrame())
    monkeypatch.setattr(optimizer, "grid_search", lambda *a, **kw: calls.update(grid=kw) or [
        {"params": {"period": 14}, "metrics": {}, "fitness": 1.},
    ])
    monkeypatch.setattr(optimizer, "walk_forward", lambda **kw: calls.update(wfa=kw) or {})
    optimizer.optimize_strategy(
        "S-interval", asset="BTC", strategy_type="rsi_momentum", base_params={key: tf},
        param_space={"period": [14]},
    )
    assert calls["grid"]["bars"] == bars
    assert calls["grid"]["timeframe"] == calls["wfa"]["timeframe"] == tf


def _dated_history(monkeypatch: pytest.MonkeyPatch, n: int = 1000) -> pd.DataFrame:
    dates = pd.date_range("2025-01-01", periods=n + 210, freq="h", tz="UTC")
    frame = pd.DataFrame({"open": 100., "high": 101., "low": 99., "close": 100., "volume": 10.}, index=dates)

    def load(*, start_date: str, end_date: str, **kwargs: object) -> pd.DataFrame:
        return backtest._filter_backtest_frame_to_window(frame, start_date=start_date, end_date=end_date)

    monkeypatch.setattr(backtest, "load_backtest_candles", load)
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {
        "default_leverage": 2., "backtest_fee_bps": 7., "backtest_slippage_bps": 0.,
    })
    monkeypatch.setattr("forven.quant_skills_extractor.record_backtest_for_learning", lambda **kw: None)
    return frame.iloc[210:]


def _run(frame: pd.DataFrame, **kwargs: object) -> dict:
    return optimizer.optimize_strategy(
        "S-nested", asset="BTC", strategy_type="rsi_momentum", base_params={"period": 14},
        param_space={"period": [12, 14]}, timeframe="1h", bars=len(frame), minimum_validation_bars=420,
        start_date=frame.index[0].isoformat(), end_date=frame.index[-1].isoformat(), **kwargs,
    )


@pytest.mark.parametrize("n", [846, 1000])
def test_every_parameter_decision_stops_before_confirmation(
    monkeypatch: pytest.MonkeyPatch, n: int,
) -> None:
    frame = _dated_history(monkeypatch, n)
    boundary = frame.index[-420]
    grid_calls, wfa_calls = [], []

    def trial(**kw: object) -> dict:
        grid_calls.append(kw)
        return _trial(1.5 if kw["params"]["period"] == 12 else .5)

    def walk(**kw: object) -> dict:
        wfa_calls.append(kw)
        sharpe = 1.5 if kw["params"]["period"] == 12 else .5
        result = _wfa([sharpe] * kw["n_splits"])
        result["oos_start"] = kw["oos_start"]
        dates = frame.loc[kw["oos_start"]:kw["end_date"]].index
        for split, fold in zip(result["splits"], np.array_split(dates.to_numpy(), kw["n_splits"])):
            split["date_range"] = {"split_at": fold[0].isoformat(), "end": fold[-1].isoformat()}
        return result

    monkeypatch.setattr(optimizer, "backtest_strategy", trial)
    monkeypatch.setattr(optimizer, "score_strategy", lambda _: 42.)
    monkeypatch.setattr(optimizer, "walk_forward", walk)
    monkeypatch.setattr(backtest, "walk_forward", walk)
    result = _run(frame, validation_not_before=boundary.isoformat())
    assert result.get("validated") is True, result
    assert result["selection_window"]["bars"] == n - 420 - 6
    assert result["selection_window"]["start"] == frame.index[0].isoformat()
    assert result["validation_window"]["start"] == boundary.isoformat()
    assert result["grid_window"]["bars"] == int(.70 * (n - 420 - 6))
    assert not valid_optimization_windows({
        **result, "grid_window": {**result["grid_window"], "end": result["optimizer_validation_window"]["start"]},
    })
    assert len(grid_calls) == 2
    for kw in grid_calls:
        assert pd.Timestamp(kw["end_date"]) < pd.Timestamp(result["optimizer_validation_window"]["start"])
        assert kw["candles_df"].index[-1] == pd.Timestamp(kw["end_date"])
        assert kw["persist_legacy_run"] is kw["sync_strategy_state"] is False
    decision = evaluate_optimization_candidate(
        strategy_id="S-nested", asset="BTC", strategy_type="rsi_momentum", eval_timeframe="1h",
        current_params={"period": 14}, candidate_params=result["best_params"],
        optimization_metrics={**result, "status": "succeeded"},
    )
    assert decision.accepted, decision.reason
    assert len(wfa_calls) == 3  # winner precheck and a single paired comparison
    for kw in wfa_calls:
        assert kw["start_date"] == result["selection_window"]["start"]
        assert kw["end_date"] == result["selection_window"]["end"]
        assert kw["oos_start"] == result["optimizer_validation_window"]["start"]
        assert kw["n_splits"] == result["optimizer_validation_window"]["n_splits"] == 2
        assert pd.Timestamp(kw["oos_start"]) < pd.Timestamp(kw["end_date"]) < boundary
    for kw in grid_calls + wfa_calls:
        assert kw["as_of"] == result["as_of"]
        assert (kw["fee_bps"], kw["slippage_bps"], kw["leverage"]) == (7., 0., 2.)
    late = walk(**wfa_calls[-1])
    late["splits"][-1]["date_range"]["end"] = boundary.isoformat()
    assert not wfa_matches_comparison(late, result["optimizer_validation_window"])


@pytest.mark.parametrize("defect", ["overlap", "bad_date", "missing_history"])
def test_missing_or_overlapping_validation_never_starts_a_grid(
    monkeypatch: pytest.MonkeyPatch, defect: str,
) -> None:
    frame = _dated_history(monkeypatch, 839 if defect == "missing_history" else 1000)
    monkeypatch.setattr(optimizer, "grid_search", lambda *a, **kw: pytest.fail("no valid split"))
    cutoff = frame.index[-419 if defect == "overlap" else -420].isoformat()
    result = _run(frame, validation_not_before="invalid" if defect == "bad_date" else cutoff)
    assert result["reason_code"] == "insufficient_evidence"


@pytest.mark.parametrize("window,key,bad", [
    ("grid_window", "bars", 293),
    ("grid_window", "start", "2024-12-31"),
    ("optimizer_validation_window", "end", "2025-01-18T12:00:00Z"),
    ("optimizer_validation_window", "n_splits", 1),
    ("optimizer_validation_window", "n_splits", True),
    ("selection_window", "bars", 420.5),
    ("validation_window", "bars", 419),
    ("validation_window", "start", "2025-01-18T11:00:00Z"),
])
def test_nested_metadata_requires_contained_disjoint_dates_and_consistent_sizes(
    window: str, key: str, bad: object,
) -> None:
    dates = pd.date_range("2025-01-01", periods=840, freq="h", tz="UTC")

    def span(start: int, end: int) -> dict:
        return {"start": dates[start].isoformat(), "end": dates[end - 1].isoformat(), "bars": end - start}

    config = {
        "holdout_applied": True,
        "grid_window": span(0, 294),
        "optimizer_validation_window": {**span(294, 420), "n_splits": 2},
        "selection_window": span(0, 420),
        "validation_window": span(420, 840),
        "minimum_validation_bars": 420,
        "validation_not_before": dates[420].isoformat(),
    }
    assert valid_optimization_windows(config)
    config[window][key] = bad
    assert not valid_optimization_windows(config)


def test_explicit_leverage_range_validates_at_the_winning_leverage(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = _dated_history(monkeypatch)
    wfa_calls = []
    monkeypatch.setattr(optimizer, "backtest_strategy", lambda **kw: _trial(kw["leverage"]))
    monkeypatch.setattr(optimizer, "score_strategy", lambda _: 42.)
    monkeypatch.setattr(optimizer, "walk_forward", lambda **kw: wfa_calls.append(kw) or _wfa([1., 1.]))
    result = _run(frame, leverage=2., execution_param_space={"leverage": [1, 3]})
    assert result["best_execution_controls"]["leverage"] == 3
    assert wfa_calls[0]["leverage"] == result["leverage"] == 3


def test_changing_only_confirmation_prices_cannot_influence_optimizer_or_its_wfa(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real signals, kernel, costs, grid and walk-forward on local synthetic bars."""
    dates = pd.date_range("2025-01-01", periods=2400, freq="h", tz="UTC")
    price = 100. + 3. * np.sin(np.arange(len(dates)) * (2 * np.pi / 24))
    frame = pd.DataFrame({
        "open": price, "high": price + .2, "low": price - .2, "close": price,
        "volume": 1_000., "funding_rate": 0.,
    }, index=dates)
    boundary = dates[-720]

    def load(*, start_date: str, end_date: str, **kwargs: object) -> pd.DataFrame:
        return backtest._filter_backtest_frame_to_window(frame, start_date=start_date, end_date=end_date)

    monkeypatch.setattr(backtest, "load_backtest_candles", load)
    monkeypatch.setattr(backtest, "_should_use_process_isolation", lambda: False)
    monkeypatch.setattr("forven.quant_skills_extractor.record_backtest_for_learning", lambda **kw: None)

    def run() -> dict:
        return optimizer.optimize_strategy(
            "S-synthetic", asset="BTC", strategy_type="ema_cross", timeframe="1h",
            base_params={"ema_slow": 8, "ema_regime": 3, "adx_min": 0, "ema_fast": 7},
            param_space={"ema_fast": [2, 6]}, bars=2400, minimum_validation_bars=720,
            start_date=dates[0].isoformat(), end_date=dates[-1].isoformat(),
            validation_not_before=boundary.isoformat(), as_of=dates[-1].isoformat(),
        )

    original = run()
    assert valid_optimization_windows(original), original.get("error")
    assert original["best_metrics"]["total_trades"] > 0
    assert original["validation_dataset_fingerprint"]
    assert original["validated"] == (original["wfa_verdict"] == "PASS")
    assert original["validation_window"]["start"] == boundary.isoformat()
    # Change the entire later regime, including a large price discontinuity.
    frame.loc[boundary:, ["open", "high", "low", "close"]] *= 8
    changed = run()
    for key in ("best_params", "best_metrics", "wfa_verdict", "wfa_degradation", "validation_dataset_fingerprint"):
        assert changed[key] == original[key]


@pytest.mark.parametrize("leg", ["headline", "in_sample", "out_of_sample"])
def test_missing_costs_cannot_win_or_reduce_the_charge_for_trying_an_extra_variant(
    monkeypatch: pytest.MonkeyPatch, leg: str,
) -> None:
    trials = {12: _trial(3.), 14: _trial(1.)}
    for trial in trials.values():
        trial["metrics"]["funding_complete"] = True
    partial = trials[12]["metrics"]
    (partial if leg == "headline" else partial[leg])["funding_complete"] = False
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **kw: pd.DataFrame())
    monkeypatch.setattr(optimizer, "backtest_strategy", lambda **kw: trials[kw["params"]["period"]])
    monkeypatch.setattr(optimizer, "score_strategy", lambda _: 42.)
    monkeypatch.setattr("forven.gauntlet.deflated_sharpe.per_trade_sharpe", lambda _: .4)
    ranked = optimizer.grid_search("S-grid", "BTC", "rsi_momentum", {"period": [12, 14]})
    assert [r["params"]["period"] for r in ranked] == [14, 12]
    assert [r["trade_sharpe"] for r in ranked] == [.4, None]
    assert all(r["trials_evaluated"] == 2 for r in ranked)


@pytest.mark.parametrize("unpriced", ["grid", "training", "test", "total"])
def test_partial_funding_is_diagnostic_even_if_the_walk_forward_says_pass(
    monkeypatch: pytest.MonkeyPatch, unpriced: str,
) -> None:
    frame = _dated_history(monkeypatch)
    trial = _trial(2.)
    trial["metrics"]["funding_complete"] = unpriced != "grid"
    monkeypatch.setattr(optimizer, "backtest_strategy", lambda **kw: trial)
    monkeypatch.setattr(optimizer, "score_strategy", lambda _: 42.)
    learned = []
    monkeypatch.setattr("forven.quant_skills_extractor.record_backtest_for_learning", lambda **kw: learned.append(kw))

    def walk(**kw: object) -> dict:
        result = _wfa([1.] * kw["n_splits"])
        result["oos_start"] = kw["oos_start"]
        dates = frame.loc[kw["oos_start"]:kw["end_date"]].index
        for split, fold in zip(result["splits"], np.array_split(dates.to_numpy(), kw["n_splits"])):
            split["date_range"] = {"split_at": fold[0].isoformat(), "end": fold[-1].isoformat()}
        result["aggregate_oos"]["funding_complete"] = unpriced != "total"
        result["splits"][0]["out_of_sample"]["funding_complete"] = unpriced != "test"
        result["splits"][0]["in_sample"] = {"funding_complete": unpriced != "training"}
        return result

    monkeypatch.setattr(optimizer, "walk_forward", walk)
    result = _run(frame, validation_not_before=frame.index[-420].isoformat())
    assert result["n_trials"] == 2
    assert result["wfa_verdict"] == "PASS"
    assert result["validated"] is False
    assert result["validation_status"] == "funding_incomplete"
    assert learned == []
    # An older writer might have set a stale validation bit.
    saved = {**result["best_metrics"], **result, "status": "succeeded", "validated": True}
    if unpriced == "grid":
        saved.pop("validation_status")
    decision = evaluate_optimization_candidate(
        strategy_id="S-nested", asset="BTC", strategy_type="rsi_momentum",
        current_params={"period": 14}, candidate_params={"period": 12}, optimization_metrics=saved,
    )
    assert not decision.accepted and "funding" in decision.reason


def test_unpriced_completed_job_cannot_trigger_learning(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import quant_skills_extractor as skills

    submissions = []
    monkeypatch.setattr(skills._executor, "submit", lambda *a: submissions.append(a))
    metrics = {"total_trades": 120, "funding_complete": True}
    skills.maybe_extract({"metrics": {**metrics, "in_sample": {"funding_complete": False}}})
    skills.maybe_extract({"metrics": {**metrics, "validation_status": "funding_incomplete"}})
    assert submissions == []
    skills.maybe_extract({"metrics": metrics})
    assert len(submissions) == 1
