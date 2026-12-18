"""Causal event studies for autonomous research, never an admission verdict.

The event, modifier and horizon grids are fixed in advance. A control is an
earlier, non-overlapping occurrence of the *same* event without the modifier,
on the same market and side in the same weekly trend direction. A positive
difference is a question for the developer to test, not a tradable return.
All inputs, including the replication slice, precede Gauntlet confirmation.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import fmean, median
from typing import Mapping, Sequence

import numpy as np
import pandas as pd

from forven.strategies.execution_costs import round_trip_drag, trade_drag
from forven.strategies.funding import funding_intervals

VERSION = 1  # Original six-bar assignments and unscreened research questions.
PANEL_VERSION = 2
BTC_REFERENCE = "BTC/USDT"
INTERVAL = "4h"
BAR = pd.Timedelta(hours=4)
HORIZON = 6
HORIZONS: tuple[int, ...] = (2, 6, 18, 42)
WARMUP = 90
_FUNDING_WINDOW = 180  # 30 days on 4h bars
PANEL_WARMUP = max(WARMUP, _FUNDING_WINDOW + 1)  # Includes the lag before the first signal.
_REL_WINDOW = 42  # 7 days on 4h bars
FIT = pd.Timedelta(days=540)
REPEAT = pd.Timedelta(days=180)
_CONTROL_AGE = pd.Timedelta(days=60)
_BLOCK = pd.Timedelta(days=30)
_MIN_MARKETS = 3

# Entries are determined at the close. The event study takes both sides at
# 1x and has no stops or intrabar decisions. Real candidates must use Forven's
# full execution kernel and the operator's allowed directions and risk limits.
EVENTS = {
    "range_break": "continuation after a close outside the preceding two-day range",
    "failed_break": "reversal after a two-day extreme is breached and the close returns inside the range",
    "pullback": "resumption of the weekly trend after a countertrend half-day and a turn back",
    "shock_reversal": "reversal after a two-sigma price shock followed by a narrower inside bar",
    "persistence": "continuation when five of the last six close changes first agree",
    "expansion": "follow-through on a wide bar that closes in the outer fifth of its range",
}
CONDITIONS = {
    "activity": "current volume exceeds its prior seven-day upper quartile",
    "compression": "the preceding day's typical bar range is below its prior seven-day median",
    "efficiency": "the preceding two-day move covers over half of its total price path",
}
TRIALS = len(EVENTS) * len(CONDITIONS)

# Opt-in extended alpha discovery signals (strictly causal, shifted >= 1 bar).
# Keep EVENTS / CONDITIONS / TRIALS fixed for original assignments.
EXTENDED_EVENTS: dict[str, str] = {
    "funding_extreme_unwind": (
        "reversal when prior funding rate exceeded its rolling 30-day 5th/95th "
        "percentile extreme and decelerated or flipped"
    ),
}
EXTENDED_CONDITIONS: dict[str, str] = {
    "crowded_funding": "prior absolute funding rate exceeds its rolling 30-day upper quartile",
    "btc_rel_strength": "prior 7-day asset return relative to BTC aligns with the signal side",
}
ALL_EVENTS: dict[str, str] = {**EVENTS, **EXTENDED_EVENTS}
ALL_CONDITIONS: dict[str, str] = {**CONDITIONS, **EXTENDED_CONDITIONS}
PANEL_TRIALS = len(ALL_EVENTS) * len(ALL_CONDITIONS) * len(HORIZONS)
PROBE_PAIRS = {f"{event}_{flag}": (event, flag) for event in ALL_EVENTS for flag in ALL_CONDITIONS}
EXTRA_FEEDS = {
    "crowded_funding": "funding_rate",
    "funding_extreme_unwind": "funding_rate",
    "btc_rel_strength": "btc_close",
}


def aligned_btc_close(reference: pd.DataFrame, index: pd.DatetimeIndex) -> pd.Series:
    """Use exact timestamps only. The caller has already applied the common selection cutoff."""
    from forven.symbols import normalize_symbol

    source = (reference.attrs.get("forven_candle_source") or {}).get("symbol")
    if (normalize_symbol(source).symbol != BTC_REFERENCE or reference.empty
            or not isinstance(reference.index, pd.DatetimeIndex) or reference.index.tz is None
            or not reference.index.is_unique or not reference.index.is_monotonic_increasing):
        raise ValueError("Missing or invalid local BTC reference.")
    return reference["close"].where(valid_ohlcv(reference)).reindex(index)


@dataclass(frozen=True, slots=True)
class Event:
    entered: pd.Timestamp
    side: int
    trend: int
    conditions: frozenset[str]
    net_bps: float
    stressed_bps: float
    unavailable: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Pair:
    entered: pd.Timestamp
    net_bps: float
    stressed_bps: float
    difference_bps: float


@dataclass(frozen=True, slots=True)
class Sample:
    entries: tuple[Event, ...]
    pairs: tuple[Pair, ...]
    missing_entries: int
    missing_controls: int


@dataclass(frozen=True, slots=True)
class Evidence:
    pairs: int
    entries: int
    markets: int
    supporting: tuple[str, ...]
    positive_blocks: int
    blocks: int
    difference_bps: float
    net_bps: float
    stressed_bps: float

    @property
    def score(self) -> float:
        return min(self.difference_bps, self.stressed_bps)

    def qualifies(self, *, min_blocks: int) -> bool:
        return (self.markets >= _MIN_MARKETS and 2 * len(self.supporting) > self.markets
                and self.blocks >= min_blocks and 2 * self.positive_blocks > self.blocks and self.score > 0)


@dataclass(frozen=True, slots=True)
class Probe:
    event: str
    condition: str
    fit: Evidence
    repeat: Evidence | None
    horizon: int = HORIZON
    trials: int = TRIALS

    @property
    def mechanism_id(self) -> str:
        return f"{self.event}_{self.condition}"

    @property
    def replicated_on(self) -> tuple[str, ...]:
        if self.repeat is None or not self.repeat.qualifies(min_blocks=3):
            return ()
        return tuple(m for m in self.fit.supporting if m in self.repeat.supporting)


def _validate_horizon(horizon: int) -> None:
    if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 1:
        raise ValueError("Invalid event study horizon")


def _is_btc_asset(asset: str | None) -> bool:
    if not asset:
        return False
    base = str(asset).strip().upper().split("/", 1)[0].split("-", 1)[0].split(":", 1)[0]
    return base == "BTC"


def _btc_relative_sign(bars: pd.DataFrame, *, asset: str | None = None) -> pd.Series:
    """Return signed prior 7d performance versus BTC, or NaN for missing evidence."""
    if "btc_close" not in bars.columns or _is_btc_asset(asset):
        return pd.Series(np.nan, index=bars.index)
    asset_prev = bars["close"].astype(float).shift(1)
    btc = bars["btc_close"].astype(float)
    btc_prev = btc.where(np.isfinite(btc) & (btc > 0)).shift(1)
    asset_ret = asset_prev / asset_prev.shift(_REL_WINDOW).replace(0.0, np.nan) - 1.0
    btc_ret = btc_prev / btc_prev.shift(_REL_WINDOW).replace(0.0, np.nan) - 1.0
    diff = asset_ret - btc_ret
    return np.sign(diff).where(np.isfinite(diff))


def feature_coverage(bars: pd.DataFrame, *, asset: str | None = None) -> dict[str, pd.Series]:
    """Missing inputs cannot stand in for a measured negative control."""
    funding = bars.get("funding_rate", pd.Series(np.nan, index=bars.index)).astype(float)
    known = np.isfinite(funding.shift(1)).rolling(_FUNDING_WINDOW).sum().eq(_FUNDING_WINDOW)
    btc = _btc_relative_sign(bars, asset=asset).notna()
    return {"funding_extreme_unwind": known, "crowded_funding": known, "btc_rel_strength": btc}


def signals(
    bars: pd.DataFrame,
    *,
    include_extended: bool = False,
    asset: str | None = None,
) -> tuple[dict[str, pd.Series], dict[str, pd.Series], pd.Series]:
    """Return signed events, conditions and prior trend without reading future bars."""
    close, high, low, volume = (bars[c] for c in ("close", "high", "low", "volume"))
    changes = close.diff()
    prior = close.shift(1)
    trend = np.sign(prior - prior.shift(42))
    upper, lower = high.shift().rolling(12).max(), low.shift().rolling(12).min()
    span = high - low
    inside = (high < high.shift()) & (low > low.shift())
    shock = changes.shift().abs() > 2 * changes.shift(2).rolling(42).std()
    break_up, break_down = high > upper, low < lower
    agreement = ((changes > 0).rolling(6).sum() >= 5).astype(int) - ((changes < 0).rolling(6).sum() >= 5).astype(int)
    location = (close - low) / span.replace(0, np.nan)
    large = span > 1.5 * span.shift().rolling(42).median()
    relative_range = span / close
    events = {
        "range_break": (close > upper).astype(int) - (close < lower).astype(int),
        "failed_break": ((break_down.astype(int) - break_up.astype(int))
                         * close.between(lower, upper, inclusive="neither")),
        "pullback": trend * ((prior - prior.shift(3)) * trend < 0) * (changes * trend > 0),
        "shock_reversal": -np.sign(changes.shift()) * shock * inside,
        "persistence": agreement * (agreement.shift() == 0),
        "expansion": large * ((location > .8).astype(int) - (location < .2).astype(int)),
    }
    modifiers = {
        "activity": volume > volume.shift().rolling(42).quantile(.75),
        "compression": relative_range.shift().rolling(6).median() < relative_range.shift(7).rolling(42).median(),
        "efficiency": (prior - prior.shift(12)).abs() > .5 * changes.abs().shift().rolling(12).sum(),
    }
    if include_extended:
        if "funding_rate" in bars.columns:
            fr_prev = bars["funding_rate"].astype(float).shift(1)
            fr_prev2 = bars["funding_rate"].astype(float).shift(2)
            fr_hist = fr_prev.rolling(_FUNDING_WINDOW)
            q95 = fr_hist.quantile(0.95)
            q05 = fr_hist.quantile(0.05)
            short_unwind = ((fr_prev > q95) & (fr_prev < fr_prev2)) | ((fr_prev2 > q95) & (fr_prev <= 0.0))
            long_unwind = ((fr_prev < q05) & (fr_prev > fr_prev2)) | ((fr_prev2 < q05) & (fr_prev >= 0.0))
            events["funding_extreme_unwind"] = (
                long_unwind.fillna(False).astype(int) - short_unwind.fillna(False).astype(int)
            )
            abs_fr_prev = fr_prev.abs()
            modifiers["crowded_funding"] = (
                abs_fr_prev > abs_fr_prev.rolling(_FUNDING_WINDOW).quantile(0.75)
            ).fillna(False).astype(bool)
        else:
            events["funding_extreme_unwind"] = pd.Series(0, index=bars.index, dtype=int)
            modifiers["crowded_funding"] = pd.Series(False, index=bars.index, dtype=bool)
        # Signed, so shorts can require relative weakness during replay.
        modifiers["btc_rel_strength"] = _btc_relative_sign(bars, asset=asset).fillna(0).astype(int)
    return events, modifiers, trend


def valid_ohlcv(bars: pd.DataFrame) -> pd.Series:
    """Only candles with plausible prices, fills and volume can support a study."""
    prices = bars[["open", "high", "low", "close", "volume"]].astype(float)
    return (
        np.isfinite(prices).all(axis=1) & (prices.low > 0) & (prices.volume >= 0)
        & (prices.low <= prices[["open", "close"]].min(axis=1))
        & (prices.high >= prices[["open", "close"]].max(axis=1))
    )


def event_book(
    frame: pd.DataFrame, *, start: pd.Timestamp, end: pd.Timestamp,
    fee_bps: float, slippage_bps: float,
    horizon: int = HORIZON,
    include_extended: bool = False,
    asset: str | None = None,
) -> dict[str, list[Event]]:
    """Price all potential signals whose complete holding period lies in [start, end).

    A missing fill or funding print yields an unmeasured trigger. The
    conditional strategy still occupied that interval. Never let missing
    evidence free it to take a subsequent signal.
    """
    _validate_horizon(horizon)
    if (not all(math.isfinite(v) and 0 <= v < 5000 for v in (fee_bps, slippage_bps))
            or start >= end or start.tz is None or end.tz is None):
        raise ValueError("Invalid event study settings")
    names = ["open", "high", "low", "close", "volume", "funding_rate"]
    if include_extended and "btc_close" in frame.columns:
        names.append("btc_close")
    history = PANEL_WARMUP if include_extended else WARMUP
    index = pd.date_range(start - history * BAR, end, freq=BAR, inclusive="left")
    bars = frame.loc[:, names].reindex(index).astype(float)
    if bars.index.tz is None or frame.index.tz is None or not frame.index.is_monotonic_increasing:
        raise ValueError("Expected chronological, timezone-aware candles")
    valid = valid_ohlcv(bars)
    # Missing bars break both feature history and subsequent positions. Do
    # not concatenate across an outage or fill missing funding with zero.
    complete = (valid.rolling(WARMUP).sum() == WARMUP).to_numpy()
    observed = valid.to_numpy()
    signals_by_name, flags, trends = signals(bars, include_extended=include_extended, asset=asset)
    modifiers = {label: flag.to_numpy() for label, flag in flags.items()}
    coverage = feature_coverage(bars, asset=asset) if include_extended else {}
    coverage_arrays = {label: known.to_numpy() for label, known in coverage.items()}
    prices = bars.open.to_numpy()
    # A position can span several funding changes inside a single candle.
    # Input signals see only information known at the decision time.
    charges, covered = funding_intervals(frame.reindex(index), BAR / pd.Timedelta(hours=1))
    cost = round_trip_drag(fee_bps, slippage_bps, 1.)
    trend = trends.to_numpy()
    book: dict[str, list[Event]] = {}
    for name, values in signals_by_name.items():
        subset = book[name] = []
        sides = values.to_numpy()
        for i in np.flatnonzero(complete & np.isfinite(sides) & (sides != 0)):
            enter = i + 1
            exit_at = enter + horizon
            if enter < history or exit_at >= len(bars):
                continue
            side = int(sides[i])
            net = stress = math.nan
            if observed[enter:exit_at + 1].all() and covered[enter:exit_at].all():
                charge = side * float(charges[enter:exit_at].sum())
                entry, exit_price = prices[enter], prices[exit_at]
                drag = trade_drag(cost, entry, exit_price)
                net = side * (exit_price - entry) / entry - drag - charge
                stress = net - drag
                if not math.isfinite(net) or not math.isfinite(stress):
                    raise ValueError("Invalid event return")
            active_conditions = frozenset(
                key for key, mask in modifiers.items()
                if (mask[i] == side if key == "btc_rel_strength" else bool(mask[i]))
            )
            unavailable = frozenset(key for key, known in coverage_arrays.items() if not known[i])
            subset.append(Event(index[enter], side, int(trend[i]), active_conditions,
                                1e4 * net, 1e4 * stress, unavailable))
    return book


def conditional_sample(events: Sequence[Event], condition: str, *, horizon: int = HORIZON) -> Sample:
    """Reserve actual positions first. A hypothetical control cannot block a trade.

    Controls must lie entirely in a flat period. Pair with the nearest prior
    control at most once, without looking at its outcome. The paired sample is
    only a diagnostic, never the population used to measure profitability.
    """
    _validate_horizon(horizon)
    pending: dict[tuple[int, int], list[Event]] = {}
    entries: list[Event] = []
    pairs: list[Pair] = []
    missing = missing_controls = 0
    flat_at = None
    control = None
    hold = horizon * BAR
    for event in events:
        if flat_at is not None and event.entered < flat_at:
            continue
        if condition in event.unavailable:
            # Unknown modifier means we cannot establish which positions were occupied.
            missing += 1
            continue
        if control is not None and control.entered + hold <= event.entered:
            pending.setdefault((control.side, control.trend), []).append(control)
            control = None
        if condition not in event.conditions:
            if control is None:
                control = event
            continue
        flat_at = event.entered + hold
        control = None  # An unfinished control overlaps this entry.
        eligible = pending.get((event.side, event.trend))
        match = eligible.pop() if eligible else None
        if not math.isfinite(event.net_bps):
            missing += 1
            continue
        entries.append(event)
        if match and event.entered - match.entered <= _CONTROL_AGE:
            if math.isfinite(match.net_bps):
                pairs.append(Pair(event.entered, event.net_bps, event.stressed_bps, event.net_bps - match.net_bps))
            else:
                missing_controls += 1
    return Sample(tuple(entries), tuple(pairs), missing, missing_controls)


def summarize(
    books: Mapping[str, dict[str, list[Event]]], event: str, condition: str,
    *, start: pd.Timestamp, minimum_pairs: int, horizon: int = HORIZON,
) -> Evidence | None:
    """Weight each eligible market once, even during a market-wide cluster of trades."""
    effects: list[float] = []
    net: list[float] = []
    stress: list[float] = []
    support = []
    blocks: dict[int, list[float]] = {}
    total = entries = 0
    for symbol in sorted(books):
        events = books[symbol].get(event, ())
        sample = conditional_sample(events, condition, horizon=horizon)
        pairs = sample.pairs
        if sample.missing_entries or sample.missing_controls or len(pairs) < minimum_pairs:
            continue
        total += len(pairs)
        # All signals incur P&L. Matching identifies the treatment effect
        # diagnostic only. It must never select which trades we count.
        taken = sample.entries
        entries += len(taken)
        effects.append(fmean(pair.difference_bps for pair in pairs))
        net.append(fmean(item.net_bps for item in taken))
        stress.append(fmean(item.stressed_bps for item in taken))
        if effects[-1] > 0 and stress[-1] > 0:
            support.append(symbol)
        by_block: dict[int, list[float]] = {}
        for pair in pairs:
            by_block.setdefault((pair.entered - start) // _BLOCK, []).append(pair.difference_bps)
        for block, values in by_block.items():
            blocks.setdefault(block, []).append(fmean(values))
    if not effects:
        return None
    return Evidence(total, entries, len(effects), tuple(support), sum(median(v) > 0 for v in blocks.values()),
                    len(blocks), median(effects), median(net), median(stress))


def study(
    frames: Mapping[str, pd.DataFrame], *, end: pd.Timestamp, fee_bps: float, slippage_bps: float,
    horizons: Sequence[int] = (HORIZON,),
    include_extended: bool = False,
) -> list[Probe]:
    """Freeze one modifier and horizon per event on the fit period, then try it once on later selection data.

    Returns one row per event with sufficient matches. Unsuccessful comparisons
    stay visible. The study never reads the independent confirmation dates.
    Multiple-testing ``trials`` on each returned :class:`Probe` scales with
    ``len(events) * len(conditions) * len(horizons)``.
    """
    resolved_horizons = tuple(horizons)
    if not resolved_horizons:
        raise ValueError("Invalid event study horizons")
    for h in resolved_horizons:
        _validate_horizon(h)
    if len(set(resolved_horizons)) != len(resolved_horizons):
        raise ValueError("Duplicate event study horizons")

    event_map = ALL_EVENTS if include_extended else EVENTS
    condition_map = ALL_CONDITIONS if include_extended else CONDITIONS
    total_trials = len(event_map) * len(condition_map) * len(resolved_horizons)

    boundary = end - REPEAT
    start = boundary - FIT

    def books(left: pd.Timestamp, right: pd.Timestamp, horizon: int) -> dict[str, dict[str, list[Event]]]:
        return {
            symbol: event_book(
                frame, start=left, end=right, fee_bps=fee_bps, slippage_bps=slippage_bps,
                horizon=horizon, include_extended=include_extended, asset=symbol,
            )
            for symbol, frame in frames.items()
        }

    first_by_horizon = {h: books(start, boundary, h) for h in resolved_horizons}
    locked: list[tuple[str, str, int, Evidence]] = []
    for event in event_map:
        candidates: dict[tuple[str, int], Evidence] = {}
        for condition in condition_map:
            for h in resolved_horizons:
                measure = summarize(
                    first_by_horizon[h], event, condition, start=start, minimum_pairs=6, horizon=h,
                )
                if measure is not None:
                    candidates[(condition, h)] = measure
        if candidates:
            # Prefer an eligible study, then its weaker economic result.
            # Dictionary order breaks ties independently of replication data.
            chosen_condition, chosen_horizon = max(
                candidates, key=lambda k: (candidates[k].qualifies(min_blocks=6), candidates[k].score),
            )
            locked.append((event, chosen_condition, chosen_horizon, candidates[(chosen_condition, chosen_horizon)]))

    needed_later = {h for _, _, h, m in locked if m.qualifies(min_blocks=6)}
    later_by_horizon = {h: books(boundary, end, h) for h in needed_later}
    results: list[Probe] = []
    for event, condition, h, fit in locked:
        repeat = (
            summarize(later_by_horizon[h], event, condition, start=boundary, minimum_pairs=2, horizon=h)
            if fit.qualifies(min_blocks=6) else None
        )
        results.append(Probe(event, condition, fit, repeat, horizon=h, trials=total_trials))
    return results
