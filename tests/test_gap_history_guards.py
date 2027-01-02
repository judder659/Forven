"""Automatic archive recovery is confined to the assigned series and window."""

from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pandas as pd
import pytest

from forven import binance_vision, data, data_manager, db, system_pause
from forven.api_domains import data_ops
from forven.dataeng import collector, jobs
from tests.test_brain_missions import _gap_row
from tests.test_brain_missions import seeded_env as seeded_env

pytestmark = pytest.mark.usefixtures("seeded_env")


class ArchiveClock(datetime):
    @classmethod
    def now(cls, tz: timezone | None = None) -> datetime:
        now = datetime(2025, 3, 12, tzinfo=timezone.utc)
        return now.astimezone(tz) if tz else now.replace(tzinfo=None)


def _setup(monkeypatch: pytest.MonkeyPatch, stream: str, tf: str, path: Path) -> dict:
    def unexpected_get(*args: object, **kwargs: object) -> None:
        pytest.fail("The synthetic archive fixture received an unexpected provider request.")

    gap = _gap_row(f"DOT/USDT {tf} {stream} 2025-01-01 -> 2025-01-01")
    sid = f"{stream}:canonical:DOT-USDT:{tf}"
    row = SimpleNamespace(
        venue="canonical", stream=stream, refresher=stream, symbol="DOT-USDT", timeframe=tf,
        lane="binance-vision", frozen=False, delisted=False,
        file=SimpleNamespace(path=path, first_ms=1738368000000, source="binanceusdm", market="perp"),
    )
    snapshot = SimpleNamespace(by_id=lambda: {sid: row}, now=pd.Timestamp("2025-03-12", tz="UTC"))
    monkeypatch.setattr(collector, "get_snapshot", lambda **kw: snapshot)
    monkeypatch.setattr(collector, "collector_settings", lambda: {"enabled": True, "max_requests_per_minute": 100})
    monkeypatch.setattr(data, "history_source", lambda: "binance")
    monkeypatch.setattr(binance_vision, "datetime", ArchiveClock)
    monkeypatch.setattr(binance_vision.httpx, "get", unexpected_get)
    return {"series": sid, "gap": gap["id"], "version": gap["updated_at"],
            "start": "2025-01-01T00:00:00Z", "end": "2025-01-02T00:00:00Z"}


def _zip_csv(filename: str, csv: str) -> bytes:
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr(filename.removesuffix(".zip") + ".csv", csv)
    return buffer.getvalue()


def _funding_archive(filename: str, rows: list[tuple[str, float]]) -> bytes:
    csv = "calc_time,funding_interval_hours,last_funding_rate\n"
    for stamp, rate in rows:
        csv += f"{pd.Timestamp(stamp).value // 1_000_000},8,{rate}\n"
    return _zip_csv(filename, csv)


