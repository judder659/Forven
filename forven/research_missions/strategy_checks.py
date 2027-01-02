"""Predeclared, selection-only measurements. Never open a second backtest here."""

from __future__ import annotations

from datetime import date
import math

import pandas as pd

from forven.creation_declaration import is_marked_open
from forven.research_missions.experiment_inputs import ExperimentBlocked, STEP
from forven.strategies.base import DirectionalSignals
from forven.strategies.builtin.rule_engine import RuleEngineStrategy
from forven.strategies.execution_contract import EXECUTION_WARMUP

SIGNALS = ("long_entries", "short_entries", "long_exits", "short_exits")
PREFIXES = (50, 70, 90)
INITIAL_CAPITAL = 10_000.0


def trade_dates(result: dict, plan: dict) -> None:
    """Verify the actual fills in each partition, even when summary dates look correct."""
    invalid = ExperimentBlocked("inputs_changed", "A trade falls outside its declared bars or selection partition.")
    for key, start, end in (
        ("is_trades", pd.Timestamp(plan["start"]), pd.Timestamp(plan["later_start"]) - STEP),
        ("trades", pd.Timestamp(plan["later_start"]), pd.Timestamp(plan["end"])),
    ):
        for trade in result[key]:
            try:
                entry, exit_time = (pd.Timestamp(trade[k]).tz_convert("UTC") for k in ("entry_time", "exit_time"))
                if (not start <= entry <= exit_time <= end or (is_marked_open(trade) and exit_time != end)
                        or (entry - start) % STEP or (exit_time - start) % STEP):
                    raise invalid
            except (KeyError, ValueError, TypeError, OverflowError) as exc:
                raise invalid from exc


def check_weeks(facts: dict, plan: dict, *, marked_open: int = 0) -> None:
    """The first Monday may precede the split, but that week must intersect the later sample."""
    start = pd.Timestamp(plan["later_start"])
    first = (start - pd.Timedelta(days=start.weekday())).date()
    last = pd.Timestamp(plan["end"]).date()
    if any(not first <= date.fromisoformat(week) <= last for week in facts["exit_week_pp"]):
        raise ExperimentBlocked("inputs_changed", "A weekly return falls outside the later selection sample.")
    final_week = last - pd.Timedelta(days=last.weekday())
    if marked_open and final_week.isoformat() not in facts["exit_week_pp"]:
        raise ExperimentBlocked("inputs_changed", "The final week of open positions is missing from net return.")


def check_window(receipt: dict, plan: dict) -> None:
    """Reject impossible timestamps before resuming or reporting a comparison."""
    facts = receipt["facts"]
    if facts["first_affected_bar"] is not None:
        bar = pd.Timestamp(facts["first_affected_bar"])
        start = pd.to_datetime(plan["start"], utc=True) - plan.get("warmup", 0) * STEP
        if not start <= bar <= pd.to_datetime(plan["end"], utc=True) or (bar - start) % STEP:
            raise ExperimentBlocked("inputs_changed", "The timing mismatch falls outside the declared input bars.")
    if receipt["scenario"] == "normal":
        check_weeks(facts, plan, marked_open=receipt["later"]["marked_open"])


def _decisions(frame: pd.DataFrame, params: dict) -> dict[str, pd.Series]:
    """Reconstruct only the two declared rules independently of the indicator and rule engine."""
    close = frame["close"].astype(float)
    prior = close.shift(1)
    path = prior.diff().abs().rolling(12).sum()
    eligible = prior.diff(12).abs() <= .5 * path
    if any(term["left"] == "probe_activity" for term in params["spec"]["entry_long"]["conditions"]):
        volume = frame["volume"].astype(float)
        eligible &= volume > volume.shift(1).rolling(42).quantile(.75)
    trend, pullback, turn = prior.diff(42), prior.diff(3), close.diff()
    return {
        "long_entries": eligible & (trend > 0) & (pullback < 0) & (turn > 0),
        "short_entries": eligible & (trend < 0) & (pullback > 0) & (turn < 0),
        "long_exits": pd.Series(False, index=frame.index),
        "short_exits": pd.Series(False, index=frame.index),
    }


def _scored_changes(
    frame: pd.DataFrame, params: dict, signals: DirectionalSignals, trades: list[dict], warmup: int,
) -> list[pd.Timestamp]:
    """Check every scored decision and each observed next-open fill in a single padded slice."""
    expected = _decisions(frame, params)
    changes = []
    for name, series in expected.items():
        actual = getattr(signals, name)
        if not actual.index.equals(frame.index):
            raise ExperimentBlocked("timing", "The signal series did not retain its input dates.")
        different = actual.iloc[warmup:].ne(series.iloc[warmup:]).fillna(True).to_numpy().nonzero()[0]
        if len(different):
            changes.append(frame.index[warmup + different[0]])
    for trade in trades:
        entry = pd.Timestamp(trade["entry_time"])
        bar = frame.index.get_loc(entry)
        side = trade["direction"]
        if (bar <= warmup or side not in ("long", "short") or not expected[f"{side}_entries"].iat[bar - 1]
                or trade["entry_bar"] != bar or trade["entry_price"] != frame["open"].iat[bar]):
            changes.append(entry)
    return changes


