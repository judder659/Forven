from contextlib import nullcontext
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from xml.sax.saxutils import escape

import httpx
import pandas as pd
import pytest

from forven import binance_vision as bv


@pytest.fixture(autouse=True)
def clear_start_cache():
    bv._bv_start_cache.clear()
    yield
    bv._bv_start_cache.clear()


def listing(keys: list[str]) -> httpx.Response:
    items = "".join(f"<Contents><Key>{escape(key)}</Key></Contents>" for key in keys)
    body = (
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        f"<KeyCount>{len(keys)}</KeyCount><IsTruncated>false</IsTruncated>{items}</ListBucketResult>"
    )
    return httpx.Response(200, text=body, request=httpx.Request("GET", bv._BV_LIST_BASE))


@pytest.mark.parametrize(("stream", "key", "expected"), [
    ("klines", "monthly/klines/1000PEPEUSDT/1h/1000PEPEUSDT-1h-2023-05.zip", (2023, 5)),
    ("premiumIndexKlines", "monthly/premiumIndexKlines/1000PEPEUSDT/1h/1000PEPEUSDT-1h-2023-05.zip", (2023, 5)),
    ("fundingRate", "monthly/fundingRate/1000PEPEUSDT/1000PEPEUSDT-fundingRate-2023-05.zip", (2023, 5)),
    ("openInterest", "daily/metrics/1000PEPEUSDT/1000PEPEUSDT-metrics-2023-05-07.zip", (2023, 5)),
])
def test_listing_finds_first_archive_in_one_request(monkeypatch, stream, key, expected):
    calls = []

    def get(url, **kwargs):
        calls.append(kwargs)
        return listing(["data/futures/um/" + key, "data/futures/um/" + key + ".CHECKSUM"])

    monkeypatch.setattr(bv.httpx, "get", get)
    client = bv.BinanceVisionClient()
    assert client.probe_start_date("1000PEPEUSDT", stream) == expected
    assert client.probe_start_date("1000PEPEUSDT", stream) == expected
    assert len(calls) == 1
    assert calls[0]["params"]["max-keys"] == 4


def test_empty_listing_is_confirmed_absent(monkeypatch):
    monkeypatch.setattr(bv.httpx, "get", lambda *a, **k: listing([]))
    assert bv.BinanceVisionClient().probe_start_date("UNKNOWN", "klines") is None


def test_failed_listing_does_not_poison_cache(monkeypatch):
    response = httpx.Response(503, request=httpx.Request("GET", bv._BV_LIST_BASE))
    monkeypatch.setattr(bv.httpx, "get", lambda *a, **k: response)
    with pytest.raises(httpx.HTTPStatusError):
        bv.BinanceVisionClient().probe_start_date("BTCUSDT", "klines")
    assert "BTCUSDT:klines:1h" not in bv._bv_start_cache


def test_unexpected_keys_are_not_treated_as_absent(monkeypatch):
    monkeypatch.setattr(bv.httpx, "get", lambda *a, **k: listing(["unrelated/archive.zip"]))
    with pytest.raises(ValueError, match="recognized"):
        bv.BinanceVisionClient().probe_start_date("BTCUSDT", "klines")
    assert not bv._bv_start_cache


def test_failed_premium_listing_is_retryable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from forven import data_manager as dm

    calls = []

    def read(url: str, **kwargs: object) -> httpx.Response:
        calls.append(url)
        if len(calls) == 1:
            return httpx.Response(503, request=httpx.Request("GET", url))
        return listing([])

    monkeypatch.setattr(dm, "BASIS_DIR", tmp_path)
    monkeypatch.setattr(bv.httpx, "get", read)
    manager = dm.DataManager()
    result = manager._backfill_basis("BTC-USDT", "BTCUSDT")
    assert "503" in result["basis_error"]
    assert not bv._bv_start_cache
    assert manager._backfill_basis("BTC-USDT", "BTCUSDT") == {}
    assert calls == [bv._BV_LIST_BASE] * 2


@pytest.mark.parametrize("status", [200, 429, 503])
def test_bad_funding_archive_is_reported_as_a_stream_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int,
) -> None:
    from forven import data_manager as dm

    last_month = datetime.now(timezone.utc).replace(day=1) - timedelta(days=1)
    monkeypatch.setattr(dm, "FUNDING_DIR", tmp_path)
    monkeypatch.setattr(bv.bv_client, "probe_start_date", lambda *_a, **_k: (last_month.year, last_month.month))
    monkeypatch.setattr(bv.httpx, "get", lambda url, **_kw: httpx.Response(
        status, content=b"invalid archive", request=httpx.Request("GET", url),
    ))
    result = dm.DataManager()._backfill_funding("BTC-USDT", "BTCUSDT")
    assert result.get("funding_error")
    assert not (tmp_path / "BTC-USDT/history.parquet").exists()


