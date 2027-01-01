"""Keep the funding observation helpers independent of the trading runtime."""
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from forven import data, funding_observations, funding_review, market_data, venue_observations
from forven.dataeng import venue


def test_paper_funding_records_keep_the_review_format() -> None:
    assert funding_review.fingerprint is funding_observations.fingerprint
    assert funding_review.observation is funding_observations.observation
    assert funding_review.fingerprint({"b": 2, "a": 1}) == funding_review.fingerprint({"a": 1, "b": 2})
    record = funding_review.observation(100, 200, "TEST")
    assert datetime.fromisoformat(record.pop("observed_at")).tzinfo is not None
    assert record == {
        "version": 1, "asset": "TEST", "venue": "unknown", "required_from": "100",
        "required_until": "200", "method": "integrated_bars",
    }


def test_venue_collector_persists_snapshot_and_hourly_funding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(data, "data_root", lambda: tmp_path)
    monkeypatch.setattr(venue_observations, "_cache", {})
    monkeypatch.setattr(market_data, "post_hyperliquid_info", lambda payload: [
        {"universe": [{"name": "TEST"}]}, [{"markPx": "12.3", "funding": "0.0001", "openInterest": "300"}],
    ])
    assert venue.collect_hl_funding_snapshot() == {"assets": 1, "rows_added": 1, "failed": 0}
    path, = (tmp_path / "venue_context" / "hyperliquid").glob("*/*.parquet")
    snapshot = pd.read_parquet(path).iloc[0]
    stamp = int(path.stem)
    assert snapshot["timestamp"] == pd.Timestamp(stamp, unit="ms", tz="UTC")
    assert snapshot["asset"] == "TEST" and snapshot["mark_usd"] == 12.3
    assert venue_observations.context("mainnet", "TEST", stamp)["oi_units"] == 300
    assert venue_observations.context("mainnet", "TEST", stamp - 1) is None
    funding = pd.read_parquet(venue._hl_funding_path("TEST")).iloc[0]
    assert funding["funding_rate"] == snapshot["indicated_hourly_rate"] == 0.0001
    assert funding["timestamp"] == snapshot["timestamp"].floor("h")
