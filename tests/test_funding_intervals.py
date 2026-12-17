"""Funding accounting between candle opens must agree across timeframes."""

import numpy as np
import pandas as pd
import pytest

from forven import baseline_hurdle, market_data
from forven.strategies import backtest as bt
from forven.strategies import execution_kernel as kernel
from forven.strategies.base import DirectionalSignals
from forven.strategies.funding import align_funding, funding_coverage_pct, funding_intervals
from forven.strategies.sizing import normalize_execution_controls


@pytest.mark.parametrize("timeframe", ["15m", "1h", "4h", "1d"])
@pytest.mark.parametrize("gap", [False, True])
@pytest.mark.parametrize("offline", [False, True])
def test_signed_cost_and_coverage_are_timeframe_invariant(
    monkeypatch: pytest.MonkeyPatch, timeframe: str, gap: bool, offline: bool,
) -> None:
    hours = bt._hours_per_bar(timeframe)
    index = pd.date_range("2025-01-01", "2025-01-02", freq=pd.Timedelta(hours=hours), tz="UTC")
    candles = pd.DataFrame({"close": 100.0}, index=index)
    start = index[0].value // 1_000_000
    # A long receives 8 bps in the first block, then pays 20 bps twice.
    # A new rate at the exit open must never enter the trade's cost.
    rates = [(0, -.0001), (8, .00025), (16, .00025), (24, -.1)]
    prints = [(start + h * 3_600_000, r) for h, r in rates if not gap or h in (0, 24)]
    monkeypatch.setattr(market_data, "resolve_market_data_source", lambda: "binance")
    monkeypatch.setattr(bt, "_resolve_market_data_series", lambda *args: (prints, []))
    monkeypatch.setattr(bt, "_offline_example_series", lambda *args: (prints, [], pd.Timedelta(hours=8)))
    frame = bt._enrich_with_market_data(candles, "BTC", offline_example=offline)
    assert frame["funding_rate"].iloc[0] == -.0001
    assert funding_coverage_pct(frame, hours) == (33.33 if gap else 100.0)
    held = len(index) - 1
    context = bt._build_funding_context(frame, 2.0, timeframe)
    gross, complete = kernel._accrue_funding_gross(context, "long", 0, held, 2.0)
    expected = .0008 if gap else -.0032
    assert gross == pytest.approx(2.0 * expected)
    assert complete is not gap
    trade = {"entry_bar": 0, "bars_held": held, "direction": "short", "size_fraction_raw": .25}
    out, complete = bt._apply_funding_to_trades([trade], frame, 2.0, timeframe)
    assert out[0]["funding_cost_pct_raw"] == pytest.approx(-.5 * expected)
    assert complete is not gap


@pytest.mark.parametrize("delay_ms", [0, 47, 1000, 1001, 2500])
def test_settlement_jitter_never_rewrites_a_signal_or_earlier_accrual(delay_ms: int) -> None:
    index = pd.date_range("2025-01-01", periods=17, freq="1h", tz="UTC")
    limit = pd.Timedelta(hours=8)
    stamp = index[8] + pd.Timedelta(milliseconds=delay_ms)
    prints = pd.Series([.001, -.003, .1], index=[index[0], stamp, index[16]])
    frame = align_funding(index, prints, limit)
    for i in (7, 8, 9, 15):
        prefix = align_funding(index[:i + 1], prints.loc[:index[i]], limit)
        pd.testing.assert_frame_equal(frame.iloc[:i + 1], prefix)
    if delay_ms == 0:
        assert frame.funding_rate.iloc[8] == -.003
    else:
        assert pd.isna(frame.funding_rate.iloc[8])
    assert frame.funding_rate.iloc[9] == -.003
    charges, covered = funding_intervals(frame, 1.0)
    assert bool(covered[8]) == (delay_ms <= 1000)
    delay = delay_ms / 3_600_000
    assert charges[8] == pytest.approx((.001 * delay if delay_ms <= 1000 else 0.) - .003 * (1. - delay))
    assert charges[:8].sum() == pytest.approx(.008)
    assert not covered[-1]
    assert funding_coverage_pct(frame, 1.) == (100. if delay_ms <= 1000 else 99.99)


