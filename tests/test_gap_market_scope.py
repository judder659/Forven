"""Combined evidence must cover distinct markets on the requested grid."""

import json
import sqlite3
from pathlib import Path

import pandas as pd
import pytest

from forven import data, data_manager
from forven.dataeng import lake
from forven.research_missions import gap_alignment, gap_resolution


@pytest.fixture
def market_feed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data_dir = tmp_path / "ohlcv"
    monkeypatch.setenv("FORVEN_DATA_DIR", str(data_dir))
    monkeypatch.setattr(data, "DATA_DIR", data_dir)
    bars = pd.date_range("2025-01-01", periods=6, freq="4h", tz="UTC")
    for symbol in ("BTC-USDT", "ETH-USDT"):
        candles = pd.DataFrame(
            {"timestamp": bars, "open": 1., "high": 1., "low": 1., "close": 1., "volume": 10.}
        )
        data.save_parquet(candles, symbol, "4h", "binanceusdm")
        data_manager._save_stream_parquet(
            pd.DataFrame({"timestamp": bars, "open_interest": 10.}),
            tmp_path / "oi" / symbol / "4h.parquet", "oi", symbol,
        )
    hours = pd.date_range("2024-12-31T22:00Z", periods=22, freq="1h")
    for currency in ("BTC", "ETH"):
        data_manager._save_stream_parquet(
            pd.DataFrame({"timestamp": hours, f"iv_{currency.lower()}": 45.}),
            tmp_path / "volatility" / f"dvol_{currency.lower()}_1h.parquet", "dvol", currency,
        )


def _sample(source: str, pairs: str, fields: list[str]) -> dict:
    row = {
        "missing_dataset": f"{pairs} 4h 2025-01-01 through 2025-01-01",
        "title": "Measure local window",
        "why_it_matters": None,
        "missing_fields": json.dumps(fields),
    }
    if source.startswith("aligned:"):
        return gap_alignment.inspect(source, row, data, lake, None, gap_resolution.STREAM_FIELDS)
    with sqlite3.connect(":memory:") as conn:
        return gap_resolution.combined_sample(conn, row, source, data, lake, None)


@pytest.mark.parametrize(
    ("source", "fields"),
    [
        ("coverage:BTC/USDT,BTC/USDT@4h", ["open_interest"]),
        ("coverage:BTC/USDT,ETH/USDT,BTC/USDT@4h", ["volume", "open_interest"]),
        ("aligned:iv:BTC/USDT,BTC/USDT@4h", ["iv_btc", "iv_eth"]),
    ],
)
def test_duplicate_markets_are_rejected(market_feed: None, source: str, fields: list[str]) -> None:
    with pytest.raises(ValueError, match="Invalid combined evidence request|distinct markets"):
        _sample(source, "BTC/USDT and ETH/USDT", fields)


def test_distinct_markets_and_multiple_fields_remain_supported(market_feed: None) -> None:
    pairs = "BTC/USDT,ETH/USDT"
    evidence = _sample(f"coverage:{pairs}@4h", pairs, ["open_interest"])
    assert [c["evidence"]["pair"] for c in evidence["components"]] == ["BTC/USDT", "ETH/USDT"]
    evidence = _sample("coverage:BTC/USDT@4h", "BTC/USDT", ["open_interest", "volume"])
    assert evidence["fields"] == ["open_interest", "volume"]
    assert len(evidence["components"]) == 2
    evidence = _sample(f"aligned:iv:{pairs}@4h", pairs, ["iv_btc", "iv_eth"])
    assert all((m["source"], m["market"]) == ("deribit", "index") for m in evidence["markets"])
    assert [(m["pair"], m["index_currency"]) for m in evidence["markets"]] == [
        ("BTC/USDT", "BTC"), ("BTC/USDT", "ETH"), ("ETH/USDT", "BTC"), ("ETH/USDT", "ETH"),
    ]
