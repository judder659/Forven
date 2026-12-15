"""Calendar boundaries must preserve version-one backtest evidence."""

from pathlib import Path

import pandas as pd
import pytest

from forven.dataeng import fingerprint


@pytest.mark.filterwarnings("error::DeprecationWarning:forven.dataeng.fingerprint")
def test_window_hashes_keep_utc_edges_and_leap_day(tmp_path: Path) -> None:
    path = tmp_path / "bars.parquet"
    times = pd.to_datetime([
        "2023-12-31 23:59:59.998", "2023-12-31 23:59:59.999", "2024-01-01 00:00:00.000",
        "2024-02-29 23:59:59.999", "2024-03-01 00:00:00.000", "2024-03-01 00:00:00.001",
    ], utc=True)
    pd.DataFrame({
        "timestamp": times, "open": 3.0, "high": 5.0, "low": 1.0,
        "close": range(6), "volume": 42.0,
    }).to_parquet(path, index=False)
    # Recorded before making the calendar unit explicit. The bars one
    # millisecond outside either end must not contribute to the digest.
    assert fingerprint._window_hashes([path], "2023-12-31T19:59:59.999-04:00", times[-2]) == {
        "2023-12": "2f43a421d2fee76fc5b4202a27a3d328",
        "2024-01": "79cbea952ad53d4633101f583f3361bb",
        "2024-02": "6d4b5b4d229f582962bcf373f951c860",
        "2024-03": "fc4a28cf74bbde8404682b6a3c30eeb6",
    }
    assert fingerprint._month_bounds_ms("2024-02") == (1706745600000, 1709251199999)
