"""The data viewer and research tools must read the same bars as a replay."""

from pathlib import Path

import pandas as pd
import pytest

from forven import data


@pytest.mark.parametrize("before", [None, "2025-01-01T04:00:00Z"])
def test_latest_bars_and_metadata_resolve_tail_restatements_before_limiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: str | None,
) -> None:
    monkeypatch.setattr(data, "DATA_DIR", tmp_path)
    symbol, timeframe = "ETH-USDT", "1h"
    frame = pd.DataFrame({
        "timestamp": pd.date_range("2025-01-01", periods=7, freq="h", tz="UTC"),
        "open": 100.0, "close": 100.0, "low": 99.0, "high": 101.0, "volume": 50.0,
    })
    data.save_parquet(frame.iloc[:6], symbol, timeframe, source="binanceusdm")
    # The tail can overlap the main file across a compaction or interrupted rewrite.
    tail = frame.iloc[2:].copy()
    tail["close"] = 100.5
    data._write_lake_parquet(tail, data.tail_path(symbol, timeframe), symbol=symbol,
                             timeframe=timeframe, source="binanceusdm")

    expected = data.read_lake_frame(symbol, timeframe)
    assert expected is not None
    if before is not None:
        expected = expected[expected["timestamp"] < pd.Timestamp(before)]
    # A full load would hide bugs in the windowed query and defeat pagination.
    monkeypatch.setattr(data, "load_parquet", lambda *args, **kwargs: pytest.fail("unexpected full load"))
    page = data.dataset_ohlcv(symbol, timeframe, limit=3, before=before)
    assert page["source"] == "binanceusdm"
    assert page["row_count"] == len(expected)
    assert pd.Timestamp(page["start"]) == expected.timestamp.iloc[0]
    assert pd.Timestamp(page["end"]) == expected.timestamp.iloc[-1]
    actual = pd.DataFrame.from_records(page["data"])
    actual["timestamp"] = pd.to_datetime(actual["timestamp"], utc=True).astype("datetime64[ns, UTC]")
    pd.testing.assert_frame_equal(actual, expected.tail(3).reset_index(drop=True))


@pytest.mark.parametrize("unit", ["ms", "us", "ns"])
def test_gap_scan_uses_actual_arrow_timestamp_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unit: str,
) -> None:
    monkeypatch.setattr(data, "DATA_DIR", tmp_path)
    symbol, timeframe = "ETH-USDT", "1h"
    path = data.parquet_path(symbol, timeframe)
    path.parent.mkdir()
    stamps = pd.date_range("2025-01-01", periods=5, freq="h", tz="UTC").as_unit(unit)
    # Legacy recoveries can include out-of-order rows and duplicate bars.
    pd.DataFrame({"timestamp": stamps[[4, 1, 0, 1, 3]]}).to_parquet(path)
    expected = stamps[[0, 1, 3, 4]].as_unit("ms").asi8.tolist()
    assert data._stored_timestamps_ms(symbol, timeframe) == expected
    missing_ms = int(stamps[2].timestamp() * 1000)
    assert data.scan_ohlcv_gaps(symbol, timeframe) == [
        {"start_ms": missing_ms, "end_ms": missing_ms, "missing_bars": 1},
    ]
