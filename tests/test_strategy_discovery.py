"""Synthetic positive, negative, missing-data and timing controls for new research."""

from __future__ import annotations

import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from forven import creation_markets, discovery as d, strategy_creation as creation
from forven.creation_research import QUESTIONS, assign_questions
from forven.db import get_db

END = pd.Timestamp("2025-07-01", tz="UTC")
START = END - d.FIT - d.REPEAT
MARKETS = ("BTC/USDT", "ETH/USDT", "SOL/USDT", "ADA/USDT")
COSTS = {"fee_bps": 4.5, "slippage_bps": 2.}


def _flat(start: pd.Timestamp = START, end: pd.Timestamp = END) -> pd.DataFrame:
    index = pd.date_range(start - d.WARMUP * d.BAR, end, freq=d.BAR, inclusive="left")
    return pd.DataFrame({"open": 100., "close": 100., "high": 101., "low": 99.,
                         "volume": 100., "funding_rate": 0.}, index=index)


def _pattern(fit_gain: float = 3., repeat_gain: float = 3.) -> pd.DataFrame:
    """Two up breaks per fortnight. Only the second one has higher activity."""
    bars = _flat()
    for day in range(5, 720, 15):
        control = START + pd.Timedelta(days=day)
        entry = control + pd.Timedelta(days=3)
        gain = repeat_gain if entry >= END - d.REPEAT else fit_gain
        bars.loc[[control - d.BAR, entry - d.BAR], ["high", "close"]] = [103., 102.]
        bars.loc[entry - d.BAR, "volume"] = 200.
        bars.loc[entry + d.HORIZON * d.BAR, ["open", "high", "low"]] = (
            100. + gain, max(101., 101. + gain), min(99., 99. + gain)
        )
    return bars


def _study(bars: pd.DataFrame, markets: tuple[str, ...] = MARKETS) -> list[d.Probe]:
    return d.study(dict.fromkeys(markets, bars), end=END, **COSTS)


def _probe() -> d.Probe:
    evidence = d.Evidence(24, 27, 4, MARKETS, 6, 8, 12., 40., 26.)
    return d.Probe("range_break", "activity", evidence, evidence)


def _allocate(
    markets: tuple[str | None, ...] = MARKETS, *, recent: tuple = (), outcomes: dict | None = None,
) -> dict:
    return assign_questions(list(enumerate(markets)), probes=[_probe()], end=END.isoformat(), **COSTS,
                            recent=recent, outcomes=outcomes or {})


def test_recovers_planted_effect_and_rejects_flat_or_late_failure() -> None:
    planted = _pattern()
    lead = next(p for p in _study(planted) if p.event == "range_break")
    assert lead.mechanism_id == "range_break_activity"
    assert lead.replicated_on == tuple(sorted(MARKETS))
    assert lead.fit.pairs == 36 * 4 and lead.repeat and lead.repeat.pairs == 12 * 4
    assert lead.fit.stressed_bps > 260
    failed = next(p for p in _study(_pattern(repeat_gain=-3.)) if p.event == "range_break")
    assert failed.fit == lead.fit and failed.condition == lead.condition
    assert failed.repeat and failed.repeat.net_bps < 0 and not failed.replicated_on
    assert not any(p.replicated_on for p in _study(_pattern(0., 0.)))
    assert not any(p.replicated_on for p in _study(planted, MARKETS[:2]))
    assert not _study(_flat())


def test_prefix_and_research_end_are_causal() -> None:
    bars = _pattern()
    prefix = bars.iloc[:800]
    events, flags, trend = d.signals(prefix)
    all_events, all_flags, all_trend = d.signals(bars)
    for key, signal in (events | flags).items():
        pd.testing.assert_series_equal(signal, (all_events | all_flags)[key].loc[prefix.index])
    pd.testing.assert_series_equal(trend, all_trend.loc[prefix.index])
    later = bars.iloc[:900].copy() * 100.
    later.index = pd.date_range(END, periods=len(later), freq=d.BAR)
    assert _study(pd.concat([bars, later])) == _study(bars)


def test_persistence_requires_five_moves_and_fires_only_on_first_agreement() -> None:
    bars = _flat().iloc[:100].copy()
    bars.loc[bars.index[-7:], "close"] = np.arange(101., 108.)
    values = d.signals(bars)[0]["persistence"]
    assert values.iloc[-7:].tolist() == [0, 0, 0, 0, 1, 0, 0]
    bars["close"] = 200. - bars.close
    assert d.signals(bars)[0]["persistence"].iloc[-7:].tolist() == [0, 0, 0, 0, -1, 0, 0]


