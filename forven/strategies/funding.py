"""Causal funding features and holding costs for candles of any duration."""

import numpy as np
import pandas as pd


# At each open these contain *only* the interval that just ended. Keeping
# them on the frame preserves alignment across folds, workers and slicing
# without putting future funding prints in a strategy's signal inputs.
_CHARGE = "_funding_accrued_prior"
_HOURS = "_funding_covered_hours_prior"
_NS_PER_HOUR = pd.Timedelta(hours=1).value


def _ns(index: pd.DatetimeIndex) -> np.ndarray:
    return (index.as_unit("ns") if hasattr(index, "as_unit") else index).asi8


def align_funding(
    candles: pd.DatetimeIndex, prints: pd.Series, max_interval: pd.Timedelta,
) -> pd.DataFrame:
    """Align per-hour rates at the open and integrate observed time between opens."""
    prints = prints[~prints.index.duplicated(keep="last")].sort_index()
    prints = pd.to_numeric(prints, errors="coerce").where(lambda values: np.isfinite(values))
    times = prints.index
    # A faster settlement schedule expires sooner. An outage cannot
    # extend the last known rate to the next available print.
    cadence = times.to_series().diff().dt.round("h")
    cadence = cadence.where(cadence.between(pd.Timedelta(hours=1), max_interval)).ffill().fillna(max_interval)
    expiry = pd.Series(times, index=times) + cadence
    until = expiry.reindex(candles, method="ffill")
    # At publication time an expired rate is unknown even if a new print
    # turns out to arrive a few milliseconds after the candle opens.
    signal = prints.reindex(candles, method="ffill").where(candles < until)
    out = pd.DataFrame({"funding_rate": signal, _CHARGE: 0.0, _HOURS: 0.0}, index=candles)
    if len(candles) < 2 or prints.empty:
        return out

    opens, stamps = _ns(candles), _ns(times)
    # Split candles at every settlement. The rate in force at each
    # subinterval's start applies up to its expiry or the next boundary.
    grid = np.union1d(opens, stamps[(stamps > opens[0]) & (stamps < opens[-1])])
    pos = stamps.searchsorted(grid[:-1], side="right") - 1
    rates = prints.to_numpy(dtype=float, na_value=np.nan)[pos]
    ends = _ns(pd.DatetimeIndex(expiry))[pos]
    # Bridge millisecond settlement jitter only once the replacement
    # print has arrived, never an unobserved gap at the end of the span.
    late = (grid[1:] - ends > 0) & (grid[1:] - ends <= 1_000_000_000)
    ends = np.where(late & np.isin(grid[1:], stamps), grid[1:], ends)
    known = (pos >= 0) & np.isfinite(rates)
    duration = np.maximum(np.minimum(ends, grid[1:]) - grid[:-1], 0)
    duration = np.where(known, duration, 0)
    starts = grid.searchsorted(opens[:-1])
    out[_CHARGE] = np.r_[0.0, np.add.reduceat(np.where(known, rates, 0.0) * duration / _NS_PER_HOUR, starts)]
    out[_HOURS] = np.r_[0.0, np.add.reduceat(duration, starts) / _NS_PER_HOUR]
    return out


def _intervals(frame: pd.DataFrame, hours: float) -> tuple[np.ndarray, np.ndarray]:
    """Return observed charges and hours, indexed by interval start."""
    if _CHARGE not in frame and _HOURS not in frame and "funding_rate" in frame:
        # Older and caller-supplied frames carry only an hourly rate per bar.
        rates = pd.to_numeric(frame["funding_rate"], errors="coerce").to_numpy(dtype=float, na_value=np.nan)
        known = np.isfinite(rates)
        return np.where(known, rates * hours, 0.0), np.where(known, hours, 0.0)

    charges, observed = np.zeros(len(frame)), np.zeros(len(frame))
    if _CHARGE not in frame or _HOURS not in frame or len(frame) < 2:
        return charges, observed
    costs = frame[_CHARGE].to_numpy(dtype=float, na_value=np.nan)[1:]
    span = frame[_HOURS].to_numpy(dtype=float, na_value=np.nan)[1:]
    # A dropped candle or a broken accounting column cannot certify a
    # hold. Keep partial observations separate from actual zero rates.
    regular = np.diff(_ns(frame.index)) == round(hours * _NS_PER_HOUR)
    valid = regular & np.isfinite(costs) & (span > 0) & (span <= hours)
    charges[:-1] = np.where(valid, costs, 0.0)
    observed[:-1] = np.where(valid, span, 0.0)
    return charges, observed


def funding_intervals(frame: pd.DataFrame, hours: float) -> tuple[np.ndarray, np.ndarray]:
    """Unit-notional charges and coverage for each [open, next open) hold.

    Positive charges cost a long and credit a short. Sum the charges over
    [entry, exit) and require all corresponding coverage flags for a
    measured return. An unobserved subinterval always makes its bar incomplete.
    """
    charges, observed = _intervals(frame, hours)
    return charges, observed == hours


def funding_coverage_pct(frame: pd.DataFrame, hours: float) -> float:
    """Share of the scored holding time covered by finite funding rates."""
    _, observed = _intervals(frame, hours)
    if _CHARGE in frame or _HOURS in frame:
        # The final open is the last possible exit, not another held bar.
        observed = observed[:-1]
    if not len(observed):
        return 0.0
    if (observed == hours).all():
        return 100.0
    # Rounding a short outage to 100% would contradict the completeness flag.
    return min(99.99, round(float(observed.mean() / hours * 100.0), 2))
