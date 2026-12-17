"""Find missing settlements inside an existing Binance funding series.

Only the archive supplies rates and timestamps. Cadence estimates identify
which files to ask for, never the cost of a trade.
"""

from __future__ import annotations

from datetime import datetime

import numpy as np
import pandas as pd


def _index(frame: pd.DataFrame) -> pd.DatetimeIndex:
    times = pd.DatetimeIndex(pd.to_datetime(frame["timestamp"], utc=True))
    if times.hasnans or not times.is_unique or not times.is_monotonic_increasing:
        raise ValueError("Funding history needs unique, ordered settlement times.")
    return times


def _gaps(times: pd.DatetimeIndex) -> list[tuple[pd.Timestamp, pd.Timestamp, pd.Timedelta]]:
    # A switch from four-hour to eight-hour settlements is not an outage.
    # Look for a faster cadence on BOTH sides before flagging shorter gaps.
    spacing = times.to_series().diff().dt.round("h")
    ordinary = spacing.where(spacing.between(pd.Timedelta(hours=1), pd.Timedelta(hours=8)))
    cadence = pd.concat([ordinary.shift(), ordinary.shift(-1)], axis=1).fillna(pd.Timedelta(hours=8)).max(axis=1)
    return [(times[i - 1], times[i], cadence.iloc[i]) for i in np.flatnonzero(spacing > cadence)]


def funding_gap_months(frame: pd.DataFrame | None, now: datetime) -> list[tuple[int, int]]:
    """Closed UTC months with a suspected internal gap, excluding the live tail."""
    if frame is None or len(frame) < 2:
        return []
    months: set[tuple[int, int]] = set()
    for left, right, interval in _gaps(_index(frame)):
        # Include both sides of a month boundary when necessary. A missing
        # midnight belongs to the new month, even with millisecond jitter.
        if (right - left).round("h") < interval * 2:
            interval = pd.Timedelta(hours=1)
        first = left.round("h") + interval
        last = right.round("h") - interval
        year, month = first.year, first.month
        while (year, month) <= (last.year, last.month) and (year, month) < (now.year, now.month):
            months.add((year, month))
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return sorted(months)


def funding_gap_rows(
    local: pd.DataFrame, archive: pd.DataFrame, year: int, month: int,
) -> pd.DataFrame:
    """Accept only missing observations inside verified gaps, never corrections."""
    observed, published = _index(local), _index(archive)
    if (not len(published) or not ((published.year == year) & (published.month == month)).all()
            or not np.isfinite(archive["funding_rate"].to_numpy(dtype=float)).all()):
        raise ValueError("Invalid monthly funding observations.")
    # A slight timestamp discrepancy must never create a second settlement.
    if (abs(published - published.round("h")) > pd.Timedelta(seconds=1)).any():
        raise ValueError("Unexpected funding settlement time.")
    slots = published.round("h")
    local_slots = observed.round("h")
    if not slots.is_unique or not local_slots.is_unique:
        raise ValueError("Ambiguous funding settlement times.")
    matches = local_slots.get_indexer(slots)
    shared = matches >= 0
    if shared.any() and (
        (observed.take(matches[shared]) != published[shared]).any()
        or not np.array_equal(local["funding_rate"].to_numpy()[matches[shared]],
                              archive["funding_rate"].to_numpy()[shared])
    ):
        raise ValueError("Funding archive disagrees with existing settlements.")
    inside = np.zeros(len(published), dtype=bool)
    for left, right, _ in _gaps(observed):
        inside |= (published > left) & (published < right)
    return archive.loc[inside & ~shared, ["timestamp", "funding_rate"]].copy()