@pytest.mark.parametrize("side", [1, -1])
def test_next_open_both_fills_hourly_funding_and_slice_end(side: int) -> None:
    end = START + 7 * d.BAR
    bars = _flat(end=end)
    bars.loc[START - d.BAR, ["close", "high", "low", "volume"]] = [100. + 2 * side, 103., 97., 250.]
    bars.loc[START, ["open", "high"]] = [101., 102.]
    bars.loc[START + 6 * d.BAR, ["open", "low"]] = [98., 97.]
    bars.loc[START:, "funding_rate"] = .0001
    bars.loc[START + 6 * d.BAR, "funding_rate"] = -1.  # no exposure after the exit
    book = d.event_book(bars, start=START, end=end, **COSTS)
    item, = d.conditional_sample(book["range_break"], "activity").entries
    assert item.entered == START and item.side == side
    for multiplier, value in [(1, item.net_bps), (2, item.stressed_bps)]:
        net = (side * (98. - 101.) - .00065 * multiplier * (98. + 101.)) / 101.
        assert value == pytest.approx(net * 1e4 - side * 24)
    assert not d.event_book(bars, start=START, end=end - d.BAR, **COSTS)["range_break"]


def _event(hours: int, *, active: bool = True, gain: float = 30., side: int = 1, trend: int = 0) -> d.Event:
    return d.Event(START + pd.Timedelta(hours=hours), side, trend,
                   frozenset({"activity"} if active else ()), gain, gain - 13.)


def test_controls_never_block_real_entries_or_select_the_measured_subset() -> None:
    events = [_event(0, active=False), _event(4, gain=-990.), _event(8, gain=900.),
              _event(36, active=False), _event(60, gain=170.)]
    sample = d.conditional_sample(events, "activity")
    assert sample.entries == (events[1], events[4])
    assert len(sample.pairs) == 1 and sample.pairs[0].difference_bps == 140.
    measured = d.summarize({"A": {"break": events}}, "break", "activity", start=START, minimum_pairs=1)
    assert measured and measured.entries == 2 and measured.net_bps == -410.
    assert measured.difference_bps > 0 and measured.stressed_bps < 0 and measured.supporting == ()


def test_only_completed_recent_same_side_and_trend_controls_can_be_used_once() -> None:
    events = [_event(0, active=False), _event(24, active=False, side=-1),
              _event(48, active=False, trend=-1), _event(72, gain=60.), _event(96),
              _event(120, active=False), _event(120 + 61 * 24)]
    sample = d.conditional_sample(events, "activity")
    assert len(sample.entries) == 3
    assert len(sample.pairs) == 1 and sample.pairs[0].entered == events[3].entered
    missing = d.conditional_sample([_event(0, gain=float("nan")), _event(4), _event(24)], "activity")
    assert missing.missing_entries == 1 and missing.entries == (_event(24),)
    controls = [_event(0, active=False, gain=float("nan")), _event(24),
                _event(48, active=False, gain=0.), _event(72)]
    incomplete = d.conditional_sample(controls, "activity")
    assert incomplete.missing_controls == 1 and len(incomplete.pairs) == 1
    assert d.summarize({"A": {"break": controls}}, "break", "activity", start=START, minimum_pairs=1) is None


@pytest.mark.parametrize("gap", ["funding_rate", "candle"])
def test_gaps_during_exposure_cannot_manufacture_a_winner(gap: str) -> None:
    bars = _pattern()
    time = END - d.REPEAT + pd.Timedelta(days=8) + d.BAR
    if gap == "funding_rate":
        bars.loc[time, gap] = np.nan
    else:
        bars = bars.drop(time)
    events = d.event_book(bars, start=END - d.REPEAT, end=END, **COSTS)
    sample = d.conditional_sample(events["range_break"], "activity")
    assert sample.entries and sample.missing_entries == 1
    assert not any(p.replicated_on for p in _study(bars))


def test_rejects_invalid_costs_and_invalid_clocks() -> None:
    bars = _flat()
    for fee in (float("nan"), -1., 5000.):
        with pytest.raises(ValueError, match="settings"):
            d.event_book(bars, start=START, end=END, fee_bps=fee, slippage_bps=0.)
    with pytest.raises(ValueError):
        d.event_book(bars[::-1], start=START, end=END, **COSTS)
    with pytest.raises(ValueError):
        d.event_book(bars.tz_localize(None), start=START, end=END, **COSTS)


