"""The opt-in demonstration uses local readings only, including previews."""
from __future__ import annotations

import shutil
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq
import pytest

from forven import data, data_manager, market_data, market_data_collector
from forven.columnar import frame_to_arrow
from forven.sample_data import btc_sample
from forven.strategies import backtest as bt

START = "2026-01-22"
END = "2026-04-22"


@pytest.fixture()
def local_series(
    forven_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> Path:
    def reject(*args: object, **kwargs: object) -> None:
        pytest.fail("An offline demonstration attempted remote access or a strategy update")

    settings = {
        "remote_engine_enabled": True, "remote_engine_url": "http://offline.invalid",
        "market_data_source": "binance", "backtest_include_funding": True,
    }
    monkeypatch.setattr("forven.api_core.get_settings", lambda: settings)
    monkeypatch.setattr("forven.research_contract.research_read_cutoff", lambda: None)
    monkeypatch.setattr(data, "DATA_DIR", tmp_path / "ohlcv")
    monkeypatch.setattr(data_manager, "FUNDING_DIR", tmp_path / "funding")
    monkeypatch.setattr(market_data, "fetch_binance_funding_series", reject)
    monkeypatch.setattr(market_data, "fetch_binance_oi_series", reject)
    monkeypatch.setattr(market_data_collector, "ensure_funding_history", reject)
    monkeypatch.setattr(bt, "fetch_candles", reject)
    monkeypatch.setattr(bt, "_run_remote_backtest", reject)
    monkeypatch.setattr(bt, "_sync_strategy_metrics_and_promote_if_eligible", reject)
    sample = btc_sample()
    assert sample is not None
    path = data.DATA_DIR / "BTC-USDT" / "1h.parquet"
    path.parent.mkdir(parents=True)
    shutil.copyfile(sample, path)
    return path


def _run() -> dict:
    return bt.backtest_strategy(
        "DEMO", "BTC", "ema_cross", {}, timeframe="1h", start_date=START,
        end_date=END, offline_example=True, persist_legacy_run=False, regime_gate=False,
    )


def test_offline_backtest_without_funding_is_explicit(local_series: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.strategies import data_availability

    real_check = data_availability.evaluate_data_availability
    attempts = []

    def check(*args: object, **kwargs: object) -> data_availability.DataAvailabilityResult:
        attempts.append(kwargs.get("auto_fetch", True))
        return real_check(*args, **kwargs)

    monkeypatch.setattr(data_availability, "evaluate_data_availability", check)
    run = _run()
    assert "error" not in run, run.get("error")
    assert attempts == [False]
    assert run["trades"]
    assert run["metrics"]["funding_coverage_pct"] == 0.0
    assert run["metrics"]["funding_complete"] is False
    assert any("funding" in message.lower() for message in run["warnings"])
    assert pd.Timestamp(run["start_date"]) == pd.Timestamp(START, tz="UTC")


def test_offline_example_refuses_missing_local_candles(local_series: Path) -> None:
    local_series.unlink()
    run = _run()
    assert "local" in run["error"].lower()
    assert "example" in run["error"].lower()
    assert run["trades"] == []
    preview = bt.preview_strategy_signals("BTC", "ema_cross", offline_example=True)
    assert preview["entry_count"] == 0
    assert any("local" in message.lower() for message in preview["warnings"])


def test_offline_example_reads_local_settlements_per_hour_and_preserves_gaps(local_series: Path) -> None:
    target = data_manager.FUNDING_DIR / "BTC-USDT" / "history.parquet"
    target.parent.mkdir(parents=True)
    settlements = pd.DataFrame({
        "timestamp": pd.date_range(START, periods=2, freq="8h", tz="UTC"),
        "funding_rate": [0.0008, -0.0016],
    })
    pq.write_table(frame_to_arrow(settlements), target)
    frame = bt.load_backtest_candles(
        "BTC", timeframe="1h", start_date=START, end_date=END, offline_example=True,
    )
    scored = frame.loc[START:END]
    assert scored["funding_rate"].iloc[0] == pytest.approx(0.0001)
    assert scored["funding_rate"].iloc[7] == pytest.approx(0.0001)
    assert scored["funding_rate"].iloc[8] == pytest.approx(-0.0002)
    assert pd.isna(scored["funding_rate"].iloc[16])
    assert pd.isna(scored["funding_rate"].iloc[-1])


def test_offline_signal_preview_reports_only_in_window_bars(local_series: Path) -> None:
    preview = bt.preview_strategy_signals(
        "BTC", "ema_cross", start_date=START, end_date=END, offline_example=True,
    )
    assert preview["total_bars"] == len(pd.date_range(START, END, freq="1h"))
    assert preview["entry_count"] > 0
    first = preview["sample_entries"][0]
    assert pd.Timestamp(first["timestamp"]) == pd.Timestamp(START, tz="UTC") + pd.Timedelta(hours=first["bar"])


def test_offline_chart_reconstruction_forbids_remote_repair(monkeypatch: pytest.MonkeyPatch) -> None:
    choices: list[bool] = []

    def chart(**kwargs: object) -> dict:
        choices.append(kwargs.get("allow_remote_fallback", True))
        return {}

    monkeypatch.setattr(bt, "build_backtest_chart_context", chart)
    bt.build_backtest_chart_context_from_result_detail({
        "result_type": "example", "config": {"offline_example": True}, "_allow_remote_fallback": True,
        "strategy_id": "DEMO", "symbol": "BTC", "timeframe": "1h",
    })
    assert choices == [False]