def test_retry_includes_a_missing_february(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.data_manager import DataManager

    monkeypatch.setattr(bv.bv_client, "probe_start_date", lambda *_a, **_k: (2026, 2))
    manager = DataManager()
    assert manager._needs_backfill(pd.Timestamp("2026-03-01", tz="UTC"), "BTCUSDT", "klines")
    assert not manager._needs_backfill(pd.Timestamp("2026-02-10", tz="UTC"), "BTCUSDT", "klines")


@pytest.mark.parametrize("stream", ["ohlcv", "basis"])
def test_backfill_keeps_the_row_saved_while_downloading(tmp_path: Path, stream: str) -> None:
    times = pd.date_range("2026-04-01", periods=2, tz="UTC", freq="h")
    column = "close" if stream == "ohlcv" else "basis"
    current = pd.DataFrame({"timestamp": times[1:], column: [42.0]})
    archive = pd.DataFrame({"timestamp": times, column: [40.0, 41.0]})
    writes = []

    def save(frame: pd.DataFrame, *_args: object) -> None:
        writes.append(frame)

    if stream == "ohlcv":
        count = bv.bv_client._merge_and_save_ohlcv(
            archive, "ETH-USDT", "1h", save, lambda *_: current, lambda *_: nullcontext(),
        )
    else:
        count = bv.bv_client._merge_and_save_stream(
            archive, tmp_path / "1h.parquet", stream, "ETH-USDT", save, lambda _: current,
        )
    assert count == 1
    assert writes[0][column].tolist() == [40.0, 42.0]


def test_retry_extends_from_the_interrupted_month(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import data
    from tests.test_binance_vision import _make_zip

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return cls(2026, 11, 1, tzinfo=tz)

    seen: list[int] = []
    saved = pd.DataFrame({"timestamp": [pd.Timestamp("2026-11-01", tz="UTC")], "close": [84.0]})

    def fetch(url: str, **kwargs: object) -> httpx.Response:
        month = int(url.removesuffix(".zip").rsplit("-", 1)[-1])
        seen.append(month)
        if month == 8 and seen.count(8) == 1:
            return httpx.Response(503, request=httpx.Request("GET", url))
        start = int(datetime(2026, month, 1, tzinfo=timezone.utc).timestamp() * 1000)
        buf = _make_zip(f"open_time,open,high,low,close,volume\n{start},1,2,1,2,7\n")
        return httpx.Response(200, content=buf, request=httpx.Request("GET", url))

    def save(frame: pd.DataFrame, *_args: object) -> None:
        nonlocal saved
        saved = frame

    def backfill() -> int:
        return bv.bv_client.backfill_ohlcv(
            "BTC-USDT", "1h", saved["timestamp"].min(), save, lambda *_: saved, lambda *_: nullcontext(),
        )

    monkeypatch.setattr(bv, "datetime", Clock)
    monkeypatch.setattr(data, "history_source", lambda: "binance")
    monkeypatch.setattr(bv.httpx, "get", fetch)
    monkeypatch.setattr(bv.bv_client, "probe_start_date", lambda *_a, **_k: (2026, 6))
    with pytest.raises(httpx.HTTPStatusError):
        backfill()
    assert seen == [10, 9, 8]
    assert backfill() == 3
    assert seen == [10, 9, 8, 8, 7, 6]
    assert saved["timestamp"].dt.month.tolist() == [6, 7, 8, 9, 10, 11]
    assert saved.iloc[-1]["close"] == 84.0


@pytest.mark.parametrize("message", ["archive listing unavailable", ""])
def test_candle_backfill_preserves_listing_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, message: str,
) -> None:
    from forven import data
    from forven.data_manager import DataManager

    series = tmp_path / "BTC-USDT"
    series.mkdir()
    (series / "1h.parquet").touch()
    monkeypatch.setattr(data, "DATA_DIR", tmp_path)
    monkeypatch.setattr(data, "load_parquet", lambda *args: None)
    manager = DataManager()

    def unavailable(*args: object) -> None:
        raise TimeoutError(message)

    monkeypatch.setattr(manager, "_needs_backfill", unavailable)
    assert manager._backfill_ohlcv("BTC-USDT", "BTCUSDT") == {
        "ohlcv:1h_error": message or "TimeoutError",
    }
