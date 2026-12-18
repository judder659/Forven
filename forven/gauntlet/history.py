"""Budget the Gauntlet's research history before observing any candidate returns."""

from __future__ import annotations

import importlib
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from forven.gauntlet.limits import minimum_fold_trades
from forven.paper_pool import timeframe_minutes
from forven.transition_evidence import evidence_timestamp
from forven.validation_gaps import DEFAULT_PURGE_GAP

# Expected confirmation trades over the gate's floor: 1.5x keeps a
# Poisson shortfall near 1% at a 30-trade floor.
_BASELINE_HEADROOM = 1.5
_MAX_VALIDATION_BARS = 50_000


def _bar(timeframe: str) -> timedelta:
    minutes = timeframe_minutes(timeframe)
    if not minutes or not math.isfinite(minutes) or minutes < 1:
        raise ValueError("A positive bar interval is required")
    return timedelta(minutes=minutes)


@dataclass(frozen=True)
class ResearchCalendar:
    """A single UTC boundary for every interval in a workflow.

    Dates stored on candles are opens. The last screen bar must *close* by
    the boundary. Later cadence estimates can shorten the reserved period
    but can never move confirmation back over a bar used to pick the rule.
    """

    validation_not_before: datetime
    end_exclusive: datetime
    optimization_days: int
    sweep_days: int

    def as_dict(self) -> dict[str, str | int]:
        return {
            "validation_not_before": self.validation_not_before.isoformat(),
            "end_exclusive": self.end_exclusive.isoformat(),
            "optimization_days": self.optimization_days,
            "sweep_days": self.sweep_days,
        }

    @classmethod
    def from_dict(cls, value: object) -> ResearchCalendar:
        if not isinstance(value, dict):
            raise ValueError("The screen has no dated research calendar")
        start = evidence_timestamp(value.get("validation_not_before"))
        end = evidence_timestamp(value.get("end_exclusive"))
        days, sweep = value.get("optimization_days"), value.get("sweep_days")
        if (not start or not end or start >= end or type(days) is not int or days < 1
                or type(sweep) is not int or sweep < 1):
            raise ValueError("The screen has an invalid research calendar")
        return cls(start, end, days, sweep)

    def screen_window(self, timeframe: str, days: int) -> dict[str, str]:
        return {
            "start": (self.validation_not_before - timedelta(days=days)).isoformat(),
            "end": (self.validation_not_before - _bar(timeframe)).isoformat(),
        }

    def contains_screen(self, timeframe: str, end: object) -> bool:
        last = evidence_timestamp(end)
        return last is not None and last + _bar(timeframe) <= self.validation_not_before

    def permits_confirmation(self, config: dict, timeframe: str, cutoff: object) -> bool:
        """Check persisted dates again before a workflow can use or repeat the comparison."""
        from forven.gauntlet.limits import valid_optimization_windows

        if not valid_optimization_windows(config):
            return False
        if evidence_timestamp(config.get("validation_not_before")) != self.validation_not_before:
            return False
        # A stored count cannot be larger than the number of bar openings
        # that actually fit. Gaps may reduce the count, never increase it.
        bar = _bar(timeframe)
        for key in ("selection_window", "grid_window", "optimizer_validation_window", "validation_window"):
            window = config[key]
            first = evidence_timestamp(window["start"])
            last = evidence_timestamp(window["end"])
            if first is None or last is None or (last - first) // bar + 1 < window["bars"]:
                return False
        gap = config.get("selection_purge_bars", 0)
        if type(gap) is not int or gap < 0:
            return False
        for left, right, excluded in (
            ("grid_window", "optimizer_validation_window", 0), ("selection_window", "validation_window", gap),
        ):
            if (evidence_timestamp(config[right]["start"]) - evidence_timestamp(config[left]["end"])) // bar <= excluded:
                return False
        end = evidence_timestamp(config["validation_window"]["end"])
        seal = evidence_timestamp(cutoff)
        return bool(end and end + _bar(timeframe) <= self.end_exclusive
                    and (cutoff is None or (seal and end + _bar(timeframe) <= seal)))

    def optimizer_window(self, history: dict[str, Any]) -> dict[str, str]:
        step = _bar(history["timeframe"])
        if (history["minimum_validation_bars"] > _MAX_VALIDATION_BARS
                or history["minimum_validation_bars"] * step > self.end_exclusive - self.validation_not_before):
            raise ValueError("Insufficient independent validation history")
        bars = history["selection_bars"] + history.get("selection_purge_bars", 0) + history["minimum_validation_bars"]
        return {
            "start": (self.end_exclusive - bars * step).isoformat(),
            "end": (self.end_exclusive - step).isoformat(),
            "validation_not_before": self.validation_not_before.isoformat(),
        }