def test_question_rotation_respects_market_confirmation_losses_and_previous_assignments() -> None:
    slots = _allocate()
    questions = [slot.record for slot in slots.values()]
    assert len({q["mechanism_id"] for q in questions}) == len(questions)
    assert [q["kind"] for q in questions].count("challenge") == 1
    challenge = next(q for q in questions if q["kind"] == "challenge")
    assert challenge["trials"] == d.TRIALS and challenge["replication"]["pairs"] == 24
    assert all(q["trials"] == 0 for q in questions if q["kind"] == "explore")
    key = challenge["mechanism_id"]
    recent = ((MARKETS[0], key, END.isoformat()),) + (("BTC/USDT", "risk_transfer", ""),) * 3
    for market in (MARKETS[0], "DOT/USDT", None):
        assert _allocate((market,), recent=recent)[0].record["kind"] == "explore"
    assert _allocate((MARKETS[1],), recent=recent)[0].record["kind"] == "challenge"
    losses = {key: {"losses": 2, "survivors": 1}}
    assert all(slot.record["kind"] == "explore" for slot in _allocate(outcomes=losses).values())
    assert _allocate((MARKETS[0],))[0].record["kind"] == "explore"
    assert set(q.record["mechanism_id"] for q in _allocate((None,) * len(QUESTIONS)).values()) == set(QUESTIONS)


def test_planner_uses_earliest_common_cutoff_and_skips_mismatched_market(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = []
    frames = {}
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {"backtest_fee_bps": 0., "backtest_slippage_bps": 3.})
    monkeypatch.setattr("forven.gauntlet.settings.build_settings_snapshot", lambda: {})
    monkeypatch.setattr("forven.gauntlet.preview.generation_calendar", lambda symbol, *a, **kw:
                        SimpleNamespace(validation_not_before=END if symbol == MARKETS[-1] else END + d.BAR))

    def candles(symbol: str, **kw: object) -> pd.DataFrame:
        observed.append(kw)
        data = _flat()
        data.attrs["forven_candle_source"] = {"symbol": symbol if symbol != MARKETS[0] else "DOGE/USDT"}
        return data

    def study(data: dict, **kw: object) -> list:
        frames.update(data)
        assert kw == {"end": END, "fee_bps": 0., "slippage_bps": 3.,
                      "horizons": d.HORIZONS, "include_extended": True}
        assert all("btc_close" not in frame for frame in data.values())
        return []

    monkeypatch.setattr("forven.strategies.backtest.load_backtest_candles", candles)
    monkeypatch.setattr(d, "study", study)
    created = "2026-01-01T00:00:00+00:00"
    assert creation._research_panel(list(MARKETS), created) == ([], END.isoformat(), 0., 3.)
    assert set(frames) == set(MARKETS[1:]) and len(observed) == len(MARKETS)
    assert all(kw["offline_example"] and kw["as_of"] == created and kw["timeframe"] == "4h"
               and kw["warmup_bars"] == 0 and pd.Timestamp(kw["end_date"]) + d.BAR == END
               and pd.Timestamp(kw["start_date"]) == START - d.PANEL_WARMUP * d.BAR for kw in observed)


