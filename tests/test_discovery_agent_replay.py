"""A planted discovery result must reach the worker and execute without hand-written proxies."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pandas as pd
import pytest

from forven import creation_markets, discovery, strategy_creation
from forven.agents import runner
from forven.creation_experiment import assigned_prototype
from forven.db import get_db
from forven.strategies import backtest, candidate_checks, indicators
from forven.strategies.builtin.rule_engine import RuleEngineStrategy
from tests.test_indicator_registry import _synth
from tests.test_strategy_discovery import END, MARKETS, _pattern


def test_registered_features_match_every_signal_and_cannot_read_future_returns() -> None:
    frame = _synth()
    frame.index = pd.date_range(frame.index[0], periods=len(frame), freq=discovery.BAR)
    events, flags, _ = discovery.signals(frame)
    ready = pd.Series(range(len(frame)), index=frame.index) >= discovery.WARMUP - 1
    for name, event in events.items():
        for flag, condition in flags.items():
            params = assigned_prototype(f"{name}_{flag}")
            signals = RuleEngineStrategy("probe", params).generate_signals(frame)
            pd.testing.assert_series_equal(signals.long_entries, ready & (event == 1) & condition, check_names=False)
            pd.testing.assert_series_equal(signals.short_entries, ready & (event == -1) & condition, check_names=False)

    indicator = {"kind": "discovery_v1", "id": "probe"}
    features = indicators.compute_indicator(frame, indicator)
    partial = indicators.compute_indicator(frame.iloc[:250], indicator)
    for key in features:
        pd.testing.assert_series_equal(features[key].iloc[:250], partial[key])


def test_assigned_challenge_reaches_real_worker_and_kernel(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Three of four markets replicate. The assigned peer loses money.
    frames = dict.fromkeys(MARKETS, _pattern())
    target, peer = MARKETS[:2]
    frames[peer] = _pattern(-3., -3.)
    start = END - discovery.FIT
    step = discovery.BAR
    monkeypatch.setattr("forven.system_pause.get_system_mode", lambda: "auto")
    monkeypatch.setattr(strategy_creation, "creation_settings", lambda: {
        "daily_budget": 2, "max_in_flight": 2, "outside_idea_share_pct": 0,
    })
    monkeypatch.setattr(creation_markets, "liquid_universe", lambda: list(MARKETS))
    monkeypatch.setattr("forven.gauntlet.settings.build_settings_snapshot", lambda: {})
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {
        "backtest_fee_bps": 4.5, "backtest_slippage_bps": 2., "default_leverage": 3.,
    })
    monkeypatch.setattr("forven.gauntlet.preview.generation_calendar",
                        lambda *a, **kw: SimpleNamespace(validation_not_before=END))
    # A later reserve at preview time cannot extend the frozen research period.
    monkeypatch.setattr(candidate_checks, "candidate_window", lambda *a, **kw: {
        "start_date": start.isoformat(), "end_date": (END + 4 * step).isoformat(),
    })

    def candles(symbol: str, **kwargs: object) -> pd.DataFrame:
        assert kwargs["offline_example"] and kwargs["timeframe"] == "4h"
        assert pd.Timestamp(kwargs["end_date"]) == END - step
        begin = pd.Timestamp(kwargs["start_date"]) - kwargs["warmup_bars"] * step
        frame = frames[symbol].loc[begin:].copy()
        frame.attrs["forven_candle_source"] = {"symbol": symbol}
        return frame

    monkeypatch.setattr(backtest, "load_backtest_candles", candles)
    submitted = []
    simulate = backtest.backtest_strategy

    def run(**kwargs: object) -> dict:
        result = simulate(**kwargs)
        submitted.append((kwargs, result))
        return result

    monkeypatch.setattr(backtest, "backtest_strategy", run)
    assert strategy_creation.run_creation_cycle()["status"] == "queued"
    with get_db() as conn:
        task = dict(conn.execute("SELECT * FROM agent_tasks WHERE json_extract(input_data, "
                                 "'$.discovery.kind')='challenge'").fetchone())
    received = {}

    async def provider(provider: str, model: str, messages: list, system: str, **kwargs: object) -> tuple:
        received["system"] = system
        received["tools"] = [tool["name"] for tool in kwargs["tools"]]
        payload = messages[0]["content"].split("Call run_backtest with ", 1)[1]
        request, _ = json.JSONDecoder().raw_decode(payload)
        received["undeclared"] = await runner._execute_tool("run_backtest", request)
        received["idea"] = json.loads(await runner._execute_tool("create_hypothesis", {
            "title": "Does activity improve continuation after a range break?",
            "market_thesis": "Unusually active breakouts may attract further orders.",
            "mechanism": "Trade a range break with activity for six bars. Compare removing the activity filter.",
            "disproof": "The filtered returns fail to improve on the control after costs.",
            "target_assets": [target], "target_timeframes": ["4h"],
        }))
        received["wrong_interval"] = await runner._execute_tool("run_backtest", {**request, "timeframe": "1h"})
        received["report"] = await runner._execute_tool("run_backtest", request)
        return "Research only.", {}

    monkeypatch.setattr(runner, "_call_with_tools", provider)
    monkeypatch.setattr(runner, "_provider_has_credentials", lambda *a: True)
    monkeypatch.setattr(runner, "read_workspace", lambda *a, **kw: "Old role. Try passing variants.")
    monkeypatch.setattr(runner, "append_workspace", lambda *a, **kw: pytest.fail("unexpected profile edit"))
    agent = {"id": "strategy-developer", "name": "Developer", "model": "openai", "model_id": "gpt-5.2"}
    asyncio.run(runner.run_agent_task(agent, task))
    assert "Old role" in received["system"] and "register the predeclared primary" in received["system"]
    assert "create_hypothesis" in received["tools"] and "run_backtest" in received["tools"]
    assert "create_hypothesis first" in received["undeclared"]
    assert received["idea"]["hypothesis_id"] == received["idea"]["hypothesis"]["id"]
    assert "requires 4h" in received["wrong_interval"]
    # Parse the worker response itself, including its normal per-line output cap.
    raw = received["report"]
    assert len(raw) < 5000
    report = json.loads(raw)
    assert report["mechanism_id"] == "range_break_activity"
    assert report["scope"] == "selection_only" and report["trade_mode"] == "both"
    assert report["prototype_params"] == assigned_prototype("range_break_activity")
    assert len(submitted) == 8
    for query, run in submitted:
        assert query["leverage"] == 1. and query["trade_mode"] == "both"
        assert query["params"]["execution_profile"]["sizing_mode"] == "atr"
        assert query["params"]["execution_profile"]["time_stop_bars"] == discovery.HORIZON
        trades = run["is_trades"] + run["trades"]
        assert all(t["exit_reason"] == "time_stop" and t["bars_held"] == discovery.HORIZON for t in trades)
        assert all(0 < t["size_fraction"] < 1 for t in trades)
    for market, sign in ((target, 1), (peer, -1)):
        for scenario in ("normal", "double_cost"):
            study = report["markets"][market][scenario]
            assert sum(study["proposed"][leg]["trades"] for leg in ("early", "later")) == 36
            assert sum(study["control"][leg]["trades"] for leg in ("early", "later")) == 72
            assert sign * study["proposed"]["later"]["net_pct"] > 0
    ref = task["display_id"]
    assert strategy_creation.observed_selection_end(ref) == END
    evidence = strategy_creation.discovery_provenance(ref)
    assert evidence["preview_trials"] == 2 and evidence["trials"] == discovery.TRIALS
    assert "comparison only" in strategy_creation.paired_registration_error(ref, peer)
    with get_db() as conn:
        assert not conn.execute("SELECT 1 FROM strategies").fetchone()
        assert not conn.execute("SELECT 1 FROM backtest_results").fetchone()
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=?", (task["id"],)).fetchone()[0] == "blocked"