@pytest.mark.parametrize("offline", [False, True])
def test_hourly_feed_includes_rate_in_force_at_subhour_start(
    monkeypatch: pytest.MonkeyPatch, offline: bool,
) -> None:
    from forven import market_data_collector as collector

    index = pd.date_range("2025-01-01 00:30", periods=3, freq="15min", tz="UTC")
    first = index[0].floor("h").value // 1_000_000

    def stored(asset: str, start_ms: int, end_ms: int) -> list[tuple[int, float]]:
        return [(stamp, .001) for stamp in (first, first + 3_600_000) if start_ms <= stamp <= end_ms]

    monkeypatch.setattr(market_data, "resolve_market_data_source", lambda: "hyperliquid")
    monkeypatch.setattr(collector, "get_funding_rate_series", stored)
    monkeypatch.setattr(collector, "ensure_funding_history", lambda *args: {})
    monkeypatch.setattr(collector, "get_open_interest_series", lambda *args, **kwargs: [])
    frame = bt._enrich_with_market_data(pd.DataFrame({"close": 1.}, index=index), "BTC", offline_example=offline)
    charges, covered = funding_intervals(frame, .25)
    assert covered[:-1].all()
    assert charges.sum() == pytest.approx(.0005)


@pytest.mark.parametrize("intrabar", [False, True])
@pytest.mark.parametrize("gap", [False, True])
def test_four_hour_kernel_trade_includes_hourly_funding_once(intrabar: bool, gap: bool) -> None:
    index = pd.date_range("2025-01-01", periods=4, freq="4h", tz="UTC")
    stamps = pd.date_range(index[2], index[3], freq="1h")
    prints = pd.Series([.0001, .0002, -.0004, .0005, -.99], index=stamps)
    if gap:
        prints = prints.drop(stamps[2])
    frame = align_funding(index, prints, pd.Timedelta(hours=1)).assign(
        open=100., high=100., low=100., close=100., volume=1.,
    )
    if intrabar:
        frame.loc[index[3], ["high", "low"]] = [110., 90.]
    false = pd.Series(False, index=index)
    entries = pd.Series([False, True, False, False], index=index)
    context = bt._build_funding_context(frame, 2., "4h")
    ec = normalize_execution_controls({"sizing_mode": "full", "stop_loss_pct": 5., "take_profit_pct": 5.})
    result = kernel.simulate(
        frame, DirectionalSignals(entries, false, false, false), 1, 2., regimes=None,
        round_trip_drag=0., trade_mode="long_only", allowed_modes=("long",),
        ec=ec, initial_capital=10000., intrabar_resolver=lambda *args: "tp", funding=context,
    )
    trades = kernel.force_close(
        result, frame, leverage=2., round_trip_drag=0., trade_mode="long_only", funding=context,
    )
    assert len(trades) == 1 and trades[0]["entry_bar"] == 2 and trades[0]["bars_held"] == 1
    if intrabar:
        assert trades[0]["exit_reason"] == "take_profit"
    carried = -.0016 if gap else -.0008
    assert trades[0]["funding_cost_pct_raw"] == pytest.approx(carried)
    out, complete = bt._apply_funding_to_trades(trades, frame, 2., "4h")
    assert complete is not gap
    assert out[0]["pnl_pct_raw"] == pytest.approx((.10 if intrabar else 0.) + carried)


def test_daily_benchmark_observes_fold_boundaries_and_gap_exposure(monkeypatch: pytest.MonkeyPatch) -> None:
    index = pd.date_range("2025-01-01", periods=110, freq="1D", tz="UTC")
    stamps = pd.date_range(index[0], index[-1], freq="8h")
    rates = pd.Series(np.resize([-.0001, .00025, .00025], len(stamps)), index=stamps)
    candles = pd.DataFrame({"close": 100. + np.sin(np.arange(len(index)))}, index=index)
    curves = [[{"timestamp": t, "equity": 100.} for t in days] for days in [index[1:51], index[60:]]]
    args = dict(oos_curves=curves, trade_mode="both", fee_bps=0., slippage_bps=0., timeframe_hours=24.)
    monkeypatch.setattr(baseline_hurdle, "trend_baseline_positions", lambda close, mode: pd.Series(1., index=index))

    def measure(prints: pd.Series, *, enabled: bool = True) -> dict:
        enriched = candles.join(align_funding(index, prints, pd.Timedelta(hours=8)))
        return baseline_hurdle.compute_baseline_hurdle(candles=enriched, include_funding=enabled, **args)

    measured = measure(rates)
    uniform = measure(pd.Series(.0032 / 24., index=stamps))
    assert measured["total_return_pct"]["trend"] == pytest.approx(uniform["total_return_pct"]["trend"])
    outside = rates.drop([index[50] + pd.Timedelta(hours=8), index[54]])
    assert measure(outside) == measured
    missing = outside.drop(index[49] + pd.Timedelta(hours=8))
    gap = measure(missing)
    assert "funding" in gap["measurement_error"]
    assert baseline_hurdle.evaluate_baseline_hurdle(gap, {})["status"] == "invalid_evidence"
    assert measure(missing, enabled=False) == measure(rates, enabled=False)
