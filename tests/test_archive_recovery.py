"""Regression coverage for failed, interrupted and overlapping history imports."""

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pandas as pd
import pytest

from forven import data_manager as dm
from forven.binance_vision import BinanceVisionClient
from tests.test_binance_vision import _make_zip
from tests.test_research_universe import _metrics_zip


@pytest.mark.parametrize(("stream", "payload"), [
    ("ohlcv", b"<html>Service unavailable</html>"),
    ("basis", _make_zip("open_time,open,high,low,close,volume\n")),
    ("ohlcv", _make_zip("open_time,open,high,low,close,volume\n1735689600000,2,1,1,1,10\n")),
    ("basis", _make_zip("open_time,open,high,low,close,volume\n1735689600000,0,0,0,NaN,0\n")),
])
def test_scoped_history_rejects_invalid_archives(
    stream: str, payload: bytes, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = BinanceVisionClient()
    monkeypatch.setattr(client, "_fetch_zip_csv", lambda url: payload)
    start = pd.Timestamp("2025-01-01", tz="UTC")
    with pytest.raises(ValueError, match="archive"):
        client.history_interval("DOT-USDT", stream, "1h", start, start + pd.Timedelta(days=1), lambda: None)


def test_negative_basis_is_valid_history(monkeypatch: pytest.MonkeyPatch) -> None:
    client = BinanceVisionClient()
    payload = _make_zip("open_time,open,high,low,close,volume\n1735689600000,0,0,-0.01,-0.01,0\n")
    monkeypatch.setattr(client, "_fetch_zip_csv", lambda url: payload)
    start = pd.Timestamp("2025-01-01", tz="UTC")
    frame = client.history_interval("DOT-USDT", "basis", "1h", start, start + pd.Timedelta(days=1), lambda: None)
    assert frame["basis"].tolist() == [-0.01]


def test_scoped_metrics_distinguishes_bad_values_from_missing_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = BinanceVisionClient()
    path = tmp_path / "1h.parquet"
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(client, "probe_start_date", lambda *args: (2025, 1))

    def run(column: str) -> dict:
        body = _make_zip(f"create_time,{column}\n2025-01-01 01:05:00,garbled\n")
        monkeypatch.setattr(client, "_fetch_zip_csv", lambda url: body)
        return client.backfill_metrics(
            "DOT-USDT", ["1h"], oi_paths={"1h": path}, lsr_path=path, taker_path=path,
            save_fn=lambda *args: pytest.fail("unexpected write"), load_fn=lambda _: None,
            only="oi", interval=(start, start + timedelta(days=1)),
        )

    assert run("unrelated_column")["oi"] == 0
    with pytest.raises(ValueError, match="metrics archive"):
        run("sum_open_interest")


@pytest.mark.parametrize("interruption", ["outage", "time_budget"])
def test_bulk_metrics_resume_after_last_successful_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interruption: str,
) -> None:
    client = BinanceVisionClient()
    today = datetime.now(timezone.utc).date()
    days = [(today - timedelta(days=d)).isoformat() for d in (3, 2, 1)]
    monkeypatch.setattr(client, "probe_start_date", lambda *args: (today.year - 1, 1))
    stop = threading.Event()
    first_run = True
    requests: list[str] = []
    store: dict[Path, pd.DataFrame] = {}

    def fetch(url: str) -> bytes:
        day = url.split("metrics-")[-1].removesuffix(".zip")
        requests.append(day)
        if first_run and interruption == "outage" and len(requests) == 2:
            raise httpx.ReadTimeout("simulated outage")
        if first_run and interruption == "time_budget" and len(requests) == 1:
            stop.set()
        return _metrics_zip(datetime.fromisoformat(day).replace(tzinfo=timezone.utc))

    def save(frame: pd.DataFrame, path: Path, *_args: str) -> None:
        store[path] = frame

    def run() -> dict:
        return client.backfill_metrics(
            "DOT-USDT", ["1h"], oi_paths={"1h": tmp_path / "1h.parquet"},
            lsr_path=tmp_path / "lsr.parquet", taker_path=tmp_path / "taker.parquet",
            save_fn=save, load_fn=store.get, days_bound=3, cancel_event=stop,
        )

    monkeypatch.setattr(client, "_fetch_zip_csv", fetch)
    if interruption == "outage":
        with pytest.raises(httpx.ReadTimeout):
            run()
    else:
        run()
    assert len(store) == 3
    assert all(len(frame) == 4 for frame in store.values())
    first_run = False
    requests.clear()
    stop.clear()
    assert run() == {"oi": 8, "lsr": 8, "taker": 8}
    assert requests == days[1:]
    del store[tmp_path / "lsr.parquet"]
    assert run() == {"oi": 0, "lsr": 12, "taker": 0}
    assert all(len(frame) == 12 for frame in store.values())


def test_scoped_metrics_count_only_rows_committed_under_the_collector_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = BinanceVisionClient()
    path = tmp_path / "1h.parquet"
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(client, "probe_start_date", lambda *args: (2025, 1))
    monkeypatch.setattr(client, "_fetch_zip_csv", lambda url: _metrics_zip(start))
    lock = dm._get_stream_lock("oi::DOT-USDT::1h")
    writes = []

    def merge(frame: pd.DataFrame, *_args: object) -> int:
        # The scoped merge owns this non-reentrant lock and sees two new REST rows.
        assert not lock.locked()
        with lock:
            writes.append(len(frame))
            return len(frame) - 2

    result = client.backfill_metrics(
        "DOT-USDT", ["1h"], oi_paths={"1h": path}, lsr_path=path, taker_path=path,
        save_fn=merge, load_fn=lambda _: None, only="oi", interval=(start, start + timedelta(days=1)),
    )
    assert writes == [4]
    assert result == {"oi": 2, "lsr": 0, "taker": 0}


@pytest.mark.parametrize(("stream", "key"), [
    ("basis", "basis::DOT-USDT"),
    ("oi", "oi::DOT-USDT::1h"),
    ("long_short_ratio", "lsr::DOT-USDT"),
    ("taker_volume", "taker::DOT-USDT"),
    ("funding", "funding::DOT-USDT"),
])
def test_bulk_and_rest_collectors_serialize_writes(
    stream: str, key: str, tmp_path: Path,
) -> None:
    lock = dm._get_stream_lock(key)
    frame = pd.DataFrame({"timestamp": [pd.Timestamp("2025-01-01", tz="UTC")]})

    def save(*args: object) -> None:
        assert lock.locked()

    BinanceVisionClient._merge_and_save_stream(
        frame, tmp_path / "1h.parquet", stream, "DOT-USDT", save, lambda _: None,
    )


def test_time_budget_expiring_during_last_symbol_does_not_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = dm.DataManager()
    stop = threading.Event()

    def partial(*args: str, **kwargs: object) -> dict:
        stop.set()
        return {"metrics:oi": 4}

    monkeypatch.setattr(manager, "_backfill_metrics", partial)
    result = manager.backfill(symbol="DOT-USDT", streams=("oi",), cancel_event=stop)
    assert result == {"DOT-USDT": {"metrics:oi": 4}, "cancelled": True}