def plan_research_calendar(
    *, created_at: str, cutoff: object, first_bar: object, timeframe: str, settings: dict[str, Any],
    screen_days: int, optimization_days: int, sweep_days: int,
) -> ResearchCalendar:
    """Reserve recent dates using only settings and the start of local history.

    Size the reserve for the configured admission sample at the screen floor.
    Reserve at most one configured optimization horizon for extra cadence
    headroom. Never spend several additional years on a hypothetical slow
    candidate before its first trade rate is known.
    """
    created = evidence_timestamp(created_at)
    seal = evidence_timestamp(cutoff)
    if created is None or (cutoff is not None and seal is None):
        raise ValueError("Cannot determine the end of the permitted research history")
    end = min(created, seal) if seal else created
    end = end.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    quick = settings.get("quick_screen") or {}
    min_trades = max(1, int(quick.get("min_trades") or 20))
    rate = min_trades / screen_days
    target = _history_budget(timeframe, optimization_days, settings, rate, "screen_floor", dated=True)
    step = _bar(timeframe)
    day = timedelta(days=1)
    first = evidence_timestamp(first_bar)
    gate = settings.get("gauntlet") or {}
    required_trades = max(
        int(gate.get("min_trades") or 20), int(gate.get("wfa_min_oos_trades") or 20),
        int(gate.get("wfa_min_folds") or 2) * target["minimum_trades_per_fold"],
    )
    reserve_days = max(optimization_days, math.ceil(required_trades / rate))
    reserve = min(target["minimum_validation_bars"], reserve_days * day // step, _MAX_VALIDATION_BARS)
    if first is not None:
        training = max(screen_days * day, (target["selection_bars"] + target["selection_purge_bars"]) * step)
        reserve = min(reserve, (end - first - training) // step)
    days = math.ceil(max(target["structural_minimum_bars"], reserve) * step / day)
    return ResearchCalendar(end - days * day, end, optimization_days, sweep_days)


def optimization_history_requirements(
    strategy_id: str, timeframe: str, duration_days: int, settings: dict[str, Any],
    *, calendar: ResearchCalendar | None = None, screen_metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    wfa_window = importlib.import_module("forven.wfa_window")

    if calendar:
        # A more recent manual test can see the confirmation period. It
        # must not determine the length of the independent sample either.
        rate = wfa_window._rate_from_metrics(screen_metrics or {})
        source = "workflow_screen" if rate is not None else "none"
        duration_days = calendar.optimization_days
    else:
        rate, source = wfa_window.measured_trade_rate(strategy_id, timeframe)
    budget = _history_budget(timeframe, duration_days, settings, rate, source, dated=calendar is not None)
    if calendar:
        step = _bar(timeframe)
        reserved = (calendar.end_exclusive - calendar.validation_not_before) // step
        requested = budget["minimum_validation_bars"]
        available = min(reserved, _MAX_VALIDATION_BARS)
        budget.update(requested_validation_bars=requested, reserved_bars=reserved)
        # Keep the original structural floors and compute limit. Only the
        # extra cadence headroom may be capped. Actual trade counts, per-fold
        # evidence and every admission threshold are still enforced later.
        if available < budget["structural_minimum_bars"]:
            budget["insufficient_reserve"] = True
        elif requested > available and not budget["exceeds_validation_capacity"]:
            budget["minimum_validation_bars"] = available
            bars = budget["selection_bars"] + budget["selection_purge_bars"] + available
            budget["duration_days"] = math.ceil(bars * step / timedelta(days=1))
    return budget


def _history_budget(
    timeframe: str, duration_days: int, settings: dict[str, Any], rate: float | None, source: str,
    *, dated: bool = False,
) -> dict[str, Any]:
    wf = settings.get("walk_forward") or {}
    robustness = settings.get("robustness_thresholds") or {}
    gauntlet = settings.get("gauntlet") or {}
    folds = max(2, int(wf.get("n_folds") or 5))
    train_ratio = float(wf.get("in_sample_pct") or 0.7)
    if not 0 < train_ratio < 1:
        raise ValueError("Walk-forward training fraction must be between zero and one")
    min_trades = minimum_fold_trades(robustness)
    # The paper gate rejects a Monte Carlo baseline below gauntlet.min_trades
    # (policy default 20).
    baseline_trades = max(1, int(gauntlet.get("min_trades") or 20))
    minutes = _bar(timeframe) / timedelta(minutes=1)
    # Keep the existing selection budget. Extra history belongs to the holdout;
    # it must not make every optimization trial proportionally more expensive.
    purge_bars = max(0, int(wf.get("purge_gap", DEFAULT_PURGE_GAP)))
    selection_bars = max(420, math.ceil(duration_days * 0.70 * 1440 / minutes))
    validation_bars = max(420, math.ceil(duration_days * 0.30 * 1440 / minutes))
    # For dated walk-forward, the selection prefix supplies all 210 warm-up
    # and 20 training bars. Only the evaluation bars belong in the OOS
    # budget. An undated legacy split must still fund its training slices.
    fold_bars = 20 if dated else math.ceil(230 / train_ratio)
    validation_bars = max(validation_bars, folds * fold_bars)
    structural_minimum = validation_bars
    if rate is not None and math.isfinite(rate) and rate > 0:
        # Match the existing WFA recommender's target: twice the minimum trades,
        # at least ten per fold. Cadence can change after optimization. The
        # gauntlet walk-forward scores the whole holdout as OOS folds (the
        # selection window is its in-sample prefix), so the holdout only has to
        # hold the OOS trades themselves, not a 1 / (1 - train_ratio) multiple.
        required_days = (max(2 * min_trades, 10) * folds) / rate
        # The confirmation backtest scores the whole holdout, and Monte Carlo
        # and the regime split run on its trades. Size the holdout for the
        # gate's baseline floor, with headroom for cadence drift, or a
        # strategy clears every test and then fails the gate on its trade
        # count (S11879-S11881, 2026-10-03).
        baseline_days = baseline_trades * _BASELINE_HEADROOM / rate
        required_days = max(required_days, baseline_days)
        validation_bars = max(validation_bars, math.ceil(required_days * 1440 / minutes))
    return {
        "version": 1, "timeframe": timeframe,
        "minimum_validation_bars": validation_bars,
        "selection_bars": selection_bars,
        "selection_purge_bars": purge_bars,
        "duration_days": math.ceil((selection_bars + purge_bars + validation_bars) * minutes / 1440),
        "measured_trades_per_day": rate if rate is not None and math.isfinite(rate) else None,
        "trade_rate_source": source, "n_folds": folds, "train_ratio": train_ratio,
        "minimum_trades_per_fold": min_trades,
        "structural_minimum_bars": structural_minimum,
        "exceeds_validation_capacity": validation_bars > _MAX_VALIDATION_BARS,
    }
