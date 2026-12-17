"""The common-price equity ledger must preserve actual kernel fill timing."""

import pandas as pd
import pytest

from forven.strategies import backtest as bt
from forven.strategies import execution_kernel as kernel
from forven.strategies.base import DirectionalSignals
from forven.strategies.funding import align_funding
from forven.strategies.sizing import normalize_execution_controls


def _simulate(
    *, low: float, high: float, stop: float = 20., target: float | None = None,
    leverage: float = 1., hedged: bool = True, last_bar: bool = False, signal_exit: bool = False,
) -> tuple[pd.DataFrame, list[dict], list[dict]]:
    index = pd.date_range("2025-01-01", periods=6, freq="4h", tz="UTC")
    frame = pd.DataFrame({"open": 100., "close": 100., "high": 100., "low": 100., "volume": 1.}, index=index)
    frame.loc[index[-1 if last_bar else 3], ["high", "low"]] = [high, low]
    enter = pd.Series([False, True, False, False, False, False], index=index)
    leave = pd.Series([False, False, False, False, signal_exit, False], index=index)
    none = pd.Series(False, index=index)
    signals = DirectionalSignals(enter, leave, enter if hedged else none, leave)
    mode = "both" if hedged else "long_only"
    result = kernel.simulate(
        frame, signals, 1, leverage, regimes=None, round_trip_drag=0., trade_mode=mode,
        allowed_modes=("long", "short") if hedged else ("long",),
        ec=normalize_execution_controls({"sizing_mode": "full", "stop_loss_pct": stop, "take_profit_pct": target}),
        initial_capital=10_000.,
    )
    trades = kernel.force_close(result, frame, leverage=leverage, round_trip_drag=0., trade_mode=mode)
    curve = bt._build_equity_curve_from_trades(trades, frame, 10_000.)
    return frame, trades, curve


@pytest.mark.parametrize("last_bar", [False, True])
def test_equal_opposite_exposures_stay_flat_through_a_wide_bar(last_bar: bool) -> None:
    frame, trades, curve = _simulate(low=88., high=112., leverage=3., last_bar=last_bar)
    assert {t["direction"]: t["size_units"] for t in trades} == {"long": 150., "short": 150.}
    assert all(point["equity"] == point["drawdown_equity"] == 10_000. for point in curve)
    metrics = bt.compute_metrics(trades, total_bars=len(frame), timeframe="4h", equity_curve=curve)
    assert metrics["max_drawdown_pct"] == 0.


@pytest.mark.parametrize("residual", ["long", "short"])
def test_partial_hedge_marks_the_residual_exposure(residual: str) -> None:
    frame, trades, _ = _simulate(low=88., high=108.)
    for trade in trades:
        if trade["direction"] != residual:
            trade["size_fraction_raw"] = .25
    curve = bt._build_equity_curve_from_trades(trades, frame, 10_000.)
    assert curve[3]["drawdown_equity"] == (9700. if residual == "long" else 9800.)


@pytest.mark.parametrize("low,high", [(94., 103.), (97., 106.)])
def test_stopped_leg_can_leave_a_real_loss_on_reversal(low: float, high: float) -> None:
    _, trades, curve = _simulate(low=low, high=high, stop=5.)
    assert sorted(t["exit_reason"] for t in trades) == ["signal", "stop_loss"]
    # 5% stop on half the capital, then 3% adverse move on the other half.
    assert curve[3]["drawdown_equity"] == 9600.
    assert curve[-1]["equity"] == 9750.


def test_opposite_take_profit_and_stop_at_one_level_release_together() -> None:
    _, trades, curve = _simulate(low=94., high=103., stop=5., target=5.)
    assert sorted(t["exit_reason"] for t in trades) == ["stop_loss", "take_profit"]
    assert curve[3]["drawdown_equity"] == curve[3]["equity"] == 10_000.


def test_take_profit_no_longer_offsets_the_rest_of_an_adverse_move() -> None:
    _, trades, curve = _simulate(low=98., high=112., target=5.)
    assert sorted(t["exit_reason"] for t in trades) == ["signal", "take_profit"]
    # The long gained $250 at its target and the open short lost up to $600.
    assert curve[3]["drawdown_equity"] == 9650.
    assert curve[-1]["equity"] == 10_250.


@pytest.mark.parametrize("signal_exit", [False, True])
def test_final_close_sees_last_wick_but_exit_at_open_does_not(signal_exit: bool) -> None:
    frame, trades, curve = _simulate(low=88., high=103., hedged=False, last_bar=True, signal_exit=signal_exit)
    assert len(trades) == 1 and trades[0]["exit_reason"] == "signal"
    assert bool(trades[0].get("open_at_end")) is not signal_exit
    assert curve[-1]["drawdown_equity"] == (10_000. if signal_exit else 8800.)
    assert curve[-1]["equity"] == 10_000.
    # Legacy reports share this "signal" label and lack an explicit opening flag.
    trades[0].pop("exit_at_open", None)
    assert bt._build_equity_curve_from_trades(trades, frame, 10_000.) == curve