def timing(candles: pd.DataFrame, params: dict, *, result: dict | None = None, plan: dict | None = None) -> dict:
    """Check causal decisions in each engine slice plus three prefix and per-bar comparisons."""
    if (result is None) != (plan is None):
        raise ExperimentBlocked("timing", "Entry checks require both the scored ledgers and the frozen plan.")
    strategy = RuleEngineStrategy("entry-filter-preview", params=params)
    full = strategy.generate_signals(candles)
    changes = _scored_changes(candles, params, full, [], EXECUTION_WARMUP)
    if result is not None and plan is not None:
        split = candles.index.get_loc(pd.Timestamp(plan["later_start"]))
        warmup = plan["warmup"]
        for frame, trades in (
            (candles.iloc[:split], result["is_trades"]),
            (candles.iloc[split - warmup:], result["trades"]),
        ):
            changes.extend(_scored_changes(frame, params, strategy.generate_signals(frame), trades, warmup))
    for pct in PREFIXES:
        stop = len(candles) * pct // 100
        prefix = candles.iloc[:stop]
        before = strategy.generate_signals(prefix)
        for name in SIGNALS:
            vector, partial = getattr(full, name).iloc[:stop], getattr(before, name)
            if not vector.index.equals(partial.index):
                raise ExperimentBlocked("timing", "The signal series did not retain its input dates.")
            diff = (vector != partial).to_numpy().nonzero()[0]
            if len(diff):
                changes.append(candles.index[diff[0]])
        last = strategy.generate_signal(prefix)
        expected = next((name for name in SIGNALS if getattr(before, name).iloc[-1]), None)
        actual = None
        if last.entry_signal or last.exit_signal:
            actual = f"{last.direction}_{'entries' if last.entry_signal else 'exits'}"
        if actual != expected:
            changes.append(candles.index[stop - 1])
    return {"prefixes": list(PREFIXES), "first_affected_bar": min(changes).isoformat() if changes else None}


def observe(
    candles: pd.DataFrame, params: dict, result: dict, plan: dict, *,
    normal: bool, fill_mismatch: pd.Timestamp | None,
) -> dict:
    """Group net P&L by UTC exit week, including terminal marks in the last week."""
    facts = timing(candles, params, result=result, plan=plan)
    first = facts["first_affected_bar"]
    if fill_mismatch is not None and (first is None or fill_mismatch < pd.Timestamp(first)):
        facts["first_affected_bar"] = fill_mismatch.isoformat()
    if not normal:
        return facts
    weeks: dict[str, float] = {}
    for trade in result["trades"]:
        stamp = pd.Timestamp(trade["exit_time"]).tz_convert("UTC")
        if stamp not in candles.index or not math.isfinite(trade["pnl_usd"]):
            raise ExperimentBlocked("inputs_changed", "A return could not be attributed to the selection window.")
        week = (stamp - pd.Timedelta(days=stamp.weekday())).date().isoformat()
        weeks[week] = weeks.get(week, 0.0) + trade["pnl_usd"] * 100 / plan["initial_capital"]
    return {**facts, "exit_week_pp": {k: round(v, 9) for k, v in weeks.items()}}


def validate(facts: dict, later: dict, *, normal: bool = True) -> dict:
    invalid = ExperimentBlocked("inputs_changed", "The timing or weekly measurements cannot be verified.")
    keys = {"prefixes", "first_affected_bar"}
    if normal:
        keys.add("exit_week_pp")
    if not isinstance(facts, dict) or set(facts) != keys or facts["prefixes"] != list(PREFIXES):
        raise invalid
    first = facts["first_affected_bar"]
    try:
        if first is not None and (not isinstance(first, str) or pd.Timestamp(first).tz_convert("UTC").isoformat() != first):
            raise invalid
        if not normal:
            return facts
        weeks = facts["exit_week_pp"]
        # All positions still open at the boundary contribute to the same final week.
        max_weeks = later["trades"] + bool(later.get("marked_open"))
        if (not isinstance(weeks, dict) or len(weeks) > max_weeks or bool(weeks) != bool(max_weeks)
                or any(date.fromisoformat(k).weekday() != 0 or date.fromisoformat(k).isoformat() != k
                       or type(v) not in (int, float) or not math.isfinite(v) for k, v in weeks.items())):
            raise invalid
        # The engine first rounds equity to cents, then rounds the return
        # fraction to five places. Each exit week is rounded to nine in pp.
        tolerance_pp = 100 * (0.005 / INITIAL_CAPITAL + 0.000005) + len(weeks) * 0.5e-9 + 1e-12
        if weeks and not math.isclose(math.fsum(weeks.values()), later["net_pct"],
                                      rel_tol=0, abs_tol=tolerance_pp):
            raise invalid
    except (ValueError, TypeError, OverflowError) as exc:
        raise invalid from exc
    return facts
