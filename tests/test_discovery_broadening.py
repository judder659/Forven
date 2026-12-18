"""Tests for Phase 6: broader alpha discovery (multi-horizon, funding/carry, BTC-relative)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from forven import discovery as d, strategy_creation as creation
from forven.creation_research import QUESTION_FAMILIES, QUESTIONS, _challenge, assign_questions
from tests.test_strategy_discovery import COSTS, END, MARKETS, START, _flat


def _multi_horizon_pattern(target_horizon: int = 18, gain: float = 4.0) -> pd.DataFrame:
    """Two up breaks per 20-day cycle; treated bar pays off only at target_horizon."""
    bars = _flat()
    for day in range(5, 700, 20):
        control = START + pd.Timedelta(days=day)
        entry = control + pd.Timedelta(days=8)
        bars.loc[[control - d.BAR, entry - d.BAR], ["high", "close"]] = [103.0, 102.0]
        bars.loc[entry - d.BAR, "volume"] = 200.0
        exit_ts = entry + target_horizon * d.BAR
        if exit_ts in bars.index:
            bars.loc[exit_ts, ["open", "high", "low"]] = (
                100.0 + gain,
                max(101.0, 101.0 + gain),
                min(99.0, 99.0 + gain),
            )
    return bars


def test_default_constants_and_opt_in_extended_signals() -> None:
    assert d.HORIZON == 6
    assert d.HORIZONS == (2, 6, 18, 42)
    assert len(d.EVENTS) == 6
    assert len(d.CONDITIONS) == 3
    assert d.TRIALS == 18
    assert "funding_extreme_unwind" in d.EXTENDED_EVENTS
    assert {"crowded_funding", "btc_rel_strength"} <= set(d.EXTENDED_CONDITIONS)

    bars = _flat().iloc[:250].copy()
    bars["btc_close"] = 100.0
    base_events, base_flags, _ = d.signals(bars)
    assert set(base_events) == set(d.EVENTS)
    assert set(base_flags) == set(d.CONDITIONS)

    ext_events, ext_flags, _ = d.signals(bars, include_extended=True, asset="ETH/USDT")
    assert set(ext_events) == set(d.ALL_EVENTS)
    assert set(ext_flags) == set(d.ALL_CONDITIONS)


def test_extended_signals_are_strictly_causal() -> None:
    rng = np.random.default_rng(42)
    n = 400
    index = pd.date_range("2025-01-01", periods=n, freq=d.BAR, tz="UTC")
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.01, size=n)))
    btc_close = 50000.0 * np.exp(np.cumsum(rng.normal(0.0, 0.01, size=n)))
    bars = pd.DataFrame(
        {
            "open": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": rng.uniform(50.0, 250.0, size=n),
            "funding_rate": rng.normal(0.0, 0.0005, size=n),
            "btc_close": btc_close,
        },
        index=index,
    )

    cut = 280
    base_events, base_flags, _ = d.signals(bars, include_extended=True, asset="ETH/USDT")

    mutated = bars.copy()
    mutated.iloc[cut:, mutated.columns.get_loc("funding_rate")] = 0.5
    mutated.iloc[cut:, mutated.columns.get_loc("btc_close")] = 1.0
    mutated.iloc[cut:, mutated.columns.get_loc("close")] = 99999.0
    mut_events, mut_flags, _ = d.signals(mutated, include_extended=True, asset="ETH/USDT")

    # Mutating t >= cut must not affect bar cut - 1 OR bar cut (shifted >= 1).
    for series_a, series_b in (
        (base_events["funding_extreme_unwind"], mut_events["funding_extreme_unwind"]),
        (base_flags["crowded_funding"], mut_flags["crowded_funding"]),
        (base_flags["btc_rel_strength"], mut_flags["btc_rel_strength"]),
    ):
        pd.testing.assert_series_equal(series_a.iloc[: cut + 1], series_b.iloc[: cut + 1])


def test_funding_extreme_unwind_and_crowded_funding_triggers() -> None:
    n = 260
    index = pd.date_range("2025-01-01", periods=n, freq=d.BAR, tz="UTC")
    fr = np.zeros(n)
    # Mild variation so rolling quantiles are well-defined around 0.
    fr[:200] = np.linspace(-0.0001, 0.0001, 200)
    # Positive extreme at 210, decelerating at 211 -> short unwind at bar 212.
    fr[210] = 0.01
    fr[211] = 0.008
    # Flip from positive extreme at 220 to negative at 221 -> short unwind at bar 222.
    fr[220] = 0.01
    fr[221] = -0.001
    # Negative extreme at 230, decelerating at 231 -> long unwind at bar 232.
    fr[230] = -0.01
    fr[231] = -0.008

    bars = pd.DataFrame(
        {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 100.0, "funding_rate": fr},
        index=index,
    )
    events, flags, _ = d.signals(bars, include_extended=True)
    unwind = events["funding_extreme_unwind"]
    crowded = flags["crowded_funding"]

    assert unwind.iloc[212] == -1
    assert unwind.iloc[211] == 0  # still accelerating, has not read bar 211 yet
    assert unwind.iloc[222] == -1
    assert unwind.iloc[232] == 1
    assert bool(crowded.iloc[211]) is True  # reads fr[210] = 0.01
    assert bool(crowded.iloc[212]) is True  # reads fr[211] = 0.008
    assert bool(crowded.iloc[200]) is True  # reads fr[199] = 0.0001 (top of ramp)
    assert bool(crowded.iloc[201]) is False  # reads fr[200] = 0.0


def test_missing_funding_or_btc_close_and_btc_asset_emit_false_cleanly() -> None:
    bars = _flat().iloc[:260].drop(columns=["funding_rate"]).copy()
    events, flags, _ = d.signals(bars, include_extended=True, asset="ETH/USDT")
    assert (events["funding_extreme_unwind"] == 0).all()
    assert not flags["crowded_funding"].any()
    assert not flags["btc_rel_strength"].any()

    # All-NaN funding_rate and btc_close also emit 0 / False without crashing.
    bars["funding_rate"] = np.nan
    bars["btc_close"] = np.nan
    events_nan, flags_nan, _ = d.signals(bars, include_extended=True, asset="ETH/USDT")
    assert (events_nan["funding_extreme_unwind"] == 0).all()
    assert not flags_nan["crowded_funding"].any()
    assert not flags_nan["btc_rel_strength"].any()

    # BTC asset suppresses btc_rel_strength even when btc_close diverges.
    bars["btc_close"] = 50.0
    bars["close"] = np.linspace(100.0, 200.0, len(bars))
    for btc_name in ("BTC", "BTC/USDT", "btc-usd"):
        _, btc_flags, _ = d.signals(bars, include_extended=True, asset=btc_name)
        assert not btc_flags["btc_rel_strength"].any()

    # event_book with include_extended=True works when btc_close column is absent.
    book = d.event_book(_flat(end=START + 20 * d.BAR), start=START, end=START + 20 * d.BAR, **COSTS, include_extended=True)
    assert "funding_extreme_unwind" in book


def test_btc_rel_strength_aligns_with_event_side_in_event_book() -> None:
    end = START + 20 * d.BAR
    bars = _flat(end=end)
    bars["btc_close"] = 100.0
    # Prior to decision bar (START - BAR), make BTC rise while asset stays flat
    # so asset_ret_7d < btc_ret_7d (rel_sign == -1).
    bars.loc[START - 10 * d.BAR : START - 2 * d.BAR, "btc_close"] = 120.0
    # Downward range break at START - BAR -> side == -1 (short), should match rel_sign == -1.
    bars.loc[START - d.BAR, ["low", "close"]] = [97.0, 98.0]

    short_book = d.event_book(bars, start=START, end=end, **COSTS, include_extended=True, asset="ETH/USDT")
    short_event = next(e for e in short_book["range_break"] if e.entered == START)
    assert short_event.side == -1
    assert "btc_rel_strength" in short_event.conditions

    # Same setup for BTC/USDT must NOT attach btc_rel_strength.
    btc_book = d.event_book(bars, start=START, end=end, **COSTS, include_extended=True, asset="BTC/USDT")
    btc_event = next(e for e in btc_book["range_break"] if e.entered == START)
    assert "btc_rel_strength" not in btc_event.conditions

    # Upward range break under the same BTC-outperforming regime -> side == +1, must NOT match.
    bars_up = bars.copy()
    bars_up.loc[START - d.BAR, ["high", "low", "close"]] = [103.0, 99.0, 102.0]
    long_book = d.event_book(bars_up, start=START, end=end, **COSTS, include_extended=True, asset="ETH/USDT")
    long_event = next(e for e in long_book["range_break"] if e.entered == START)
    assert long_event.side == 1
    assert "btc_rel_strength" not in long_event.conditions


def test_multi_horizon_study_records_winning_horizon_and_scales_trials() -> None:
    planted = _multi_horizon_pattern(target_horizon=18, gain=4.0)
    frames = dict.fromkeys(MARKETS, planted)

    single = d.study(frames, end=END, **COSTS)
    single_lead = next(p for p in single if p.event == "range_break")
    assert single_lead.horizon == d.HORIZON
    assert single_lead.trials == d.TRIALS == 18

    multi = d.study(frames, end=END, **COSTS, horizons=d.HORIZONS)
    multi_lead = next(p for p in multi if p.event == "range_break")
    assert multi_lead.horizon == 18
    assert multi_lead.trials == d.TRIALS * len(d.HORIZONS) == 72
    assert multi_lead.replicated_on == tuple(sorted(MARKETS))
    assert multi_lead.fit.stressed_bps > 350.0

    extended = d.study(frames, end=END, **COSTS, horizons=d.HORIZONS, include_extended=True)
    ext_lead = next(p for p in extended if p.event == "range_break")
    expected_ext_trials = len(d.ALL_EVENTS) * len(d.ALL_CONDITIONS) * len(d.HORIZONS)
    assert ext_lead.trials == expected_ext_trials == 140

    for bad in ((), (0,), (-2,), (6, 6), (True,)):
        with pytest.raises(ValueError, match="horizon"):
            d.study(frames, end=END, **COSTS, horizons=bad)


def test_new_questions_integrate_with_assign_questions_feedback_and_challenge() -> None:
    assert "funding_basis_divergence" in QUESTIONS
    assert "btc_relative_regime" in QUESTIONS
    assert QUESTION_FAMILIES["funding_basis_divergence"] == ("funding",)
    assert "btc_relative_regime" in QUESTION_FAMILIES

    # Full rotation reaches every question including the two new ones.
    slots = [(i, None) for i in range(len(QUESTIONS))]
    allocated = assign_questions(slots, probes=[], end="", **COSTS, recent=(), outcomes={})
    assert {a.record["mechanism_id"] for a in allocated.values()} == set(QUESTIONS)

    # Phase 5 feedback penalizes funding_basis_divergence when funding is exhausted,
    # preferring unpenalized btc_relative_regime when both have 0 visits.
    recent = tuple(
        ("", q, "")
        for q in QUESTIONS
        if q not in {"funding_basis_divergence", "btc_relative_regime"}
        for _ in range(2)
    )
    no_fb = assign_questions([(0, None)], probes=[], end="", **COSTS, recent=recent, outcomes={})
    assert no_fb[0].record["mechanism_id"] == "funding_basis_divergence"

    with_fb = assign_questions(
        [(0, None)],
        probes=[],
        end="",
        **COSTS,
        recent=recent,
        outcomes={},
        feedback={"exhausted_families": ["funding"]},
    )
    assert with_fb[0].record["mechanism_id"] == "btc_relative_regime"

    # _challenge propagates scaled trials and non-default horizon for extended probes.
    ev = d.Evidence(24, 27, 4, MARKETS, 6, 8, 12.0, 40.0, 26.0)
    probe = d.Probe("funding_extreme_unwind", "btc_rel_strength", ev, ev, horizon=18, trials=140)
    assignment = _challenge(probe, END.isoformat(), **COSTS)
    assert assignment.record["trials"] == 140
    assert assignment.record["horizon"] == 18
    assert "140 comparisons" in assignment.brief
    assert "72-hour hold" in assignment.brief
    assert "18-bar time stop" in assignment.comparison_brief("ETH/USDT", "SOL/USDT")


def test_explore_prompt_allows_causal_funding_and_btc_close_only() -> None:
    desc = creation.AUTONOMOUS_TASK_DESCRIPTION
    assert "funding_rate" in desc
    assert "btc_close" in desc
    assert "strictly shifted/causal" in desc
    for forbidden in ("arbitrary multi-asset fetches", "order book", "options", "news"):
        assert forbidden in desc
