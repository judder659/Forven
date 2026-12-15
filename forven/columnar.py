"""Preserve timestamp units and zones across pandas, Arrow and DuckDB."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pandas as pd

if TYPE_CHECKING:
    import duckdb
    import pyarrow as pa


def frame_to_arrow(frame: pd.DataFrame) -> pa.Table:
    """Build a columnar snapshot without a pandas row index.

    PyArrow's pandas bridge reads Series.values, which drops the timezone
    and is deprecated for zoned timestamps in pandas 3.1. Supply UTC instants
    explicitly and keep each zone and resolution in the Arrow schema.
    """
    import pyarrow as pa

    zoned = {name: dtype for name, dtype in frame.dtypes.items() if isinstance(dtype, pd.DatetimeTZDtype)}
    if not zoned:
        return pa.Table.from_pandas(frame, preserve_index=False)

    utc = frame.copy(deep=False)
    for name in zoned:
        utc[name] = frame[name].dt.tz_convert(None)
    schema = pa.Schema.from_pandas(utc, preserve_index=False)
    for name, dtype in zoned.items():
        index = schema.get_field_index(name)
        field = schema.field(index).with_type(pa.timestamp(dtype.unit, tz=dtype.tz))
        schema = schema.set(index, field)
    return pa.Table.from_pandas(utc, schema=schema, preserve_index=False)


def duckdb_frame(result: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Read zoned results without DuckDB's deprecated inplace pandas conversions."""
    # DuckDB 1.1 predates to_arrow_table and is still supported.
    arrow = getattr(result, "to_arrow_table", None)
    table = arrow() if arrow is not None else result.fetch_arrow_table()
    return table.to_pandas()
