"""An explicit replay window is independent of its indicator context."""

from __future__ import annotations

import pandas as pd
import pytest

from forven.sample_data import btc_sample
from forven.strategies import backtest as bt
from forven.strategies.execution_contract import EXECUTION_WARMUP

START = pd.Timestamp("2026-01-22", tz="UTC")
END = pd.Timestamp("2026-04-22", tz="UTC")


@pytest.fixture()
def candles(monkeypatch: pytest.MonkeyPatch) -> pd.DataFrame:
    sample = btc_sample()
    assert sample is not None
    frame = pd.read_parquet(sample).set_index("timestamp")
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {"backtest_include_funding": True})
    return frame.loc[START - pd.Timedelta(hours=EXECUTION_WARMUP) : END].copy()


def _run(frame: pd.DataFrame, **kwargs: object) -> dict:
    run = bt.backtest_strategy(
        strategy_id="REPLAY-WINDOW", strategy_type="adl", params={"ema_period": 20},
        asset="BTC/USDT", timeframe="1h", leverage=1.0, candles_df=frame,
        start_date=START.isoformat(), end_date=END.isoformat(), persist_legacy_run=False,
        sync_strategy_state=False, regime_gate=False, **kwargs,
    )
    assert "error" not in run, run.get("error")
    return run


def test_bounded_replay_excludes_warmup_from_both_scores_and_charts(candles: pd.DataFrame) -> None:
    candles["funding_rate"] = 0.0001
    candles.loc[candles.index < START, "funding_rate"] = float("nan")
    run = _run(candles)
    metrics = run["metrics"]
    scored = candles.loc[START:END]
    split = int(len(scored) * 0.7)
    assert pd.Timestamp(run["start_date"]) == START
    assert pd.Timestamp(run["end_date"]) == END
    assert pd.Timestamp(metrics["in_sample"]["start_date"]) == START
    assert pd.Timestamp(metrics["in_sample"]["end_date"]) == scored.index[split - 1]
    assert pd.Timestamp(metrics["out_of_sample"]["start_date"]) == scored.index[split]
    assert pd.Timestamp(metrics["out_of_sample"]["end_date"]) == END
    assert metrics["funding_coverage_pct"] == 100.0
    assert metrics["funding_complete"] is True
    assert run["trades"] and run["is_trades"]
    assert all(START <= pd.Timestamp(t["entry_time"]) < scored.index[split] for t in run["is_trades"])
    assert all(scored.index[split] <= pd.Timestamp(t["entry_time"]) <= END for t in run["trades"])
    for curve in ("equity_curve", "benchmark_curve"):
        assert pd.Timestamp(run[curve][0]["timestamp"]) == scored.index[split]
        assert pd.Timestamp(run[curve + "_full"][0]["timestamp"]) == START
        assert pd.Timestamp(run[curve + "_full"][-1]["timestamp"]) == END


def test_bundled_adl_has_no_funding_history(candles: pd.DataFrame) -> None:
    run = _run(candles)
    metrics = run["metrics"]
    assert run["trades"]
    assert metrics["funding_coverage_pct"] == 0.0
    assert metrics["funding_applied"] is True
    assert metrics["funding_complete"] is False
    assert metrics["out_of_sample"]["funding_complete"] is False
    assert all(trade["funding_complete"] is False for trade in run["trades"] if trade["bars_held"])


def test_clean_oos_does_not_hide_unpriced_in_sample_holds(candles: pd.DataFrame) -> None:
    candles["funding_rate"] = 0.0
    scored = candles.loc[START:END]
    split = scored.index[int(len(scored) * 0.7)]
    candles.loc[(candles.index >= START) & (candles.index < split), "funding_rate"] = float("nan")
    run = _run(candles)
    metrics = run["metrics"]
    assert run["is_trades"] and run["trades"]
    assert metrics["in_sample"]["funding_complete"] is False
    assert metrics["out_of_sample"]["funding_complete"] is True
    assert metrics["funding_applied"] is True
    assert metrics["funding_complete"] is False


def test_whole_holdout_does_not_score_the_indicator_prefix(candles: pd.DataFrame) -> None:
    run = _run(candles, whole_window=True)
    metrics = run["metrics"]
    assert pd.Timestamp(run["start_date"]) == START
    assert pd.Timestamp(metrics["out_of_sample"]["start_date"]) == START
    assert metrics["in_sample"]["total_trades"] == 0
    assert metrics["in_sample"]["start_date"] is None
    assert metrics["in_sample"]["end_date"] is None
    assert not run["is_trades"]
    assert run["trades"]
    assert pd.Timestamp(run["equity_curve_full"][0]["timestamp"]) == START


def test_engine_replay_matches_only_the_original_scored_period(candles: pd.DataFrame) -> None:
    import json

    from forven.paper_replay import _same_window, _scored_window

    run = _run(candles, whole_window=True)
    inputs = {
        "contract": {"timeframe": "1h", "warmup": EXECUTION_WARMUP},
        "start": candles.index[0].isoformat(), "end": END.isoformat(), "whole_window": True,
        "is_start": candles.index[0].isoformat(), "is_end": candles.index[EXECUTION_WARMUP - 1].isoformat(),
        "oos_start": START.isoformat(), "oos_end": END.isoformat(), "as_of": "original",
    }
    _scored_window(inputs, {"start": START.isoformat(), "end": END.isoformat()})
    current = {"start_date": run["start_date"], "end_date": run["end_date"],
               "config_json": json.dumps({"whole_window": True, "as_of": "original"}),
               "metrics_json": json.dumps(run["metrics"])}
    assert _same_window(inputs, current)
    assert not _same_window({**inputs, "as_of": "later"}, current)
    assert not _same_window(inputs, {**current, "start_date": inputs["start"]})
    for change in ({"total_trades": 1}, {"start_date": inputs["start"]}, {"end_date": inputs["is_end"]}):
        metrics = {**run["metrics"], "in_sample": {**run["metrics"]["in_sample"], **change}}
        assert not _same_window(inputs, {**current, "metrics_json": json.dumps(metrics)})
