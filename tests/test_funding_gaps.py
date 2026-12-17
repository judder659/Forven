"""Partial months should not strand a strategy or make a missing cost look like zero."""
from __future__ import annotations

import hashlib
import io
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from forven import data_manager as dm
from forven.binance_vision import bv_client
from forven.funding_gaps import funding_gap_months, funding_gap_rows

_NOW = datetime(2025, 1, 7, tzinfo=timezone.utc)
_NAME = "BTCUSDT-fundingRate-2024-05"


def _series(dates: list[str], values: list[float] | None = None) -> pd.DataFrame:
    return pd.DataFrame({
        "timestamp": pd.to_datetime(dates, format="mixed", utc=True),
        "funding_rate": values if values is not None else [0.0001] * len(dates),
    })


def _archive(data: pd.DataFrame, name: str = _NAME) -> bytes:
    rows = ["calc_time,funding_interval_hours,last_funding_rate"]
    for stamp, rate in data.itertuples(index=False, name=None):
        rows.append(f"{stamp.value // 1_000_000},8,{rate}")
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as zf:
        zf.writestr(name + ".csv", "\n".join(rows))
    return result.getvalue()


def test_month_boundaries_and_millisecond_jitter() -> None:
    frame = _series(["2024-04-30 16:00:00.005", "2024-05-11 08:00:00.003", "2024-05-11 16:00"])
    assert funding_gap_months(frame, _NOW) == [(2024, 5)]
    assert funding_gap_months(frame, datetime(2024, 5, 15, tzinfo=timezone.utc)) == []
    assert not funding_gap_months(frame.iloc[1:], _NOW)
    assert not funding_gap_months(None, _NOW)
    cross_year = _series(["2023-12-31 08:00", "2024-02-01 08:00"])
    assert funding_gap_months(cross_year, _NOW) == [(2023, 12), (2024, 1), (2024, 2)]


def test_fast_schedule_gap_requires_evidence_on_both_sides() -> None:
    short = _series(["2024-05-01 00:00", "2024-05-01 04:00", "2024-05-01 12:00", "2024-05-01 16:00"])
    assert funding_gap_months(short, _NOW) == [(2024, 5)]
    switch = short.copy()
    switch.loc[3, "timestamp"] = pd.Timestamp("2024-05-01 20:00Z")
    assert not funding_gap_months(switch, _NOW)


@pytest.mark.parametrize("bad", ["duplicate", "rate", "month", "infinite", "wrong_time", "same_hour"])
def test_unverified_observations_never_overwrite_local_funding(bad: str) -> None:
    local = _series(["2024-05-01", "2024-05-01 16:00"])
    archive = _series(["2024-05-01", "2024-05-01 08:00", "2024-05-01 16:00"])
    if bad == "duplicate":
        archive.loc[1, "timestamp"] = archive.loc[0, "timestamp"]
    if bad == "rate":
        archive.loc[0, "funding_rate"] = 0
    if bad == "month":
        archive.loc[0, "timestamp"] = pd.Timestamp("2024-04-30 16:00Z")
    if bad == "infinite":
        archive.loc[1, "funding_rate"] = float("inf")
    if bad == "wrong_time":
        archive.loc[1, "timestamp"] += pd.Timedelta(minutes=2)
    if bad == "same_hour":
        archive.loc[0, "timestamp"] += pd.Timedelta(milliseconds=1)
    with pytest.raises(ValueError):
        funding_gap_rows(local, archive, 2024, 5)


def test_older_and_current_tail_observations_are_excluded() -> None:
    local = _series(["2024-05-02", "2024-05-02 16:00"])
    archive = _series(["2024-05-01", "2024-05-02 08:00", "2024-05-02 16:00", "2024-05-03"])
    assert funding_gap_rows(local, archive, 2024, 5).timestamp.tolist() == [pd.Timestamp("2024-05-02 08:00Z")]


@pytest.mark.parametrize("fault", ["checksum", "file", "conflict", "missing", "partial", None])
def test_history_job_repairs_only_proven_gaps_and_keeps_concurrent_fills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None,
) -> None:
    path = tmp_path / "BTC-USDT" / "history.parquet"
    monkeypatch.setattr(dm, "FUNDING_DIR", tmp_path)
    monkeypatch.setattr(bv_client, "probe_start_date", lambda *a, **k: (2024, 4))
    original = _series(["2024-04-30 16:00", "2024-05-02"])
    dm._save_stream_parquet(original, path, "funding", "BTC-USDT")
    archive = _series(["2024-05-01", "2024-05-01 08:00", "2024-05-01 16:00", "2024-05-02"],
                      [0.0, -0.0002, 0.0002, 1 if fault == "conflict" else 0.0001])
    if fault == "partial":
        archive = archive.iloc[1:]
    payload = _archive(archive, "other" if fault == "file" else _NAME)
    calls = []

    def fetch(url: str) -> bytes | None:
        calls.append(url)
        if url.endswith(".CHECKSUM"):
            digest = hashlib.sha256(payload).hexdigest() if fault != "checksum" else "00" * 32
            return f"{digest}  {_NAME}.zip\n".encode()
        assert url.endswith(f"/BTCUSDT/{_NAME}.zip")
        if fault == "missing":
            return None
        if fault is None:
            # An incremental collection finishes while the archive is in flight.
            with dm._get_stream_lock("funding::BTC-USDT"):
                dm._combine_and_save(original, _series(["2024-05-02 08:00"]), path,
                                     stream="funding", symbol="BTC-USDT")
        return payload

    monkeypatch.setattr(bv_client, "_fetch_zip_csv", fetch)
    manager = dm.DataManager()
    summary = manager.backfill("BTC-USDT", streams=("funding",))["BTC-USDT"]
    actual = pd.read_parquet(path)
    assert "funding_skip_reason" not in summary
    if fault:
        assert summary["funding_gaps_remaining"] == ["2024-05"]
        if fault == "partial":
            assert summary["funding"] == 2
            assert len(actual) == 4
        else:
            assert summary["funding_error"] and not summary["funding"]
            pd.testing.assert_frame_equal(actual, original, check_dtype=False)
        return
    assert summary == {"funding": 3, "funding_gap_rows": 3}
    assert actual.funding_rate.tolist() == [0.0001, 0.0, -0.0002, 0.0002, 0.0001, 0.0001]
    assert not funding_gap_months(actual, _NOW)
    assert manager.backfill("BTC-USDT", streams=("funding",))["BTC-USDT"] == {"funding_skip_reason": "already_current"}
    assert len(calls) == 2