def test_panel_uses_one_set_of_stage_durations_and_keeps_the_same_cutoff(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.gauntlet.preview import generation_calendar
    from tests.test_gauntlet_research_calendar import CREATED, SEAL, SETTINGS

    calls: list[bool] = []

    def settings() -> dict[str, int]:
        calls.append(True)
        return {"backtest_duration_days": 730, "quick_screen_duration_days": 365}

    monkeypatch.setattr("forven.api_core.get_settings", settings)
    monkeypatch.setattr("forven.gauntlet.settings.build_settings_snapshot", lambda: SETTINGS)
    monkeypatch.setattr("forven.research_contract.get_effective_research_settings", lambda: {
        "research_holdout": {"enabled": True, "roll": "manual", "cutoff": SEAL},
    })
    monkeypatch.setattr("forven.data.coverage_entry", lambda path: {"from": "2018-01-01"})
    expected = generation_calendar(MARKETS[0], "4h", created_at=CREATED).validation_not_before
    calls.clear()
    ends: list[pd.Timestamp] = []

    def candles(symbol: str, *, end_date: str, **kwargs: object) -> pd.DataFrame:
        ends.append(pd.Timestamp(end_date) + d.BAR)
        return pd.DataFrame()

    monkeypatch.setattr("forven.strategies.backtest.load_backtest_candles", candles)
    creation._research_panel(list(MARKETS), CREATED)
    assert calls == [True]
    assert ends == [expected] * len(MARKETS)


@pytest.mark.parametrize("interruption", ["pause", "capacity", "budget", "cap"])
def test_planning_rechecks_autonomy_and_available_slots(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, interruption: str,
) -> None:
    from forven.system_pause import set_system_mode

    set_system_mode("auto")
    monkeypatch.setattr(creation, "creation_settings", lambda: {"daily_budget": 4, "max_in_flight": 2})
    monkeypatch.setattr(creation_markets, "liquid_universe", lambda: list(MARKETS))
    cap_error = None
    monkeypatch.setattr("forven.strategies.candidate_checks.registration_cap_error", lambda: cap_error)

    def plan(*args: object) -> dict:
        nonlocal cap_error
        if interruption == "pause":
            set_system_mode("semi_auto")
        elif interruption == "cap":
            cap_error = "daily cap"
        else:
            monkeypatch.setattr(creation, "creation_task_counts", lambda: {
                "created_today": int(interruption == "budget"), "in_flight": int(interruption == "capacity"),
            })
        return {}

    monkeypatch.setattr(creation, "_plan_questions", plan)
    result = creation.run_creation_cycle()
    assert result["status"] == "skipped" and "during planning" in result["reason"]
    with get_db() as conn:
        assert not conn.execute("SELECT id FROM agent_tasks WHERE type=?", (creation.CREATION_TASK_TYPE,)).fetchall()


def test_real_creation_records_assignments_and_preserves_outside_claims(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.system_pause import set_system_mode

    set_system_mode("auto")
    monkeypatch.setattr(creation, "creation_settings", lambda: {
        "outside_idea_share_pct": 34, "daily_budget": 4, "max_in_flight": 3})
    monkeypatch.setattr(creation, "outside_idea_source_types", lambda: ["blog"])
    monkeypatch.setattr(creation_markets, "liquid_universe", lambda: list(MARKETS))
    monkeypatch.setattr(creation, "_research_panel", lambda *args: ([_probe()], END.isoformat(), 4.5, 2.))
    assert creation.run_creation_cycle()["status"] == "queued"
    with get_db() as conn:
        rows = conn.execute("SELECT id, input_data, description FROM agent_tasks WHERE type=? ORDER BY id",
                            (creation.CREATION_TASK_TYPE,)).fetchall()
    assert len(rows) == 3
    internal = [json.loads(row["input_data"]) for row in rows[:2]]
    assert {item["discovery"]["kind"] for item in internal} == {"explore", "challenge"}
    for item, row in zip(internal, rows):
        assert item["target_symbol"] != item["discovery"]["comparison_market"]
        assert f"Register only the predeclared implementation on {item['target_symbol']}." in row["description"]
        assert f"Treat {item['discovery']['comparison_market']} as a comparison only." in row["description"]
        assert "keep the original assignment" in row["description"]
        assert "use another liquid market" not in row["description"]
    assert len(creation._previous_questions()) == 2
    challenge = next(row for row in rows if "Try to disprove" in row["description"])
    assert creation.discovery_provenance(str(challenge["id"]))["trials"] == d.TRIALS
    assert creation.observed_selection_end(str(challenge["id"])) == END
    with get_db() as conn:
        conn.execute(
            "UPDATE agent_tasks SET input_data=json_set(input_data,'$.discovery.end_exclusive',?) WHERE id=?",
            (START.isoformat(), challenge["id"]),
        )
    assert creation.observed_selection_end(str(challenge["id"])) == END
    outside = json.loads(rows[2]["input_data"])
    assert outside["outside_idea"] and "discovery" not in outside
    assert "Research question" not in rows[2]["description"]
    monkeypatch.setattr(creation, "_research_panel", lambda *args: pytest.fail("should not run when full"))
    assert creation.run_creation_cycle()["status"] == "skipped"


def test_missing_history_preserves_open_research_and_no_internal_slots_skip_all_reads(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(*args: object) -> None:
        raise RuntimeError("no local market coverage")

    monkeypatch.setattr(creation, "_research_panel", unavailable)
    choices = creation._plan_questions(list(enumerate(MARKETS)), list(MARKETS))
    assert all(q.record["kind"] == "explore" for q in choices.values())
    monkeypatch.setattr(creation, "_previous_questions", lambda: pytest.fail("unnecessary query"))
    assert creation._plan_questions([], list(MARKETS)) == {}


def test_discovery_accounts_for_all_funding_changes_inside_each_candle() -> None:
    from forven.strategies.funding import align_funding

    end = START + 7 * d.BAR
    bars = _flat(end=end).drop(columns="funding_rate")
    bars.loc[START - d.BAR, ["close", "high", "volume"]] = [102., 103., 250.]
    times = pd.date_range(bars.index[0], bars.index[-1], freq="1h")
    # The opening print would credit a long but full exposure pays funding.
    rates = pd.Series(np.where(times.hour % 4 == 0, -.0001, .0002), index=times)

    def outcome(prints: pd.Series) -> d.Sample:
        enriched = bars.join(align_funding(bars.index, prints, pd.Timedelta(hours=8)))
        book = d.event_book(enriched, start=START, end=end, fee_bps=0., slippage_bps=0.)
        return d.conditional_sample(book["range_break"], "activity")

    event, = outcome(rates).entries
    assert event.net_bps == pytest.approx(-30.)
    # Losing an hourly settlement must not disappear in the 4h resample.
    missing = outcome(rates.drop(START + pd.Timedelta(hours=1)))
    assert missing.missing_entries == 1 and not missing.entries
