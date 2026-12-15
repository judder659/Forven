"""Round-trip trading inputs with the same instants and units across storage adapters."""

from datetime import timedelta, timezone
from pathlib import Path
import warnings

import duckdb
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from forven.columnar import duckdb_frame, frame_to_arrow


def test_zoned_columns_keep_units_and_offsets_without_mutating_input(tmp_path: Path) -> None:
    ticks = pd.date_range("2026-01-01", periods=3, freq="h", tz="UTC").astype("datetime64[ns, UTC]")
    source = pd.DataFrame({
        "timestamp": ticks + pd.Timedelta(nanoseconds=37),
        "observed_at": ticks.as_unit("us").tz_convert(timezone(timedelta(hours=-4))),
        "count": pd.array([1, None, 3], dtype="Int64"),
    })
    source.loc[1, "observed_at"] = pd.NaT
    original = source.copy()
    path = tmp_path / "roundtrip.parquet"
    with warnings.catch_warnings():
        warnings.simplefilter("error", FutureWarning)
        warnings.simplefilter("error", DeprecationWarning)
        table = frame_to_arrow(source)
        pq.write_table(table, path)

    assert table.schema.field("timestamp").type == pa.timestamp("ns", tz="UTC")
    assert table.schema.field("observed_at").type == pa.timestamp("us", tz="-04:00")
    assert b"pandas" in table.schema.metadata
    pd.testing.assert_frame_equal(source, original)
    pd.testing.assert_frame_equal(pd.read_parquet(path), source)


def test_duckdb_returns_the_same_utc_instants_on_both_arrow_apis() -> None:
    with duckdb.connect(":memory:") as conn:
        conn.execute("SET TimeZone='UTC'")
        result = conn.execute("SELECT TIMESTAMPTZ '2026-01-01 00:01:02.003004-04:00' AS stamp")
        frame = duckdb_frame(result)

    class LegacyReader:
        def fetch_arrow_table(self) -> pa.Table:
            return frame_to_arrow(frame)

    assert frame["stamp"].iloc[0] == pd.Timestamp("2026-01-01T04:01:02.003004Z")
    pd.testing.assert_frame_equal(duckdb_frame(LegacyReader()), frame)