@pytest.mark.parametrize("hours", [1, 4])
@pytest.mark.parametrize("side", [1, -1])
@pytest.mark.parametrize("coverage", ["complete", "partial", "disabled"])
def test_open_marks_charge_entry_and_elapsed_funding_once(hours: int, side: int, coverage: str) -> None:
    start = pd.Timestamp("2025-01-01 08:00", tz="UTC")
    step = pd.Timedelta(hours=hours)
    stamps = pd.date_range(start, periods=9, freq="1h")
    index = pd.date_range(start - 2 * step, stamps[-1], freq=step)
    # First four hours cost a long 1%. The next four pay it back. The
    # 20% print at the exit open must not affect either marks or fills.
    prints = pd.Series([.001, .002, .003, .004, -.001, -.002, -.003, -.004, .20], index=stamps)
    if coverage == "partial":
        prints = prints.drop(stamps[2])
    frame = align_funding(index, prints, pd.Timedelta(hours=1)).assign(
        open=100., high=100., low=100., close=100., volume=1.,
    )
    frame.loc[index[-1], ["open", "high", "low", "close"]] = 100. + side * 10.
    enter = pd.Series(False, index=index)
    enter.iloc[1] = True
    leave = pd.Series(False, index=index)
    leave.iloc[-2] = True
    none = pd.Series(False, index=index)
    signals = DirectionalSignals(enter, leave, none, none) if side > 0 else DirectionalSignals(none, none, enter, leave)
    direction = "long" if side > 0 else "short"
    timeframe = f"{hours}h"
    funding = bt._build_funding_context(frame, 2., timeframe) if coverage != "disabled" else None
    result = kernel.simulate(
        frame, signals, 1, 2., regimes=None, round_trip_drag=kernel.round_trip_drag(8., 2., 2.),
        trade_mode=f"{direction}_only", allowed_modes=(direction,),
        ec=normalize_execution_controls({"sizing_mode": "fixed", "fixed_size": 5000.}),
        initial_capital=10_000., funding=funding,
    )
    trades = result.closed_trades
    assert len(trades) == 1 and trades[0]["size_fraction_raw"] == .5
    if funding is not None:
        _, complete = bt._apply_funding_to_trades(trades, frame, 2., timeframe)
        assert complete == (coverage == "complete")
    curve = bt._build_equity_curve_from_trades(trades, frame, 10_000., timeframe=timeframe)
    # 50% sizing at 2x is one account notional. The $10 entry drag is
    # paid immediately. At exit the closing fill costs $11 or $9.
    first_cost = {"complete": 100., "partial": 70., "disabled": 0.}[coverage]
    rebate = 30. if coverage == "partial" else 0.
    assert curve[1]["equity"] == 10_000.
    assert curve[1 + 4 // hours]["equity"] == 9990. - side * first_cost
    assert curve[-2]["equity"] == 9990. + side * rebate
    assert curve[-1]["equity"] == 10_980. + side * (rebate - 1.)
    assert curve[-1]["equity"] == pytest.approx(10_000. + trades[0]["pnl_usd"])
    # Scoring drops the indicator prefix but the kernel's bar IDs still include it.
    assert bt._build_equity_curve_from_trades(trades, frame.iloc[2:], 10_000., timeframe=timeframe) == curve[2:]


def test_late_price_recovery_cannot_hide_cumulative_carry_drawdown() -> None:
    index = pd.date_range("2025-01-01", periods=38, freq="1D", tz="UTC")
    frame = pd.DataFrame(
        {"open": 100., "high": 100., "low": 100., "close": 100., "volume": 1., "funding_rate": .0004},
        index=index,
    )
    frame.loc[index[-1], ["open", "high", "low", "close"]] = 134.
    enter, leave, none = (pd.Series(False, index=index) for _ in range(3))
    enter.iloc[1] = leave.iloc[-2] = True
    result = kernel.simulate(
        frame, DirectionalSignals(enter, leave, none, none), 1, 1., regimes=None,
        round_trip_drag=0., trade_mode="long_only", allowed_modes=("long",),
        ec=normalize_execution_controls({"sizing_mode": "full", "stop_loss_pct": 50.}),
        initial_capital=10_000., funding=bt._build_funding_context(frame, 1., "1d"),
    )
    trades = result.closed_trades
    curve = bt._build_equity_curve_from_trades(trades, frame, 10_000., timeframe="1d")
    metrics = bt.compute_metrics(trades, total_bars=len(frame), timeframe="1d", equity_curve=curve)
    assert curve[-2]["equity"] == 6640.
    assert metrics["total_return_pct"] == .004
    assert metrics["max_drawdown_pct"] == .336
