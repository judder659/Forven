"""Audit native observations against real closed target bars without altering the lake."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any

from forven.dataeng.enrichment_policy import enrichment_max_age_seconds, source_stamp
from forven.research_missions import gap_windows, mission_evidence

IV_REFERENCE = re.compile(r"index:(BTC|ETH)@1h")
NATIVE = {"iv": "1h", "funding": "8h", "ls_ratio": "1h", "basis": "1h", "taker": "1h", "liquidations": "1h"}
REFERENCE = re.compile(
    r"aligned:(iv|funding|ls_ratio|basis|taker|liquidations):([A-Z0-9]{1,18}/USDT(?:,[A-Z0-9]{1,18}/USDT){0,2})@([1-9]\d{0,3}[mhd])"
)


class MissingSeries(FileNotFoundError):
    """An alignment failed on one exact prerequisite series."""

    def __init__(self, message: str, *, stream: str, pair: str, timeframe: str) -> None:
        super().__init__(message)
        self.reference = f"index:{pair}@1h" if stream == "iv" else f"series:{stream}:{pair}@{timeframe}"


def provenance(file: Any, symbol: str, stream: str, data: Any) -> dict:
    """Report recorded identity separately from the market implied by a verified writer."""
    import pyarrow.parquet as parquet

    source, market = file.source, file.market
    result = {"source": source, "market": market}
    if not getattr(file, "path", None):
        return result
    metadata = parquet.read_schema(file.path).metadata or {}
    stamped = {key: metadata.get(f"forven_{key}".encode(), b"").decode() for key in ("symbol", "stream", "market")}
    stamped["source"] = (source_stamp(metadata) or b"").decode()
    if stream == "iv" and metadata.get(b"forven_source") and not stamped["source"]:
        result["source_warning"] = "Legacy DVOL writer stamped Binance USD-M. Actual venue unverified."
    aliases = {"iv": "dvol", "taker": "taker_volume", "ls_ratio": "long_short_ratio"}
    if (stamped["symbol"] and stamped["symbol"].replace("/", "-") != symbol
            or stamped["stream"] and stamped["stream"] not in (stream, aliases.get(stream))
            or stamped["source"] and stamped["source"] != source
            or stamped["market"] and stamped["market"] != market):
        raise ValueError("Series identity conflicts with the requested symbol, stream or venue.")
    if stamped["symbol"] and stamped["source"]:
        result["recorded_symbol"] = stamped["symbol"]
        result["recorded_stream"] = stamped["stream"] or None
        if stamped["market"]:
            result["market_basis"] = "parquet metadata"
        elif (source == "binanceusdm" and stamped["stream"]
              and stream in {"funding", "oi", "basis", "taker", "ls_ratio"} and symbol.endswith("-USDT")):
            result["market"] = data.market_for_source(source)
            result["market_basis"] = "Forven source mapping from stamped Binance USD-M derivative series"
        if result["market"] == "perp" and source == "binanceusdm" and symbol.endswith("-USDT"):
            result["canonical_instrument"] = symbol.replace("-", "/") + ":USDT"
            result["identity_limit"] = "Local canonical identifier. No independent exchange or historical route attestation."
    return result


def inspect(source: str, row: sqlite3.Row, data: Any, lake: Any, cutoff: Any, fields: dict) -> dict:
    import pandas as pd

    match = REFERENCE.fullmatch(source)
    if not match:
        raise ValueError("Invalid alignment request.")
    stream, pair_names, tf = match.groups()
    pairs = pair_names.split(",")
    if len(pairs) != len(set(pairs)):
        raise ValueError("Aligned evidence requires distinct markets.")
    step = pd.Timedelta(milliseconds=data._timeframe_to_ms(tf))
    start, end, window = gap_windows.bounds(row, step, cutoff, diagnostic=True)
    requested = {str(name).lower() for name in json.loads(row["missing_fields"])}
    columns = sorted(requested or (fields[stream] - {"liq_imbalance"}))
    if not set(columns) <= fields[stream]:
        raise ValueError("The native feed cannot supply all requested fields.")
    targets = pd.date_range(start, end, freq=step, inclusive="left")
    if len(targets) < 2 or len(targets) > mission_evidence.MAX_BARS:
        raise ValueError("Invalid target bar count.")
    return {
        "timeframe": tf,
        "first_open": start.isoformat(),
        "end_exclusive": end.isoformat(),
        "window": window,
        "stream": stream,
        "fields": columns,
        "markets": [
            _market(pair, tf, stream, group, targets, data, lake)
            for pair in pairs
            for group in ([[field] for field in columns] if stream == "iv" else [columns])
        ],
        "limits": "Only the latest observation available at each target bar open. No bucket sums, "
        "interpolation or zero fill. This does not establish historical strategy routing, "
        "a backtest result or coverage outside this window.",
    }


def legacy_evidence(evidence: dict) -> dict:
    """Reproduce the historical projection of the same matched observations."""
    fields = ("pair", "native", "source", "market", "bars", "native_rows", "distinct_readings",
              "first_available", "last_available", "max_age_seconds", "last", "minimum", "maximum", "digest")
    return {
        **evidence,
        "markets": [{field: market[field] for field in fields} for market in evidence["markets"]],
    }


def _market(pair: str, tf: str, stream: str, columns: list[str], targets: Any, data: Any, lake: Any) -> dict:
    import numpy as np
    import pandas as pd
    import pyarrow.parquet as parquet

    target_symbol = data.symbol_to_fs(pair)
    native = NATIVE[stream]
    native_series = {"stream": stream, "pair": pair, "timeframe": native}
    symbol = target_symbol
    if stream == "iv":
        # The same two index feeds enrich every target. Never look up a coin's own IV as a proxy.
        symbol = {"iv_btc": "BTC", "iv_eth": "ETH"}[columns[0]]
        native_series["pair"] = symbol
        file = lake.find_series(symbol, native, stream=stream, venue="deribit:index")
    else:
        file = lake.find_series(symbol, native, stream=stream)
    if not file or file.rows < 2:
        raise MissingSeries(f"No native {native} {stream} observations for {pair}.", **native_series)
    if file.rows > mission_evidence.MAX_BARS:
        raise ValueError("Native feed exceeds the bounded read size.")
    try:
        bars = data.read_lake_frame(target_symbol, tf, start=targets[0], end=targets[-1])
    except FileNotFoundError:
        bars = None
    if bars is None or not pd.DatetimeIndex(pd.to_datetime(bars["timestamp"], utc=True)).as_unit("ns").equals(
        targets.as_unit("ns")
    ):
        raise MissingSeries(f"Incomplete {tf} target bars for {pair}.", stream="ohlcv", pair=pair, timeframe=tf)
    try:
        schema = parquet.read_schema(file.path)
        if not {"timestamp", *columns} <= set(schema.names):
            raise ValueError("Native feed lacks requested columns.")
        age = pd.Timedelta(seconds=enrichment_max_age_seconds(file.path, columns))
        # Funding at the actual print time. Hourly aggregates are observable only at bucket close.
        shift = pd.Timedelta(0) if stream == "funding" else pd.Timedelta(hours=1)
        low, high = targets[0] - age - shift, targets[-1] - shift
        if not getattr(schema.field("timestamp").type, "tz", None):
            low, high = low.tz_localize(None), high.tz_localize(None)
        frame = pd.read_parquet(
            file.path,
            columns=["timestamp", *columns],
            filters=[("timestamp", ">=", low.to_pydatetime()), ("timestamp", "<=", high.to_pydatetime())],
        )
    except FileNotFoundError as exc:
        raise MissingSeries(f"No native {native} {stream} observations for {pair}.", **native_series) from exc
    stamps = pd.to_datetime(frame["timestamp"], utc=True).astype("datetime64[ns, UTC]")
    if frame.empty or stamps.isna().any() or not stamps.is_monotonic_increasing or not stamps.is_unique:
        raise MissingSeries(f"No clean native history for {pair}.", **native_series)
    # Check coverage on the publication grid, but never round an actual publication time down for a join.
    buckets = stamps.dt.floor(native)
    if (
        not buckets.diff().iloc[1:].eq(pd.Timedelta(native)).all()
        or not np.isfinite(frame[columns].astype(float)).all().all()
    ):
        raise MissingSeries(f"Missing, duplicate or invalid native observations for {pair}.", **native_series)
    available = stamps + shift
    joined = pd.merge_asof(
        pd.DataFrame({"bar": targets.as_unit("ns")}),
        frame[columns].assign(available=available),
        left_on="bar",
        right_on="available",
        tolerance=age,
        direction="backward",
    )
    missing = int(joined["available"].isna().sum())
    if missing:
        raise MissingSeries(f"{missing} of {len(targets)} bars lack a timely {stream} reading for {pair}.", **native_series)
    if stream == "iv" and (frame[columns].astype(float) <= 0).any().any():
        raise ValueError("Implied volatility must be positive.")
    if stream == "liquidations" and not all(
        (joined[c].ne(0) if c == "liq_imbalance" else joined[c].gt(0)).any() for c in columns
    ):
        raise ValueError("No positive liquidation observations in the matched sample.")
    return {
        "pair": pair,
        "native": native,
        **provenance(file, symbol, stream, data),
        **({
            "index_currency": symbol,
            "catalog_venue": file.venue,
            "identity_limit": (
                "Stored source differs from the Deribit catalog. Local field coverage only. Venue unverified."
                if file.source and file.source.lower() not in {"deribit", "deribit:index"}
                else "Local DVOL file only. The catalog path does not verify the publication venue."
            ),
        } if stream == "iv" else {}),
        "bars": len(targets),
        "first_bar_open": joined["bar"].iloc[0].isoformat(),
        "last_bar_open": joined["bar"].iloc[-1].isoformat(),
        "matched_bars": len(joined) - missing,
        "unmatched_bars": missing,
        "null_counts": joined[columns].isna().sum().to_dict(),
        "future_observations": int((joined["available"] > joined["bar"]).sum()),
        "availability_delay_seconds": shift.total_seconds(),
        "allowed_age_seconds": age.total_seconds(),
        "native_rows": len(frame),
        "distinct_readings": joined["available"].nunique(),
        "first_available": joined["available"].iloc[0].isoformat(),
        "last_available": joined["available"].iloc[-1].isoformat(),
        "max_age_seconds": (joined["bar"] - joined["available"]).dt.total_seconds().max().item(),
        "last": joined[columns].iloc[-1].to_dict(),
        "minimum": joined[columns].min().to_dict(),
        "maximum": joined[columns].max().to_dict(),
        "digest": hashlib.sha256(pd.util.hash_pandas_object(joined, index=False).values.tobytes()).hexdigest(),
    }