@pytest.mark.parametrize("stop", ["manual", "cancel"])
def test_funding_history_stops_before_checksum_or_write(
    stop: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "DOT-USDT" / "history.parquet"
    rows = pd.DataFrame({"timestamp": pd.to_datetime(["2025-02-01T00:00Z"]), "funding_rate": [.01]})
    data_manager._save_stream_parquet(rows, path, "funding", "DOT-USDT")
    original = path.read_bytes()
    request = _setup(monkeypatch, "funding", "8h", path)
    seen: list[str] = []
    cancelled = False

    def fetch(url: str) -> bytes:
        nonlocal cancelled
        filename = url.rsplit("/", 1)[1]
        seen.append(filename)
        if stop == "manual":
            system_pause.set_system_mode("manual")
        else:
            cancelled = True
        return _funding_archive(filename, [("2025-01-01T08:00Z", .03)])

    def check_cancel() -> None:
        if cancelled:
            raise jobs.JobCancelled("test cancellation")

    monkeypatch.setattr(binance_vision.bv_client, "_fetch_zip_csv", fetch)
    with pytest.raises(jobs.JobCancelled):
        data_ops._run_gap_history(request, SimpleNamespace(check_cancel=check_cancel))
    assert seen == ["DOTUSDT-fundingRate-2025-01.zip"]
    assert path.read_bytes() == original


@pytest.mark.parametrize("another_day", [False, True], ids=["before_write", "before_next_request"])
def test_scoped_metric_rechecks_freeze_before_next_action(
    another_day: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "1h.parquet"
    rows = pd.DataFrame({"timestamp": pd.to_datetime(["2025-02-01T00:00Z"]), "open_interest": [10.]})
    data_manager._save_stream_parquet(rows, path, "oi", "DOT-USDT")
    original = path.read_bytes()
    request = _setup(monkeypatch, "oi", "1h", path)
    if another_day:
        request["end"] = "2025-01-03T00:00:00Z"
    monkeypatch.setattr(binance_vision.bv_client, "probe_start_date", lambda *args: (2020, 10))
    seen: list[str] = []

    def fetch(url: str) -> bytes:
        filename = url.rsplit("/", 1)[1]
        seen.append(filename)
        db.kv_set(collector.FROZEN_KEY, {request["series"]: {"reason": "operator froze series"}})
        return _zip_csv(filename, "create_time,sum_open_interest\n2025-01-01 04:05:00,24\n")

    monkeypatch.setattr(binance_vision.bv_client, "_fetch_zip_csv", fetch)
    with pytest.raises(jobs.JobCancelled, match="no longer eligible"):
        data_ops._run_gap_history(request, SimpleNamespace(check_cancel=lambda: None))
    assert seen == ["DOTUSDT-metrics-2025-01-01.zip"]
    assert path.read_bytes() == original


@pytest.mark.parametrize("stream", ["funding", "ohlcv", "basis"])
def test_history_recovers_only_assigned_rows_and_keeps_existing_values(
    stream: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tf = "8h" if stream == "funding" else "1h"
    times = pd.to_datetime(["2025-01-01T08:00Z", "2025-02-01T00:00Z"])
    column = {"funding": "funding_rate", "ohlcv": "close", "basis": "basis"}[stream]
    current = pd.DataFrame({"timestamp": times, column: [1., 1.]})
    if stream == "ohlcv":
        monkeypatch.setattr(data, "DATA_DIR", tmp_path)
        path = data.parquet_path("DOT-USDT", tf)
        data.save_parquet(current.assign(open=1., high=1., low=1., volume=10.), "DOT-USDT", tf, "binanceusdm")
    else:
        path = tmp_path / "DOT-USDT" / "history.parquet"
        data_manager._save_stream_parquet(current, path, stream, "DOT-USDT")
    request = _setup(monkeypatch, stream, tf, path)
    seen: list[str] = []
    stamps = ["2025-01-01T00:00Z", "2025-01-01T08:00Z", "2025-01-02T00:00Z"]
    archive_rows = [(stamp, 3.) for stamp in stamps]
    archive_name = f"DOTUSDT-{'fundingRate' if stream == 'funding' else tf}-2025-01.zip"
    if stream == "funding":
        archive = _funding_archive(archive_name, archive_rows)
    else:
        csv = "open_time,open,high,low,close,volume\n"
        for stamp, close in archive_rows:
            csv += f"{pd.Timestamp(stamp).value // 1_000_000},{close},{close},{close},{close},10\n"
        archive = _zip_csv(archive_name, csv)

    def fetch(url: str) -> bytes:
        filename = url.rsplit("/", 1)[1]
        seen.append(filename)
        if filename == archive_name + ".CHECKSUM":
            return f"{sha256(archive).hexdigest()}  {archive_name}\n".encode()
        assert "/monthly/" in url and filename == archive_name
        return archive

    monkeypatch.setattr(binance_vision.bv_client, "_fetch_zip_csv", fetch)
    result = data_ops._run_gap_history(request, SimpleNamespace(check_cancel=lambda: None))
    assert result["results"]["DOT-USDT"] == {f"ohlcv:{tf}" if stream == "ohlcv" else stream: 1}
    assert seen == ([archive_name, archive_name + ".CHECKSUM"] if stream == "funding" else [archive_name])
    saved = pd.read_parquet(path).set_index("timestamp")[column]
    assert dict(saved) == {pd.Timestamp(stamps[0]): 3., times[0]: 1., times[1]: 1.}
