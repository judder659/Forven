"""Alignment recovery queues only the missing collector series."""

from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from forven import data, db, runtime_worker
from forven.agents import tools_core
from forven.dataeng import collector, lake
from forven.research_missions import gap_alignment, gap_resolution as gaps
from tests.test_brain_missions import _gap_row
from tests.test_brain_missions import seeded_env as seeded_env

pytestmark = pytest.mark.usefixtures("seeded_env")


@pytest.mark.parametrize(
    ("failure", "eligible", "expected"),
    [
        ("native", True, "funding:canonical:ETH-USDT:8h"),
        ("native-disappeared", True, "funding:canonical:ETH-USDT:8h"),
        ("target", True, "ohlcv:canonical:ETH-USDT:4h"),
        ("target-disappeared", True, "ohlcv:canonical:ETH-USDT:4h"),
        ("native", False, None),
        ("target", False, None),
        ("unattributed", True, None),
    ],
)
def test_alignment_only_queues_its_missing_prerequisite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, eligible: bool, expected: str | None,
) -> None:
    gap = _gap_row("Check funding from 2025-01-01 through 2025-01-01", ["funding_rate"])
    reference = "aligned:funding:BTC/USDT,ETH/USDT@4h"
    version = gap["updated_at"]
    db.kv_set(gaps.key(gap["id"]), gaps.changed(
        {"version": version, "plan_version": version, "plan": {"sources": [reference]}},
        "pending", "Check both markets.", 0,
    ))

    existing = tmp_path / "history.parquet"
    pd.DataFrame({
        "timestamp": pd.date_range("2024-12-31T16:00Z", periods=4, freq="8h"),
        "funding_rate": [0.01, 0.02, 0.03, 0.04],
    }).to_parquet(existing)

    def native(symbol: str, timeframe: str, *, stream: str) -> SimpleNamespace | None:
        assert (timeframe, stream) == ("8h", "funding")
        if symbol == "ETH-USDT" and failure == "native":
            return None
        path = tmp_path / "removed.parquet" if symbol == "ETH-USDT" and failure == "native-disappeared" else existing
        return SimpleNamespace(path=path, rows=4, source="fixture", market="perp")

    def bars(symbol: str, timeframe: str, *, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
        assert timeframe == "4h"
        if symbol == "ETH-USDT" and failure == "target-disappeared":
            raise FileNotFoundError("Target bars disappeared after lookup.")
        stamps = pd.date_range(start, end, freq=timeframe)
        if symbol == "ETH-USDT" and failure == "target":
            stamps = stamps[:-1]
        return pd.DataFrame({"timestamp": stamps})

    def queue_item(stream: str, symbol: str, timeframe: str, *, venue: str = "canonical") -> SimpleNamespace:
        return SimpleNamespace(row=SimpleNamespace(
            id=f"{stream}:{venue}:{symbol}:{timeframe}", stream=stream, symbol=symbol,
            timeframe=timeframe, venue=venue, frozen=False, delisted=False,
        ))

    ether_native = queue_item("funding", "ETH-USDT", "8h")
    ether_target = queue_item("ohlcv", "ETH-USDT", "4h")
    items = [
        queue_item("funding", "BTC-USDT", "8h"),
        queue_item("funding", "ETH-USDT", "4h"),
        queue_item("ohlcv", "ETH-USDT", "1h"),
        queue_item("ohlcv", "ETH-USDT", "4h", venue="another-venue"),
        ether_native,
        ether_target,
    ]
    if not eligible:
        items.remove(ether_native if failure == "native" else ether_target)

    jobs: list[dict] = []
    monkeypatch.setattr(collector, "collector_settings", lambda: {"enabled": True})
    monkeypatch.setattr(collector, "get_snapshot", lambda: None)
    monkeypatch.setattr(collector, "build_queue", lambda _: items)
    monkeypatch.setattr(collector, "submit_refresh", lambda **job: jobs.append(job) or {"id": "dj-fixture"})
    monkeypatch.setattr(tools_core, "_mission_cutoff", lambda: None)
    monkeypatch.setattr(lake, "find_series", native)
    monkeypatch.setattr(data, "read_lake_frame", bars)
    if failure == "unattributed":
        def missing(*args: object) -> dict:
            raise FileNotFoundError("Cannot identify the failed series.")

        monkeypatch.setattr(gap_alignment, "inspect", missing)

    runtime_worker._process_data_gaps()
    status = db.kv_get(gaps.key(gap["id"]))
    if expected is None:
        assert not jobs
        assert status["status"] == "operator"
        assert "No eligible automatic refresh" in status["reason"]
        assert not status.get("attempts")
    else:
        assert [job["series"] for job in jobs] == [[expected]]
        assert jobs[0]["mode"] == "queue"
        assert status["status"] == "collecting" and status["job_id"] == "dj-fixture"
