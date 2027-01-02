"""A valid manifest and a favorable return cannot establish causal entry timing."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from forven.research_missions import declarations, diagnostics, experiment_inputs as inputs, experiments, strategy_checks
from forven.strategies import backtest
from forven.strategies.base import DirectionalSignals
from forven.strategies.builtin.rule_engine import RuleEngineStrategy
from tests.test_research_mission_experiments import REQUEST


@pytest.fixture
def declared(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
    monkeypatch.setattr("forven.research_holdout.unsealed", lambda *_a, **_k: pytest.fail("unexpected protected test"))
    monkeypatch.setattr("socket.socket.connect", lambda *_a, **_k: pytest.fail("unexpected transport"))
    plan = experiments.prepare(**REQUEST)
    plan["declaration"] = declarations.declare(plan)
    return plan


def _defect(plan: dict) -> dict:
    digest = experiments.plan_digest(plan)
    report = experiments.execute(plan, expected_digest=digest, boundary=lambda: None)
    assert (report["conclusion"], report["reason"]) == ("untested", "timing_defect")
    assert experiments.report_from_receipts(plan, report["previews"], digest) == report
    ids = ["a", "b", "c", "d"]
    row = next(d for d in diagnostics.evaluate(plan, report, ids) if d["code"] == "timing")
    assert row["status"] == "defect" and row["required"] and row["evidence_ids"] == ids
    return report


@pytest.mark.parametrize("index,partition", [(0, "trades"), (3, "is_trades")])
def test_in_window_same_bar_entry_invalidates_comparison(
    declared: dict, monkeypatch: pytest.MonkeyPatch, index: int, partition: str,
) -> None:
    simulate = backtest._kernel.simulate
    changed = []
    calls = []

    def same_bar(
        frame: pd.DataFrame, signals: DirectionalSignals, warmup: int, leverage: float, **kwargs: Any,
    ) -> backtest._kernel.KernelResult:
        # Move the decision before the fill. The real kernel must charge and
        # score this wrong entry correctly so timing remains the only defect.
        calls.append(kwargs["round_trip_drag"])
        if len(calls) == 2 * index + (1 if partition == "is_trades" else 2):
            entries = signals.long_entries | signals.short_entries
            quiet = entries.shift(1).rolling(kwargs["ec"]["time_stop_bars"] + 1).sum().eq(0)
            first = (entries & quiet).iloc[warmup + 1:].idxmax()
            bar = frame.index.get_loc(first)
            assert bar > warmup and entries.iat[bar] and not entries.iat[bar - 1]
            side = signals.long_entries if signals.long_entries.iat[bar] else signals.short_entries
            side.iloc[bar - 1:bar + 1] = [True, False]
            changed.append(first.isoformat())
        return simulate(frame, signals, warmup, leverage, **kwargs)

    monkeypatch.setattr(backtest._kernel, "simulate", same_bar)
    report = _defect(declared)
    assert len(calls) == 8 and changed == [report["previews"][index]["facts"]["first_affected_bar"]]


@pytest.mark.parametrize("cause", ["copied_filter", "future_close", "no_fills"])
def test_missing_control_entries_invalidate_even_a_positive_observation(
    declared: dict, monkeypatch: pytest.MonkeyPatch, cause: str,
) -> None:
    """Every remaining trade is genuine and correctly priced. Some required entries are gone."""
    simulate = backtest._kernel.simulate
    calls = []

    def filtered(
        frame: pd.DataFrame, signals: DirectionalSignals, warmup: int, leverage: float, **kwargs: Any,
    ) -> backtest._kernel.KernelResult:
        calls.append(kwargs["round_trip_drag"])
        # Both partitions of the control, under each of the two cost assumptions.
        if len(calls) in (3, 4, 7, 8):
            if cause == "copied_filter":
                activity = frame.volume > frame.volume.shift(1).rolling(42).quantile(.75)
                signals.long_entries &= activity
                signals.short_entries &= activity
            elif cause == "future_close":
                signals.long_entries &= frame.close.shift(-1) <= frame.open.shift(-1)
                signals.short_entries &= frame.close.shift(-1) >= frame.open.shift(-1)
            else:
                signals = DirectionalSignals.empty(frame.index)
        return simulate(frame, signals, warmup, leverage, **kwargs)

    monkeypatch.setattr(backtest._kernel, "simulate", filtered)
    report = _defect(declared)
    assert len(calls) == 8
    first = ("2020-01-02" if cause == "future_close" else "2020-01-01") + "T04:00:00+00:00"
    assert [row["facts"]["first_affected_bar"] for row in report["previews"]] == [None, first, None, first]
    if cause == "copied_filter":
        assert report["proposed"] == report["control"] and report["difference_pp"] == 0.
    elif cause == "future_close":
        assert [report[name]["trades"] for name in ("proposed", "control")] == [32, 45]
        assert report["difference_pp"] == pytest.approx(7.526)
    else:
        assert report["control"]["trades"] == 0 and report["control"]["net_pct"] is None


def test_advanced_proposal_with_positive_difference_is_untested(declared: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    generate = RuleEngineStrategy.generate_signals

    def shifted(self: RuleEngineStrategy, df: pd.DataFrame) -> DirectionalSignals:
        signals = generate(self, df)
        if self.params["spec"] == declared["params"]["spec"]:
            signals.long_entries = signals.long_entries.shift(-1, fill_value=False)
            signals.short_entries = signals.short_entries.shift(-1, fill_value=False)
        return signals

    monkeypatch.setattr(RuleEngineStrategy, "generate_signals", shifted)
    report = _defect(declared)
    assert report["difference_pp"] > 0
    assert [bool(r["facts"]["first_affected_bar"]) for r in report["previews"]] == [True, False, True, False]
    damaged = deepcopy(report["previews"])
    saved = damaged[-1]
    saved.pop("facts")
    damaged[-1] = experiments._receipt(saved["plan_digest"], 3, saved)
    with pytest.raises(inputs.ExperimentBlocked, match="timing"):
        experiments.report_from_receipts(declared, damaged, saved["plan_digest"])


def test_future_dependency_inside_only_the_later_padded_frame(
    declared: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    candles = inputs.load_inputs(declared)
    generate = RuleEngineStrategy.generate_signals
    later = candles.index.get_loc(pd.Timestamp(declared["later_start"]))
    padded = candles.index[later - declared["warmup"]:]
    changed = []

    def leaky(self: RuleEngineStrategy, df: pd.DataFrame) -> DirectionalSignals:
        signals = generate(self, df)
        if df.index.equals(padded):
            original = signals.long_entries.copy()
            signals.long_entries &= df.close.shift(-1) > df.close
            diff = (signals.long_entries != original).loc[declared["later_start"]:]
            changed.append(diff[diff].index[0].isoformat())
        return signals

    monkeypatch.setattr(RuleEngineStrategy, "generate_signals", leaky)
    check = strategy_checks.timing(candles, declared["params"], plan=declared, result={"trades": [], "is_trades": []})
    assert check["prefixes"] == [50, 70, 90] and changed == [check["first_affected_bar"]]


@pytest.mark.parametrize("issue", ["late_start", "wrong_return"])
def test_curve_must_cover_exact_later_bars_and_reconcile_with_return(
    declared: dict, monkeypatch: pytest.MonkeyPatch, issue: str,
) -> None:
    run = backtest.backtest_strategy
    receipts = []

    def incomplete(**kwargs: Any) -> dict:
        result = run(**kwargs)
        if issue == "late_start":
            result["equity_curve"].pop(0)
        else:
            result["equity_curve"][-1]["equity"] += 100
        return result

    monkeypatch.setattr(backtest, "backtest_strategy", incomplete)
    with pytest.raises(inputs.ExperimentBlocked, match="equity history"):
        experiments.execute(declared, expected_digest=experiments.plan_digest(declared),
                            boundary=lambda: None, record_preview=receipts.append)
    assert not receipts
