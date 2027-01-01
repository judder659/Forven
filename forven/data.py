"""Data manager backend utilities for dataset cataloging and ingestion."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import pandas as pd
from forven.columnar import frame_to_arrow
from forven.dataeng.download_pages import CheckpointError, DownloadPages
from forven.symbol_mapping import detect_asset_class

try:
    import pyarrow as pa
    import pyarrow.parquet as pq
except Exception:  # pragma: no cover - optional local dependency
    pa = None
    pq = None

from forven.config import FORVEN_DB, FORVEN_HOME

try:
    from forven.preflight import load_ccxt

    ccxt = load_ccxt()
except Exception:  # pragma: no cover - handled at runtime
    ccxt = None


log = logging.getLogger("forven.data")


def _resolve_data_dir() -> Path:
    """Pick where OHLCV parquets live.

    Packaged installs set `FORVEN_HOME` env var (Tauri's `backend.rs` points it
    at `%LOCALAPPDATA%\\Forven\\`). In that case we use
    `$FORVEN_HOME/data/ohlcv/` so data persists across app updates and stays
    inside a user-writable directory.

    Local dev keeps the historical repo-relative `<repo>/data/ohlcv/` path so
    years of accumulated datasets continue to load without migration. An
    explicit `FORVEN_DATA_DIR` env var overrides both, for tests or custom
    setups.
    """
    override = os.environ.get("FORVEN_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    if os.environ.get("FORVEN_HOME"):
        return FORVEN_HOME / "data" / "ohlcv"
    return Path(__file__).resolve().parent.parent / "data" / "ohlcv"


DATA_DIR = _resolve_data_dir()


def data_root() -> Path:
    """Shared base directory for ALL market-data streams (ohlcv, funding, oi,
    derivatives, macro).

    Returns the parent under which every stream lives so they share one root and
    honor FORVEN_HOME in packaged installs. This fixes the prior split-brain where
    OHLCV honored FORVEN_HOME but funding/OI/derivatives/macro hardcoded a
    repo-relative dir — so a packaged install silently enriched strategies from an
    empty/stale lake (funding=0/oi=0) with no error.
    """
    override = os.environ.get("FORVEN_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser().parent
    if os.environ.get("FORVEN_HOME"):
        return FORVEN_HOME / "data"
    return Path(__file__).resolve().parent.parent / "data"
CHUNK_LIMIT = 1000
CATALOG_CACHE_TTL_SECONDS = 30
MARKET_CACHE_TTL_SECONDS = 3600
MARKET_FAILURE_TTL_SECONDS = 60

TIMEFRAME_MS: dict[str, int] = {
    "1m": 60_000,
    "3m": 180_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "45m": 2_700_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "6h": 21_600_000,
    "8h": 28_800_000,
    "12h": 43_200_000,
    "1d": 86_400_000,
    "3d": 259_200_000,
    "1w": 604_800_000,
    "1M": 2_592_000_000,
}

DATA_SOURCES: list[dict[str, Any]] = [
    {
        "id": "ccxt",
        "name": "CCXT",
        "description": "Exchange data via CCXT unified API",
        "asset_types": ["crypto", "spot"],
        "available": True,
        "requires_key": False,
    },
    {
        "id": "binance",
        "name": "Binance Direct",
        "description": "Direct Binance market data (via CCXT adapter)",
        "asset_types": ["crypto", "spot"],
        "available": True,
        "requires_key": False,
    },
    {
        "id": "yahoo",
        "name": "Yahoo Finance",
        "description": "Equities and ETF historical data",
        "asset_types": ["equity", "etf"],
        "available": False,
        "requires_key": False,
    },
    {
        "id": "ibkr",
        "name": "Interactive Brokers",
        "description": "Broker feed for multi-asset data",
        "asset_types": ["equity", "futures", "forex", "options"],
        "available": False,
        "requires_key": False,
        "requires_tws": True,
    },
    {
        "id": "polygon",
        "name": "Polygon.io",
        "description": "Multi-asset market data (stocks, forex, crypto, indices)",
        "asset_types": ["stock", "forex", "crypto", "index"],
        "available": True,
        "requires_key": True,
    },
    {
        "id": "csv",
        "name": "CSV Upload",
        "description": "Upload and map OHLCV data from CSV files",
        "asset_types": ["any"],
        "available": True,
        "requires_key": False,
    },
]

_catalog_cache_lock = threading.Lock()
_catalog_cache: dict[str, Any] = {"expires_at": 0.0, "datasets": []}
_catalog_scan_lock = threading.Lock()

# Coverage matrix entries are derived from parquet *footer metadata* (row count +
# timestamp column statistics) rather than by loading whole timestamp columns. The
# matrix rescans every stored series on each page visit; loading tens of millions
# of timestamps held the GIL long enough to starve the single-worker event loop
# and drop the live WebSocket. We cache each entry by (mtime_ns, size) so repeat
# visits and unchanged series cost only a stat() call.
_coverage_cache_lock = threading.Lock()
_coverage_cache: dict[str, tuple[int, int, dict[str, Any] | None]] = {}

_exchange_cache_lock = threading.Lock()
_exchange_cache: dict[str, Any] = {}

_market_cache_lock = threading.Lock()
_market_cache: dict[str, dict[str, Any]] = {}

_write_locks_guard = threading.Lock()
_write_locks: dict[str, threading.Lock] = {}

_KNOWN_ETF_TICKERS = {
    "ARKK",
    "DIA",
    "EEM",
    "GLD",
    "HYG",
    "IEF",
    "IWM",
    "IVV",
    "QQQ",
    "SLV",
    "SPY",
    "TLT",
    "VEA",
    "VGT",
    "VTI",
    "VOO",
    "VXUS",
    "XLE",
    "XLF",
    "XLK",
    "XLI",
    "XLV",
    "XLY",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _ensure_ccxt() -> None:
    if ccxt is None:
        raise RuntimeError("ccxt is not installed")


def _using_pyarrow() -> bool:
    return pa is not None and pq is not None


def _require_pyarrow_for_lake():
    """SECURITY (P3.5 / audit L7): the OHLCV lake is parquet. NEVER fall back to
    ``pd.read_pickle`` / ``to_pickle`` — a planted pickle file deserializes into
    arbitrary code execution, and (per ``forven.dataeng.revisions``) the lake must
    never be a pickle source. ``pyarrow`` is a hard dependency (pyproject.toml), so a
    missing pyarrow is a broken install, not a supported mode: fail closed."""
    raise RuntimeError(
        "pyarrow is required for OHLCV lake I/O; refusing the insecure pickle "
        "fallback (P3.5 — a malicious pickle would execute arbitrary code)"
    )


def _timeframe_to_ms(timeframe: str) -> int:
    normalized = str(timeframe or "").strip()
    if normalized in TIMEFRAME_MS:
        return TIMEFRAME_MS[normalized]
    if len(normalized) < 2:
        raise ValueError(f"Unsupported timeframe: {timeframe}")
    unit = normalized[-1]
    try:
        count = int(normalized[:-1])
    except Exception as exc:  # pragma: no cover
        raise ValueError(f"Unsupported timeframe: {timeframe}") from exc
    if count <= 0:
        raise ValueError(f"Unsupported timeframe: {timeframe}")
    unit_map = {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000, "M": 2_592_000_000}
    if unit not in unit_map:
        raise ValueError(f"Unsupported timeframe: {timeframe}")
    return count * unit_map[unit]


def _as_utc_timestamp(series: pd.Series) -> pd.Series:
    ts = pd.to_datetime(series, errors="coerce", utc=True)
    return ts


def _to_iso(value: Any) -> str | None:
    if value is None:
        return None
    try:
        ts = pd.Timestamp(value)
    except Exception:
        return None
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    return ts.isoformat().replace("+00:00", "Z")


def _to_ms(value: Any) -> int:
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    return int(ts.timestamp() * 1000)


def parse_since_to_ms(value: str | None) -> int | None:
    if value is None:
        return None
    parsed = str(value).strip()
    if not parsed:
        return None
    if parsed.isdigit():
        numeric = int(parsed)
        # If value appears to be seconds, convert to ms.
        return numeric * 1000 if numeric < 10_000_000_000 else numeric
    try:
        dt = datetime.fromisoformat(parsed.replace("Z", "+00:00"))
    except Exception as exc:
        raise ValueError(f"invalid since value: {value}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def symbol_to_ccxt(symbol: str) -> str:
    from forven.dataeng.identity import to_ccxt

    return to_ccxt(symbol, source="binance", market="spot", split_bare=False)


def symbol_to_fs(symbol: str) -> str:
    from forven.dataeng.identity import to_fs

    return to_fs(symbol, source="binance", market="spot", split_bare=False)


def classify_dataset_asset_class(symbol: str, source: str | None = None) -> str:
    normalized_symbol = symbol_to_fs(symbol)
    normalized_source = str(source or "").strip().lower()
    upper_symbol = normalized_symbol.upper()

    if upper_symbol in _KNOWN_ETF_TICKERS:
        return "etf"

    if normalized_source in {"ccxt", "binance", "binance-vision"}:
        return "crypto"

    detected = detect_asset_class(symbol)
    asset_class = getattr(detected, "value", str(detected))
    if asset_class == "index" and upper_symbol in _KNOWN_ETF_TICKERS:
        return "etf"
    return asset_class


def dataset_market_type(asset_class: str) -> str:
    normalized = str(asset_class or "").strip().lower()
    if normalized in {"stock", "etf"}:
        return "equity"
    return normalized or "unknown"


def _assert_safe_dataset_component(label: str, comp: str) -> str:
    """P3.1: a dataset path component must not be able to escape DATA_DIR. ``timeframe``
    is interpolated into the filename raw, and ``symbol_to_fs`` (to_fs) only swaps
    ``/``/``_``→``-`` + uppercases — it does NOT strip ``..``, ``\\`` or ``:`` — so a
    crafted symbol/timeframe is a path-traversal write-/read-anywhere primitive (CSV
    upload, dataset read). Reject separators / traversal / leading dots; a single dot in
    the middle (e.g. ``BRK.B``) stays allowed."""
    comp = str(comp or "").strip()
    if (
        not comp
        or len(comp) > 64
        or comp.startswith(".")
        or comp in (".", "..")
        or any(bad in comp for bad in ("/", "\\", "..", ":", "\x00"))
    ):
        raise ValueError(f"invalid dataset {label}: {comp!r}")
    return comp


def parquet_path(symbol: str, timeframe: str) -> Path:
    fs_symbol = _assert_safe_dataset_component("symbol", symbol_to_fs(symbol))
    tf = _assert_safe_dataset_component("timeframe", timeframe)
    # Hard backstop: even if a component slips past the charset checks, resolve() and
    # assert the final path stays under DATA_DIR before any read/write touches it.
    # Anchor both operations to a single canonical root. On Windows a
    # concurrent first download can create the previously missing directories
    # under a junction or short-name alias between two resolutions.
    root = DATA_DIR.resolve()
    path = (root / fs_symbol / f"{tf}.parquet").resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"dataset path escapes the data directory: {symbol!r}/{timeframe!r}")
    return path


# ---------------------------------------------------------------------------
# Hot-tail storage (append without whole-file rewrite)
#
# Every series is COLD file + optional TAIL sidecar:
#   data/ohlcv/{SYMBOL}/{tf}.parquet        — the bulk of the series (immutable
#                                             between compactions)
#   data/ohlcv/{SYMBOL}/{tf}.parquet.tail   — small parquet taking all
#                                             incremental appends
#
# Appending N new closed bars costs O(N + len(tail)) instead of O(series):
# previously EVERY keep-alive/catch-up append re-read and re-wrote the whole
# parquet (the "~4 min CPU for ~20 bars" catch-up cost and the single-worker
# WebSocket starvation both trace to that rewrite). The tail folds into the
# cold file when it exceeds TAIL_COMPACT_ROWS (or via compact_series()).
#
# Naming is deliberate: "*.parquet.tail" does NOT match the "*.parquet" globs
# used by the catalog scan, orphan scan and backfill discovery, so the tail
# can never be mistaken for a standalone series. All reads inside this module
# go through read_lake_frame(), which merges cold+tail (tail wins on duplicate
# timestamps). Invariants preserved at this new write boundary: closed-bar-
# only, OHLC sanity quarantine, fsync-then-rename, per-series lock.
# ---------------------------------------------------------------------------

TAIL_COMPACT_ROWS = 5000

# Which MARKET a source's bars come from. Stamped as parquet metadata
# (forven_market) on every write so the spot/futures provenance of a series is
# visible to tooling. The spot venues are what get_exchange() configures
# (defaultType spot); Hyperliquid is the perp execution venue.
_SOURCE_MARKET = {
    "binance": "spot",
    "ccxt": "spot",
    "polygon": "spot",
    "binanceusdm": "perp",
    "binance-vision": "perp",
    "okx": "spot",
    "bybit": "spot",
    "coinbase": "spot",
    "kraken": "spot",
    "hyperliquid": "perp",
    "csv": "unknown",
}

# The canonical research series (ohlcv/{SYM}/{tf}) belongs to ONE venue family:
# Binance USD-M perps (REST and Binance Vision history), with Binance spot only
# for bases that have no perp ("ccxt" is the legacy stamp of Binance-via-CCXT
# writes). Every other source writes a separate venue series
# (ohlcv/source={src}/market={mkt}/{SYM}/{tf}) via save_venue_frame, unless
# Binance lists neither a perp nor a spot market for the pair — then there is no
# canonical data to protect and that source may own the canonical path.
CANONICAL_SOURCES = frozenset({"binanceusdm", "binance-vision", "binance", "ccxt"})


# Where the canonical research series is downloaded from. "binance" (the
# default) keeps the Binance family above. An install that cannot reach Binance
# (a geo-blocked region) picks another deep-history venue in Settings > Data
# engine; downloads and refreshes that ask for the default "binance" then go to
# that venue, and its bars own the canonical series. A stored series from another
# family is still refused (_enforce_series_venue), so venues never mix in a file.
HISTORY_SOURCES = ("binance", "okx", "bybit")


def history_source() -> str:
    """The configured canonical-history venue ("binance" unless changed)."""
    try:
        from forven.dataeng.settings import load_data_engine_settings

        source = str(load_data_engine_settings().history_source or "binance").strip().lower()
    except Exception:
        return "binance"
    return source if source in HISTORY_SOURCES else "binance"


def _effective_exchange(exchange_id: str | None) -> str:
    """The exchange a fetch actually calls: the default "binance" is replaced by
    the configured history source; anything else is honoured as given."""
    source = str(exchange_id or "binance").strip().lower() or "binance"
    return history_source() if source == "binance" else source


def market_for_source(source: str) -> str:
    return _SOURCE_MARKET.get(str(source or "").strip().lower(), "unknown")


def _source_family(source: str | None) -> str:
    normalized = str(source or "").strip().lower()
    return "binance" if normalized in CANONICAL_SOURCES else normalized


class LakeVenueRefused(RuntimeError):
    """A write would splice another venue's bars into a stored canonical series
    (and relabel it) — plan F1. Other venues are stored as venue series."""


_market_mismatch_logged: set[str] = set()


def _enforce_series_venue(symbol: str, timeframe: str, incoming_source: str) -> None:
    """Refuse a write into a stored canonical series whose stamp is from another
    venue family (plan F1: an OKX/Kraken download used to overwrite overlapping
    Binance-perp bars and restamp the whole file). Unstamped files and writes
    from the stored family pass.

    Inside the canonical family a market change (Binance spot <-> USD-M perp) is
    surfaced once per series per process, not refused: a spot-fallback base that
    gets a perp listing switches sources, and refusing would stop that series.
    The reconcile tool (scripts/reconcile_market_mix.py) is the fix for those."""
    path = parquet_path(symbol, timeframe)
    if not path.exists():
        return
    try:
        keyvals = pq.read_metadata(path).metadata or {}
    except Exception:
        return  # an unreadable file fails closed in the shrink guard instead
    stored_source = (keyvals.get(b"forven_source") or b"").decode("utf-8", errors="ignore")
    if not stored_source:
        return
    if _source_family(stored_source) != _source_family(incoming_source):
        raise LakeVenueRefused(
            f"Refusing to write {incoming_source} bars into the canonical {symbol_to_fs(symbol)} {timeframe} "
            f"series (stored from {stored_source}); other venues are kept as separate venue series"
        )
    stored_market = (keyvals.get(b"forven_market") or b"").decode("utf-8", errors="ignore")
    incoming = market_for_source(incoming_source)
    if stored_market in ("", "unknown") or stored_market == incoming:
        return
    key = f"{symbol_to_fs(symbol)}::{timeframe}"
    if key in _market_mismatch_logged:
        return
    _market_mismatch_logged.add(key)
    log.warning(
        "MARKET SPLICE: %s %s stored as %s but incoming write is %s (source=%s) — "
        "series mixes venues; run scripts/reconcile_market_mix.py",
        symbol, timeframe, stored_market, incoming, incoming_source,
    )
    _log_data_action(
        "market_mismatch",
        f"Market splice on {symbol_to_fs(symbol)} {timeframe}: stored {stored_market}, incoming {incoming}",
        level="warning",
        symbol=symbol_to_fs(symbol),
        timeframe=timeframe,
        stored_market=stored_market,
        incoming_market=incoming,
        source=incoming_source,
    )


def get_dataset_market(symbol: str, timeframe: str) -> str | None:
    """Recorded market (spot/perp/unknown) of a stored series from the parquet
    ``forven_market`` metadata; None when absent (pre-stamping files)."""
    try:
        path = parquet_path(symbol, timeframe)
        if not path.exists():
            return None
        if _using_pyarrow():
            keyvals = pq.read_metadata(path).metadata or {}
            raw = keyvals.get(b"forven_market")
            return raw.decode("utf-8", errors="ignore") if raw else None
        _require_pyarrow_for_lake()
    except Exception:
        return None


def tail_path(symbol: str, timeframe: str) -> Path:
    return Path(str(parquet_path(symbol, timeframe)) + ".tail")


def _replace_with_retry(tmp: "Path | str", path: "Path | str", *, attempts: int = 5) -> None:
    """os.replace with backoff for Windows share-violation races.

    A concurrent READER holding the target without FILE_SHARE_DELETE (pyarrow/
    DuckDB scans from the backend, or a UI download) makes os.replace fail
    with WinError 5 — transiently. Retry briefly; re-raise when it persists.
    """
    last_exc: Exception | None = None
    for attempt in range(max(1, attempts)):
        try:
            os.replace(str(tmp), str(path))
            return
        except PermissionError as exc:
            last_exc = exc
            time.sleep(0.2 * (attempt + 1))
    raise last_exc  # type: ignore[misc]


def _footer_bounds(path: Path) -> tuple[int, int | None, int | None]:
    """(row_count, min_ts_ms, max_ts_ms) for one parquet, from footer statistics
    only; falls back to a single-column load when statistics are absent.
    Raises on an unreadable file (callers must not mistake corrupt for empty)."""
    if not _using_pyarrow():
        _require_pyarrow_for_lake()
    metadata = pq.read_metadata(path)
    rows = int(metadata.num_rows or 0)
    if rows == 0:
        return 0, None, None
    names = list(metadata.schema.names)
    if "timestamp" in names:
        ts_idx = names.index("timestamp")
        mins: list[Any] = []
        maxes: list[Any] = []
        for rg in range(metadata.num_row_groups):
            stats = getattr(metadata.row_group(rg).column(ts_idx), "statistics", None)
            if stats is None or not getattr(stats, "has_min_max", False):
                mins = []
                maxes = []
                break
            mins.append(stats.min)
            maxes.append(stats.max)
        if mins and maxes:
            min_ts = _as_utc_timestamp(pd.Series(mins)).dropna().sort_values()
            max_ts = _as_utc_timestamp(pd.Series(maxes)).dropna().sort_values()
            if len(min_ts) and len(max_ts):
                return rows, _to_ms(min_ts.iloc[0]), _to_ms(max_ts.iloc[-1])
    series = pq.read_table(path, columns=["timestamp"]).to_pandas()["timestamp"]
    ts = _as_utc_timestamp(pd.Series(series)).dropna().sort_values()
    if not len(ts):
        return rows, None, None
    return rows, _to_ms(ts.iloc[0]), _to_ms(ts.iloc[-1])


def _utc_bound(value: object | None) -> pd.Timestamp | None:
    if value is None:
        return None
    ts = pd.Timestamp(value)
    if pd.isna(ts):
        raise ValueError(f"not a timestamp: {value!r}")
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def _read_parquet_window(
    path: Path, start: pd.Timestamp | None, end: pd.Timestamp | None, *, with_membership: bool = False,
) -> pd.DataFrame:
    """One lake file, row groups outside [start, end] skipped by a pyarrow
    filter when the timestamp column supports it (callers mask exactly)."""
    if not _using_pyarrow():
        _require_pyarrow_for_lake()
    filters = []
    if start is not None:
        filters.append(("timestamp", ">=", start))
    if end is not None:
        filters.append(("timestamp", "<=", end))
    table = None
    if filters:
        try:
            table = pq.read_table(path, filters=filters)
        except (pa.ArrowInvalid, pa.ArrowNotImplementedError, pa.ArrowTypeError, TypeError, ValueError):
            pass  # a legacy file whose timestamp column cannot be compared: read whole
    if table is None:
        table = pq.read_table(path)
    frame = table.to_pandas()
    if with_membership:
        from forven.dataeng.revisions import decode_membership

        return decode_membership(frame, table.schema.metadata or {})
    return frame


def _mask_window(frame: pd.DataFrame, start: pd.Timestamp | None, end: pd.Timestamp | None) -> pd.DataFrame:
    if frame is None or (start is None and end is None) or frame.empty:
        return frame
    keep = pd.Series(True, index=frame.index)
    if start is not None:
        keep &= frame["timestamp"] >= start
    if end is not None:
        keep &= frame["timestamp"] <= end
    return frame[keep].reset_index(drop=True)


def read_lake_frame(
    symbol: str,
    timeframe: str,
    *,
    start: object | None = None,
    end: object | None = None,
    with_membership: bool = False,
) -> pd.DataFrame | None:
    """Raw cold+tail merged read of a stored series (normalized; tail wins on
    duplicate timestamps), optionally limited to bars in [start, end]
    (inclusive, naive = UTC). No data-engine delegation, no as_of — this is the
    storage primitive both the legacy read path and the DataHub build on.
    Returns None when neither file exists; raises on a corrupt file."""
    return read_lake_files(
        parquet_path(symbol, timeframe), tail_path(symbol, timeframe),
        start=start, end=end, with_membership=with_membership,
    )


def read_lake_files(
    cold: Path, tail: Path, *, start: object | None = None, end: object | None = None,
    with_membership: bool = False,
) -> pd.DataFrame | None:
    """Use the same merge rules for an explicitly selected lake directory."""
    start_ts, end_ts = _utc_bound(start), _utc_bound(end)
    frames: list[pd.DataFrame] = []
    for path in (cold, tail):
        if path.exists():
            frames.append(_read_parquet_window(path, start_ts, end_ts, with_membership=with_membership))
    if not frames:
        return None
    # concat order [cold, tail] + keep-last dedup in _normalize_ohlcv_frame
    # makes tail rows win over a (crash-window) duplicate in cold.
    non_empty = [frame for frame in frames if not frame.empty] or [frames[0]]
    merged = non_empty[0] if len(non_empty) == 1 else pd.concat(non_empty, ignore_index=True)
    result = _mask_window(_normalize_ohlcv_frame(merged, with_membership=with_membership), start_ts, end_ts)
    if with_membership:
        result.attrs["history_floor_ns"] = max(frame.attrs.get("history_floor_ns", 0) for frame in frames)
    return result


@contextmanager
def _staged_parquet(path: Path, table: pa.Table) -> Iterator[Path]:
    """Keep a private, flushed staging file beside the destination until publication."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    staged = Path(filename)
    try:
        with os.fdopen(fd, "wb") as handle:
            pq.write_table(table, handle, compression="zstd")
            handle.flush()
            os.fsync(handle.fileno())
        yield staged
    finally:
        staged.unlink(missing_ok=True)


def _write_lake_parquet(
    frame: pd.DataFrame,
    path: Path,
    *,
    symbol: str,
    timeframe: str,
    source: str,
    market: str | None = None,
    extra_meta: dict[bytes, bytes] | None = None,
    record_revisions: bool = False,
    prior: pd.DataFrame | None = None,
    append: bool = False,
) -> None:
    """Atomic parquet write with forven metadata + fsync-then-rename."""
    if not _using_pyarrow():
        _require_pyarrow_for_lake()
    from forven.dataeng.revisions import record_membership
    from forven.storage_archive.store import sync_directory

    observed_at = _now_iso()
    stamped, history_meta = record_membership(
        frame, prior, observed_at, append=append, record_revisions=record_revisions,
    )
    table = frame_to_arrow(stamped)
    meta = dict(table.schema.metadata or {})
    meta.update(
        {
            b"forven_source": str(source).encode("utf-8"),
            b"forven_market": str(market or market_for_source(source)).encode("utf-8"),
            b"forven_symbol": symbol_to_fs(symbol).encode("utf-8"),
            b"forven_timeframe": str(timeframe).encode("utf-8"),
            b"forven_updated_at": observed_at.encode("utf-8"),
        }
    )
    meta.update(extra_meta or {})
    meta.update(history_meta)
    table = table.replace_schema_metadata(meta)
    with _staged_parquet(path, table) as staged:
        if record_revisions:
            from forven.dataeng.revisions import preserve_restatements

            with preserve_restatements(symbol, timeframe, frame, prior=prior, staged=staged, observed_at=observed_at):
                _replace_with_retry(staged, path)
        else:
            _replace_with_retry(staged, path)
        sync_directory(path.parent)


def _append_bars_locked(
    symbol: str,
    timeframe: str,
    new_frame: pd.DataFrame,
    *,
    source: str = "ccxt",
) -> int | None:
    """Append strictly-newer closed bars to the tail sidecar. Caller MUST hold
    the dataset lock (this does not take it — the lock is not reentrant).

    Returns rows appended, or None when the fast path does not apply and the
    caller must fall back to the full load→merge→save path: no cold file yet,
    or any new row overlaps stored data (an overlap can be a RESTATEMENT whose
    prior value must be captured by the revision log on the full path).
    """
    from forven.dataeng.revisions import revision_write_lock

    # Full replacements also hold this lock through tail removal. Ingestion
    # can run in a different process from the worker replacing the cold file.
    with revision_write_lock(symbol, timeframe):
        return _publish_tail(symbol, timeframe, new_frame, source)


def _publish_tail(symbol: str, timeframe: str, new_frame: pd.DataFrame, source: str) -> int | None:
    cold = parquet_path(symbol, timeframe)
    if not cold.exists():
        return None
    _enforce_series_venue(symbol, timeframe, source)
    _require_ohlcv_volume(new_frame)
    frame = _normalize_ohlcv_frame(new_frame)
    frame = _reject_invalid_ohlc(frame, symbol, timeframe)
    frame = _drop_unclosed_bars(frame, _timeframe_to_ms(timeframe), int(time.time() * 1000))
    if frame is None or frame.empty:
        return 0

    tail = tail_path(symbol, timeframe)
    last_ms: int | None = None
    _, _, cold_last = _footer_bounds(cold)
    last_ms = cold_last
    tail_frame: pd.DataFrame | None = None
    if tail.exists():
        tail_frame = _read_parquet_window(tail, None, None, with_membership=True)
        _, _, tail_last = _footer_bounds(tail)
        if tail_last is not None:
            last_ms = max(last_ms or 0, tail_last) or tail_last

    if last_ms is None:
        return None  # unreadable/empty cold bounds — take the safe full path
    first_new_ms = _to_ms(frame["timestamp"].iloc[0])
    if first_new_ms <= last_ms:
        return None  # overlap/restatement — full path captures revisions

    if tail_frame is not None and not tail_frame.empty:
        combined = _normalize_ohlcv_frame(pd.concat([tail_frame, frame], ignore_index=True))
    else:
        combined = frame
    _write_lake_parquet(
        combined, tail, symbol=symbol, timeframe=timeframe, source=source, prior=tail_frame, append=True,
    )
    _invalidate_catalog_cache()

    if len(combined) >= TAIL_COMPACT_ROWS:
        _compact_series_locked(symbol, timeframe, source=source)
    return len(frame)


def append_bars(symbol: str, timeframe: str, new_frame: pd.DataFrame, *, source: str = "ccxt") -> int | None:
    """Public locked wrapper around the tail append. See _append_bars_locked."""
    with _get_dataset_lock(symbol, timeframe):
        return _append_bars_locked(symbol, timeframe, new_frame, source=source)


def _compact_series_locked(symbol: str, timeframe: str, *, source: str | None = None) -> bool:
    """Fold the tail into the cold file. Caller must hold the dataset lock.
    Returns True when a compaction ran."""
    tail = tail_path(symbol, timeframe)
    if not tail.exists():
        return False
    merged = read_lake_frame(symbol, timeframe)
    if merged is None or merged.empty:
        return False
    resolved_source = source or get_dataset_source(symbol, timeframe) or "ccxt"
    # save_parquet clears the tail after the cold replace.
    save_parquet(merged, symbol, timeframe, source=resolved_source)
    return True


def compact_series(symbol: str, timeframe: str) -> bool:
    """Fold a series' tail sidecar into its cold file (no-op without a tail)."""
    from forven.dataeng.revisions import revision_write_lock

    with _get_dataset_lock(symbol, timeframe), revision_write_lock(symbol, timeframe):
        return _compact_series_locked(symbol, timeframe)


def _data_engine_read_enabled() -> bool:
    try:
        from forven.dataeng.settings import load_data_engine_settings

        return bool(load_data_engine_settings().enabled)
    except Exception:
        return False


def _dataset_lock_key(symbol: str, timeframe: str) -> str:
    return f"{symbol_to_fs(symbol)}::{str(timeframe).strip()}"


def _get_dataset_lock(symbol: str, timeframe: str) -> threading.Lock:
    key = _dataset_lock_key(symbol, timeframe)
    with _write_locks_guard:
        lock = _write_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _write_locks[key] = lock
        return lock


def _normalize_ohlcv_frame(df: pd.DataFrame, *, with_membership: bool = False) -> pd.DataFrame:
    required = ["timestamp", "open", "high", "low", "close", "volume"]
    if df is None:
        return pd.DataFrame(columns=required)
    frame = df.copy()
    for col in required:
        if col not in frame.columns:
            frame[col] = 0.0 if col != "timestamp" else pd.NaT
    # Pin ns resolution: pandas>=2 preserves the parquet us resolution on read,
    # so a raw-parquet read and a DuckDB/hub read otherwise return different
    # timestamp dtypes for the SAME series (parity break + merge_asof key
    # mismatches downstream).
    frame["timestamp"] = _as_utc_timestamp(frame["timestamp"]).astype("datetime64[ns, UTC]")
    for col in ("open", "high", "low", "close", "volume"):
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    frame = frame.dropna(subset=["timestamp", "open", "high", "low", "close", "volume"])
    if with_membership:
        from forven.dataeng.revisions import FIRST_SEEN

        required.append(FIRST_SEEN)
    frame = frame[required]
    frame = frame.drop_duplicates(subset=["timestamp"], keep="last")
    frame = frame.sort_values("timestamp")
    frame = frame.reset_index(drop=True)
    return frame


class AsOfReconstructionError(RuntimeError):
    """A point-in-time (``as_of``) read could not reconstruct the values in
    force at the pinned time. Raised instead of returning the latest values
    (plan F4): a pinned verdict must never be silently scored on today's data."""


def load_parquet(
    symbol: str,
    timeframe: str,
    *,
    as_of: object | None = None,
    start: object | None = None,
    end: object | None = None,
    columns: list[str] | tuple[str, ...] | None = None,
) -> pd.DataFrame | None:
    """Read a stored OHLCV series.

    ``start``/``end`` limit the read to bars in [start, end] (inclusive, naive =
    UTC) and ``columns`` projects to timestamp + those columns; the result
    equals the full read masked to the window. Callers that only need a window
    pass it — the lake holds multi-million-row 1m series.

    With ``as_of=T`` the series is reconstructed to the values that were in force at
    time ``T`` from the append-only revision log (point-in-time / T1.6); ``as_of=None``
    (default) returns the latest values, byte-identical to the legacy read. as_of is
    opt-in PER CALL — live/scanner reads never pass it, so only a backtest that
    explicitly pins a time reads historically (a global pin would corrupt live reads).
    A reconstruction failure raises ``AsOfReconstructionError``."""
    if _data_engine_read_enabled():
        try:
            from forven.dataeng.hub import get_data_hub

            return get_data_hub().candles(symbol, timeframe, start=start, end=end, columns=columns, as_of=as_of)
        except AsOfReconstructionError:
            raise
        except Exception as exc:
            # Loud: a persistent hub failure means engine-on reads silently
            # degrade to the legacy path and the two can drift unnoticed.
            log.warning("DataHub candle read failed for %s %s; falling back to legacy parquet read: %s", symbol, timeframe, exc)

    if not _using_pyarrow():
        path = parquet_path(symbol, timeframe)
        if path.exists():
            with path.open("rb") as fh:
                if fh.read(4) == b"PAR1":
                    raise RuntimeError(
                        "pyarrow is required to read parquet-backed OHLCV datasets in this environment"
                    )
            _require_pyarrow_for_lake()
        return None
    if as_of is None:
        frame = read_lake_frame(symbol, timeframe, start=start, end=end)
    else:
        from forven.dataeng.revisions import read_pinned_candles

        frame = read_pinned_candles(symbol, timeframe, as_of, start=start, end=end)
    if frame is None:
        return None
    if columns is not None:
        wanted = ["timestamp", *[str(c) for c in columns if str(c) != "timestamp" and str(c) in frame.columns]]
        frame = frame[wanted].reset_index(drop=True)
    return frame


class LakeShrinkRefused(RuntimeError):
    """A full-replace save would have destroyed stored history (HARDEN-DATA-OPS)."""


# How far a full save may walk the stored bounds back before it reads as
# destruction rather than a normal merge. TRAILING is 1 bar because
# _drop_unclosed_bars legitimately removes a previously-persisted forming
# candle. LEADING allows the larger of 3 bars (the _reject_invalid_ohlc
# quarantine trimming a bad head row) or 0.5% of the stored span, so a long
# series is never refused over a handful of rows — while the failure this
# guards (years of history replaced by one fetch window) is always refused.
_SHRINK_GUARD_TRAILING_BARS = 1
_SHRINK_GUARD_LEADING_BARS = 3
_SHRINK_GUARD_LEADING_FRACTION = 0.005


def _stored_series_bounds(symbol: str, timeframe: str) -> tuple[int | None, int | None]:
    """(first_ms, last_ms) across cold+tail read from parquet FOOTERS only.

    Raises if a stored file exists but cannot be read — that IS the condition
    this guard exists for, so it must fail closed rather than report "absent".
    """
    first_ms: int | None = None
    last_ms: int | None = None
    for candidate in (parquet_path(symbol, timeframe), tail_path(symbol, timeframe)):
        if not candidate.exists():
            continue
        _, lo, hi = _footer_bounds(candidate)
        if lo is not None:
            first_ms = lo if first_ms is None else min(first_ms, lo)
        if hi is not None:
            last_ms = hi if last_ms is None else max(last_ms, hi)
    return first_ms, last_ms


def _guard_series_shrink(symbol: str, timeframe: str, out: pd.DataFrame) -> pd.DataFrame | None:
    """Refuse destructive replacements and return the prior frame for revision capture.

    HARDEN-DATA-OPS (lake-overwrite-on-unreadable-read). save_parquet is
    REPLACEMENT semantics — it rewrites cold and unlinks the tail — and every
    production caller hands it ``merge_and_dedup(current, fetched)``. So a frame
    that no longer covers the stored range means ``current`` came back empty
    when it should not have: historically an unreadable cold parquet was
    swallowed by ``except Exception: current = None``, and the next write
    replaced years of OHLCV with one fetch window, unlinked the tail, and left
    only a DEBUG line behind. Every backtest and live signal is scored on this
    lake, and there is no undo — so the write is refused here as a backstop even
    though the read sites now propagate their exceptions too.

    ``allow_shrink=True`` is for the deliberate rebuild tools (they take their
    own backup first); nothing on the ingestion path may set it.
    """
    first_ms, last_ms = _stored_series_bounds(symbol, timeframe)
    if first_ms is None or last_ms is None:
        # An explicitly emptied series still carries its reconstruction floor.
        return read_lake_frame(symbol, timeframe, with_membership=True)
    if out is None or out.empty:
        raise LakeShrinkRefused(
            f"Refusing to replace stored {symbol} {timeframe} series with an EMPTY frame"
        )
    tf_ms = max(1, int(_timeframe_to_ms(timeframe)))
    new_first = _to_ms(out["timestamp"].iloc[0])
    new_last = _to_ms(out["timestamp"].iloc[-1])
    stored_bars = max(1.0, (last_ms - first_ms) / tf_ms)
    lost_leading = (new_first - first_ms) / tf_ms
    lost_trailing = (last_ms - new_last) / tf_ms
    leading_allowance = max(_SHRINK_GUARD_LEADING_BARS, _SHRINK_GUARD_LEADING_FRACTION * stored_bars)
    if lost_leading > leading_allowance or lost_trailing > _SHRINK_GUARD_TRAILING_BARS:
        raise LakeShrinkRefused(
            f"Refusing full-replace save of {symbol} {timeframe}: stored series covers "
            f"[{first_ms}, {last_ms}] but the incoming frame covers [{new_first}, {new_last}] "
            f"({lost_leading:.0f} leading / {lost_trailing:.0f} trailing bars would be lost). "
            "This is the signature of an unreadable existing series being treated as absent."
        )
    if lost_leading > 0 or lost_trailing > 0:
        log.warning(
            "Full-replace save of %s %s trims %.0f leading / %.0f trailing bar(s) "
            "(within the shrink-guard allowance)",
            symbol, timeframe, max(0.0, lost_leading), max(0.0, lost_trailing),
        )

    # Identical bounds and even a growing row count can hide lost interior
    # bars. Check against the same cold + tail frame needed for restatements,
    # keeping the normal append path independent of this full-series check.
    prior = read_lake_frame(symbol, timeframe, with_membership=True)
    if prior is None or prior.empty:
        raise LakeShrinkRefused(
            f"Cannot verify stored {symbol} {timeframe} bars. Check the dataset before replacing it."
        )
    stored = pd.DatetimeIndex(prior["timestamp"])
    incoming = pd.DatetimeIndex(out["timestamp"])
    window = stored.slice_indexer(incoming[0], incoming[-1])
    covered = stored[window]
    if not covered.equals(incoming):
        # Sorted, distinct inputs and the closed interval above guarantee
        # every insertion position is within the incoming frame.
        missing = incoming.take(incoming.searchsorted(covered)) != covered
        if missing.any():
            # Allow quarantine to remove corrupt historical rows. A bad new
            # value must never erase a previously good candle at the same time.
            lost = _reject_invalid_ohlc(prior.iloc[window].iloc[missing], symbol, timeframe)
            if not lost.empty:
                raise LakeShrinkRefused(
                    f"Refusing to remove {len(lost)} stored bars inside {symbol} {timeframe}, "
                    f"starting at {lost['timestamp'].iloc[0]}. Merge the existing history before saving."
                )
    return prior


def _fabricated_bar_ranges(
    before: pd.DataFrame | None, after: pd.DataFrame | None
) -> list[tuple[int, int]]:
    """Contiguous [start_ms, end_ms] runs of bars in ``after`` that ``before``
    did not have — i.e. the bars _forward_fill_ohlcv fabricated.

    HARDEN-DATA-OPS (forward-filled-bars-unmarked): flat synthetic bars used to
    go into the lake indistinguishable from real ones, permanently hiding real
    exchange gaps from the quality gate. save_parquet stamps these ranges into
    the parquet key-value metadata so the fabrication stays auditable.
    """
    if after is None or after.empty:
        return []
    existing = set()
    if before is not None and not before.empty:
        existing = {_to_ms(ts) for ts in before["timestamp"]}
    stamps = [_to_ms(ts) for ts in after["timestamp"]]
    return _marked_runs(stamps, {ms for ms in stamps if ms not in existing})


def _marked_runs(stamps_ms: list[int], marked: set[int]) -> list[tuple[int, int]]:
    """Contiguous [first_ms, last_ms] runs of ``marked`` rows, in series order."""
    runs: list[tuple[int, int]] = []
    start: int | None = None
    prev: int | None = None
    for ms in stamps_ms:
        if ms not in marked:
            if start is not None:
                runs.append((start, prev))  # type: ignore[arg-type]
                start = None
            continue
        if start is None:
            start = ms
        prev = ms
    if start is not None and prev is not None:
        runs.append((start, prev))
    return runs


# Bar ranges stamped into a series' parquet metadata as JSON [[start_ms, end_ms], ...]:
# bars forward-filled from a trades build (synthetic) and bars written by a CSV
# patch (patched). Every save reads, merges and carries them, so a compaction or
# re-save never launders them into plain exchange data.
SYNTHETIC_RANGES_KEY = b"forven_synthetic_ranges"
PATCHED_RANGES_KEY = b"forven_patched_ranges"
# Bounded so a pathologically gappy series can't grow the parquet footer without
# limit; the newest ranges are the ones worth keeping.
_SYNTHETIC_RANGE_CAP = 500


def _read_bar_ranges(path: Path, key: bytes = SYNTHETIC_RANGES_KEY) -> list[tuple[int, int]]:
    """Previously-stamped bar ranges from a series' parquet metadata."""
    try:
        if not path.exists() or not _using_pyarrow():
            return []
        raw = (pq.read_metadata(path).metadata or {}).get(key)
        if not raw:
            return []
        parsed = json.loads(raw.decode("utf-8", errors="ignore"))
        return [(int(pair[0]), int(pair[1])) for pair in parsed if len(pair) == 2]
    except Exception:
        return []


def synthetic_bar_ranges(symbol: str, timeframe: str) -> list[tuple[int, int]]:
    """Public: [start_ms, end_ms] ranges of FABRICATED (forward-filled) bars in a
    stored series. Empty when the series carries none. Lets a quality gate tell a
    real continuous series from one whose gaps were papered over."""
    return _read_bar_ranges(parquet_path(symbol, timeframe), SYNTHETIC_RANGES_KEY)


def patched_bar_ranges(symbol: str, timeframe: str) -> list[tuple[int, int]]:
    """Public: [start_ms, end_ms] ranges of bars a CSV patch wrote into a stored
    canonical series (venue files: read PATCHED_RANGES_KEY from their footer)."""
    return _read_bar_ranges(parquet_path(symbol, timeframe), PATCHED_RANGES_KEY)


def _merge_bar_ranges(
    stored: list[tuple[int, int]], incoming: list[tuple[int, int]] | None
) -> list[tuple[int, int]]:
    merged = sorted({(int(a), int(b)) for a, b in [*stored, *(incoming or [])] if b >= a})
    return merged[-_SYNTHETIC_RANGE_CAP:]


def _range_stamps(
    path: Path,
    synthetic_ranges: list[tuple[int, int]] | None,
    patched_ranges: list[tuple[int, int]] | None,
) -> dict[bytes, bytes]:
    """Metadata entries carrying the file's stored bar ranges plus new ones."""
    meta: dict[bytes, bytes] = {}
    for key, incoming in ((SYNTHETIC_RANGES_KEY, synthetic_ranges), (PATCHED_RANGES_KEY, patched_ranges)):
        ranges = _merge_bar_ranges(_read_bar_ranges(path, key), incoming)
        if ranges:
            meta[key] = json.dumps([[int(a), int(b)] for a, b in ranges]).encode("utf-8")
    return meta


def _require_ohlcv_volume(frame: pd.DataFrame) -> None:
    """An absent field cannot establish a measured zero on a new OHLCV write."""
    if frame is not None and not frame.empty and "volume" not in frame.columns:
        raise ValueError("OHLCV writes require a volume column")


def save_parquet(
    df: pd.DataFrame,
    symbol: str,
    timeframe: str,
    source: str = "ccxt",
    *,
    allow_shrink: bool = False,
    synthetic_ranges: list[tuple[int, int]] | None = None,
    patched_ranges: list[tuple[int, int]] | None = None,
) -> None:
    path = parquet_path(symbol, timeframe)
    _require_ohlcv_volume(df)

    out = _normalize_ohlcv_frame(df)
    out = _reject_invalid_ohlc(out, symbol, timeframe)
    from forven.dataeng.revisions import revision_write_lock

    # Serialize the prior read through publication, including direct saves
    # outside the ingestion loop. Capture the old cold + tail history once.
    with revision_write_lock(symbol, timeframe):
        _enforce_series_venue(symbol, timeframe, source)
        prior = (
            read_lake_frame(symbol, timeframe, with_membership=True)
            if allow_shrink else _guard_series_shrink(symbol, timeframe, out)
        )
        _write_lake_parquet(
            out, path, symbol=symbol, timeframe=timeframe, source=source,
            extra_meta=_range_stamps(path, synthetic_ranges, patched_ranges),
            record_revisions=True, prior=prior,
        )
        # Only the published cold file supersedes the tail.
        try:
            tail_path(symbol, timeframe).unlink(missing_ok=True)
        except OSError as exc:
            log.warning("Could not clear tail sidecar for %s %s after save: %s", symbol, timeframe, exc)
    _invalidate_catalog_cache()


def dataset_last_timestamp_ms(symbol: str, timeframe: str) -> int | None:
    """Last stored bar's timestamp (ms since epoch), read from the parquet FOOTER
    only — row-group column statistics, never a full column load. Returns None
    when the file is missing, empty, or unreadable.

    Lets the OHLCV keep-alive cheaply decide whether a new closed bar is even due
    before paying for a full read (the dominant cost behind single-worker WS
    starvation). Tail-aware: the latest bar usually lives in the tail sidecar,
    whose footer is tiny.
    """
    last: int | None = None
    for candidate in (parquet_path(symbol, timeframe), tail_path(symbol, timeframe)):
        if not candidate.exists():
            continue
        try:
            _, _, max_ms = _footer_bounds(candidate)
        except Exception:
            continue
        if max_ms is not None and (last is None or max_ms > last):
            last = max_ms
    return last


def merge_and_dedup(existing: pd.DataFrame | None, new: pd.DataFrame | None) -> pd.DataFrame:
    if existing is None and new is None:
        return _normalize_ohlcv_frame(pd.DataFrame())
    if existing is None:
        return _normalize_ohlcv_frame(new if new is not None else pd.DataFrame())
    if new is None:
        return _normalize_ohlcv_frame(existing)
    combined = pd.concat([existing, new], ignore_index=True)
    return _normalize_ohlcv_frame(combined)


def _drop_unclosed_bars(frame: pd.DataFrame, tf_ms: int, now_ms: int) -> pd.DataFrame:
    """Drop the in-progress (unclosed) bar so the parquet lake only ever holds
    CLOSED candles.

    A bar opening at ``t`` closes at ``t + tf_ms``; it is closed only once
    ``now_ms >= t + tf_ms`` (equivalently ``t <= now_ms - tf_ms``). Persisting the
    forming bar repaints and leaks lookahead into any backtest that reads between
    fetches — the live scanner trims it (``scanner._trim_unclosed_latest_candle``)
    but the backtest read path does not, so the fix belongs at the write boundary.
    """
    if frame is None or frame.empty or "timestamp" not in frame.columns:
        return frame
    try:
        cutoff = pd.Timestamp(int(now_ms) - int(tf_ms), unit="ms", tz="UTC")
    except (TypeError, ValueError, OverflowError):
        return frame
    closed = frame[frame["timestamp"] <= cutoff]
    if len(closed) == len(frame):
        return frame
    return closed.reset_index(drop=True)


def _reject_invalid_ohlc(frame: pd.DataFrame, symbol: str = "", timeframe: str = "") -> pd.DataFrame:
    """Quarantine bars that violate basic OHLC invariants before they enter the
    lake, so a single corrupt candle can't silently poison a backtest.

    Drops rows where: high < low, open/close fall outside [low, high], any price
    is non-positive, volume is negative, or any value is non-finite. Applied at the write chokepoint
    (save_parquet), so it covers the REST collector, CSV upload, and Binance
    Vision backfill alike.
    """
    if frame is None or frame.empty:
        return frame
    required = {"open", "high", "low", "close", "volume"}
    if not required.issubset(frame.columns):
        return frame
    o, h, l, c, v = (frame["open"], frame["high"], frame["low"], frame["close"], frame["volume"])
    valid = (
        (h >= l)
        & (o >= l) & (o <= h)
        & (c >= l) & (c <= h)
        & (o > 0) & (h > 0) & (l > 0) & (c > 0)
        # Every price is bounded above by high and below by a positive low.
        & (h < float("inf")) & (v >= 0) & (v < float("inf"))
    )
    if bool(valid.all()):
        return frame
    dropped = int((~valid).sum())
    log.warning(
        "OHLC sanity: dropped %d invalid bar(s) for %s %s before write",
        dropped, symbol, timeframe,
    )
    return frame[valid].reset_index(drop=True)


def get_dataset_source(symbol: str, timeframe: str) -> str | None:
    """Recorded source (exchange) of a stored OHLCV dataset, from the parquet
    ``forven_source`` metadata; None if missing/unknown.

    Used to stamp backtest results so a promotion gate can compare the source a
    strategy was VALIDATED on (e.g. Binance futures parquet) against the source it
    will TRADE on (e.g. HyperLiquid) and refuse a mismatch.
    """
    try:
        path = parquet_path(symbol, timeframe)
        if not path.exists():
            return None
        if _using_pyarrow():
            keyvals = pq.read_metadata(path).metadata or {}
            raw = keyvals.get(b"forven_source")
            return raw.decode("utf-8", errors="ignore") if raw else None
        _require_pyarrow_for_lake()
    except Exception:
        return None


def detect_series_gaps(timestamps_ms: list[int], timeframe_ms: int) -> list[dict[str, int]]:
    """Find internal missing-bar gaps in a sorted-ascending timestamp series.

    Returns a list of ``{start_ms, end_ms, missing_bars}`` for every interval
    where consecutive bars are more than one timeframe apart. Pure + deterministic
    (no IO) so it's the shared gap primitive for the catalog, the /data UI, and the
    backfill executor.
    """
    gaps: list[dict[str, int]] = []
    if not timestamps_ms or timeframe_ms <= 0:
        return gaps
    prev: int | None = None
    for ts in timestamps_ms:
        if prev is not None:
            delta = ts - prev
            if delta > timeframe_ms * 1.5:
                missing = int(round(delta / timeframe_ms)) - 1
                if missing > 0:
                    gaps.append(
                        {
                            "start_ms": prev + timeframe_ms,
                            "end_ms": ts - timeframe_ms,
                            "missing_bars": missing,
                        }
                    )
        prev = ts
    return gaps


def _stored_timestamp_index(symbol: str, timeframe: str) -> pd.DatetimeIndex:
    """Read just the sorted, distinct bar opens, including the appended tail."""
    import numpy as np

    parts: list[pd.DatetimeIndex] = []
    for path in (parquet_path(symbol, timeframe), tail_path(symbol, timeframe)):
        if not path.exists():
            continue
        if not _using_pyarrow():
            _require_pyarrow_for_lake()
        column = pq.read_table(path, columns=["timestamp"]).column("timestamp").to_pandas()
        stamps = pd.to_datetime(column, utc=True, errors="coerce").dropna()
        parts.append(pd.DatetimeIndex(stamps).as_unit("ns"))
    if not parts:
        return pd.DatetimeIndex([], tz="UTC")
    index = parts[0] if len(parts) == 1 else parts[0].append(parts[1:])
    # Normalized files are already sorted. A crash during compaction or a
    # legacy import can introduce overlap. Avoid hashing millions of bars.
    if not index.is_monotonic_increasing:
        index = index.sort_values()
    repeated = index.asi8[1:] == index.asi8[:-1]
    return index[np.r_[True, ~repeated]] if repeated.any() else index


def _stored_timestamps_ms(symbol: str, timeframe: str) -> list[int]:
    """Sorted bar opens in epoch milliseconds, independent of the parquet unit."""
    return _stored_timestamp_index(symbol, timeframe).as_unit("ms").asi8.tolist()


def scan_ohlcv_gaps(symbol: str, timeframe: str) -> list[dict[str, int]]:
    """Detect internal gaps in a stored OHLCV series (missing closed bars between
    the first and last bar). Returns [] when the series is absent or contiguous.
    Reads the timestamp column only."""
    try:
        stamps = _stored_timestamps_ms(symbol, timeframe)
    except Exception:
        return []
    return detect_series_gaps(stamps, _timeframe_to_ms(timeframe))


def _gap_windows(gaps: list[dict[str, int]], tf_ms: int) -> list[tuple[int, int, list[dict[str, int]]]]:
    """Group gaps whose distance is within one request page into one fetch
    window (start_ms, end_ms, gaps), newest window first."""
    windows: list[tuple[int, int, list[dict[str, int]]]] = []
    for gap in sorted(gaps, key=lambda g: g["start_ms"]):
        if windows and gap["start_ms"] - windows[-1][1] <= CHUNK_LIMIT * tf_ms:
            start, _end, members = windows[-1]
            windows[-1] = (start, gap["end_ms"], members + [gap])
        else:
            windows.append((gap["start_ms"], gap["end_ms"], [gap]))
    return windows[::-1]


def _missing_ranges(start_ms: int, end_ms: int, present: list[int], tf_ms: int) -> list[tuple[int, int]]:
    """Bar-open ranges inside [start_ms, end_ms] with no stored bar. ``present``
    is the sorted stored timestamps."""
    import bisect

    ranges: list[tuple[int, int]] = []
    cursor = start_ms
    lo = bisect.bisect_left(present, start_ms)
    hi = bisect.bisect_right(present, end_ms)
    for stamp in present[lo:hi]:
        if stamp > cursor:
            ranges.append((cursor, stamp - tf_ms))
        cursor = max(cursor, stamp + tf_ms)
    if cursor <= end_ms:
        ranges.append((cursor, end_ms))
    return [(a, b) for a, b in ranges if b >= a]


def reconcile_close_prices(frame_a: pd.DataFrame, frame_b: pd.DataFrame) -> dict[str, Any]:
    """Compare two OHLCV series (e.g. the Binance backtest source vs the
    HyperLiquid trade venue) on overlapping closed bars.

    Pure + IO-free so it is safe to call from anywhere — including out-of-band
    reconciliation that pre-computes a divergence metric for the promotion gate to
    read (the gate itself runs inside a write transaction and must not fetch).
    Returns {overlap_bars, max_divergence_pct, mean_divergence_pct} where
    divergence is abs(close_a - close_b) / close_a.
    """
    empty = {"overlap_bars": 0, "max_divergence_pct": 0.0, "mean_divergence_pct": 0.0}
    if frame_a is None or frame_b is None or frame_a.empty or frame_b.empty:
        return empty
    if not {"timestamp", "close"}.issubset(frame_a.columns) or not {"timestamp", "close"}.issubset(frame_b.columns):
        return empty
    a = frame_a[["timestamp", "close"]].rename(columns={"close": "close_a"})
    b = frame_b[["timestamp", "close"]].rename(columns={"close": "close_b"})
    merged = a.merge(b, on="timestamp", how="inner")
    merged = merged[(merged["close_a"] > 0)]
    if merged.empty:
        return empty
    div = (merged["close_a"] - merged["close_b"]).abs() / merged["close_a"]
    return {
        "overlap_bars": int(len(merged)),
        "max_divergence_pct": float(div.max() * 100.0),
        "mean_divergence_pct": float(div.mean() * 100.0),
    }


def _series_row_count(symbol: str, timeframe: str) -> int:
    """Approximate stored row count (cold + tail footers). May briefly double-
    count the crash-window overlap between a cold replace and the tail clear —
    callers use it for progress accounting, not correctness."""
    total = 0
    for candidate in (parquet_path(symbol, timeframe), tail_path(symbol, timeframe)):
        try:
            if not candidate.exists():
                continue
            if _using_pyarrow():
                total += int(pq.read_metadata(candidate).num_rows or 0)
            else:
                _require_pyarrow_for_lake()
        except Exception:
            continue
    return total


def _log_data_action(action: str, message: str, *, level: str = "info", **detail: Any) -> None:
    """Best-effort audit entry for the /data Activity log (activity_log, source='data').

    Never raises into the caller — auditing is observability, not a hard dependency.
    """
    try:
        from forven.db import log_activity

        log_activity(level, "data", message, {"action": action, **detail})
    except Exception:
        pass


def backfill_ohlcv_gaps(
    symbol: str,
    timeframe: str,
    *,
    max_gaps: int | None = None,
    exchange_id: str = "binance",
    max_pages: int | None = None,
    extend_tail: bool = True,
    log_action: bool = True,
) -> dict[str, Any]:
    """Repair interior gaps of a stored canonical OHLCV series and (by default)
    bring its tail current.

    - Gaps come from the ``timestamp`` column of the cold file and tail only —
      never a full-series load (this used to load the series ~6 times).
    - Gaps the venue already proved it cannot fill (``data:unfillable_gaps``)
      are skipped; gaps within one request page of each other share one fetch
      window, newest first, up to ``max_gaps`` gaps / ``max_pages`` pages.
    - ``gaps_filled`` counts gaps whose bars actually landed. After a fetch
      that succeeded, bars still missing are proven unfillable and recorded.
    - The tail extension is the cheap incremental fetch (from the bar after
      the stored one, so it takes the tail-append fast path).

    Returns gaps_found / gaps_unfillable (skipped, known) / gaps_attempted /
    gaps_filled / gaps_remaining / bars_added / unfillable_recorded / requests
    / extended_to_now / no_recent_data.
    """
    import math

    from forven.dataeng import collector

    fs_symbol = symbol_to_fs(symbol)
    tf_ms = _timeframe_to_ms(timeframe)
    sid = collector.series_id("ohlcv", "canonical", fs_symbol, timeframe)
    before = _stored_timestamps_ms(fs_symbol, timeframe)
    gaps = detect_series_gaps(before, tf_ms)
    known = collector.unfillable_ranges(sid)
    open_gaps = [g for g in gaps if not collector.is_known_unfillable(g["start_ms"], g["end_ms"], known)]
    known_unfillable = len(gaps) - len(open_gaps)
    if max_gaps and max_gaps > 0:
        open_gaps = sorted(open_gaps, key=lambda g: g["start_ms"], reverse=True)[:max_gaps]

    attempted: list[dict[str, int]] = []
    fetched: list[dict[str, int]] = []
    requests = 0
    pages_left = max_pages
    for start, end, members in _gap_windows(open_gaps, tf_ms):
        pages = max(1, math.ceil(((end - start) // tf_ms + 1) / CHUNK_LIMIT))
        if pages_left is not None and attempted and pages > pages_left:
            break
        attempted.extend(members)
        requests += pages
        if pages_left is not None:
            pages_left -= pages
        try:
            fetch_ohlcv_chunked(fs_symbol, timeframe, exchange_id=exchange_id, since_ms=start, until_ms=end + tf_ms)
            fetched.extend(members)
        except Exception as exc:
            log.warning("backfill: gap fetch failed for %s %s [%s-%s]: %s", fs_symbol, timeframe, start, end, exc)

    attempted_extend = False
    if extend_tail and before and int(time.time() * 1000) - before[-1] > tf_ms * 2:
        attempted_extend = True
        requests += 1
        try:
            fetch_ohlcv_chunked(fs_symbol, timeframe, exchange_id=exchange_id, since_ms=before[-1] + tf_ms)
        except Exception as exc:
            log.warning("backfill: tail extension failed for %s %s: %s", fs_symbol, timeframe, exc)

    after = _stored_timestamps_ms(fs_symbol, timeframe) if (attempted or attempted_extend) else before
    filled = 0
    unfillable: list[tuple[int, int]] = []
    for gap in fetched:
        missing = _missing_ranges(gap["start_ms"], gap["end_ms"], after, tf_ms)
        if sum((b - a) // tf_ms + 1 for a, b in missing) < gap["missing_bars"]:
            filled += 1
        unfillable.extend(missing)
    recorded = collector.record_unfillable(sid, unfillable, tf_ms) if unfillable else 0
    is_current = bool(after) and int(time.time() * 1000) - after[-1] <= tf_ms * 2
    result: dict[str, Any] = {
        "symbol": fs_symbol,
        "timeframe": timeframe,
        "gaps_found": len(gaps),
        "gaps_unfillable": known_unfillable,
        "gaps_attempted": len(attempted),
        "gaps_filled": filled,
        "gaps_remaining": len(detect_series_gaps(after, tf_ms)) if after is not before else len(gaps),
        "bars_added": max(0, len(after) - len(before)),
        "unfillable_recorded": recorded,
        "requests": requests,
        "extended_to_now": attempted_extend and is_current,
        # A delisted / no-longer-traded symbol (e.g. MATIC after the POL rebrand)
        # has no recent bars; say so instead of claiming it was brought current.
        "no_recent_data": attempted_extend and not is_current,
    }

    if log_action and (attempted or result["bars_added"] or attempted_extend):
        _log_data_action(
            "backfill",
            f"Backfilled {fs_symbol} {timeframe}: +{result['bars_added']:,} bars "
            f"({filled}/{len(attempted)} gaps filled, {result['gaps_remaining']} remaining"
            + (f", {recorded} ranges the venue cannot fill" if recorded else "")
            + ")"
            + (", brought current" if result["extended_to_now"] else "")
            + (", no newer data (symbol may be delisted)" if result["no_recent_data"] else ""),
            level="info" if (filled or result["bars_added"]) else "warning",
            symbol=fs_symbol,
            timeframe=timeframe,
            gaps_found=result["gaps_found"],
            gaps_filled=filled,
            bars_added=result["bars_added"],
            gaps_remaining=result["gaps_remaining"],
            extended_to_now=result["extended_to_now"],
            no_recent_data=result["no_recent_data"],
        )
    return result


def compute_checksum(symbol: str, timeframe: str) -> str | None:
    """Content checksum over the whole stored series (cold file + tail sidecar,
    in that order) so an append visibly changes the checksum."""
    path = parquet_path(symbol, timeframe)
    if not path.exists():
        return None
    digest = hashlib.md5()
    for candidate in (path, tail_path(symbol, timeframe)):
        if not candidate.exists():
            continue
        with candidate.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def _dataset_from_file(path: Path, symbol: str, timeframe: str) -> dict[str, Any]:
    if not _using_pyarrow():
        _require_pyarrow_for_lake()

    keyvals = pq.read_metadata(path).metadata or {}
    source = keyvals.get(b"forven_source", b"ccxt")
    source_name = source.decode("utf-8", errors="ignore") or "ccxt"

    rows, start_ms, end_ms = _footer_bounds(path)
    # Fold in the tail sidecar: recent appends live there until compaction, so
    # a cold-only view under-counts rows and reports a stale end (which would
    # make a freshly-appended series look stale in the catalog/coverage UI).
    tail = Path(str(path) + ".tail")
    if tail.exists():
        try:
            t_rows, t_start, t_end = _footer_bounds(tail)
            rows += t_rows
            if t_start is not None and (start_ms is None or t_start < start_ms):
                start_ms = t_start
            if t_end is not None and (end_ms is None or t_end > end_ms):
                end_ms = t_end
        except Exception:
            pass

    start = _to_iso(pd.Timestamp(start_ms, unit="ms", tz="UTC")) if start_ms is not None else None
    end = _to_iso(pd.Timestamp(end_ms, unit="ms", tz="UTC")) if end_ms is not None else None

    # Venue identity: the stamped forven_market (perp/spot) from the write
    # path — distinct from market_type (asset-class bucket). "unstamped" =
    # legacy file written before market stamping; the reconcile tool fixes it.
    market_raw = keyvals.get(b"forven_market")
    market = market_raw.decode("utf-8", errors="ignore") if market_raw else "unstamped"

    asset_class = classify_dataset_asset_class(symbol, source_name)
    return {
        "symbol": symbol_to_fs(symbol),
        "timeframe": timeframe,
        "source": source_name,
        "start_ts": start,
        "end_ts": end,
        "row_count": rows,
        "asset_class": asset_class,
        "market_type": dataset_market_type(asset_class),
        "market": market,
    }


def _scan_datasets_uncached() -> list[dict[str, Any]]:
    """Canonical OHLCV series under DATA_DIR (the ``_dataset_from_file`` shape),
    from the lake's footer cache: a rescan after a write costs a stat() per
    unchanged file instead of two footer reads."""
    from forven.dataeng.lake import _footer

    datasets: list[dict[str, Any]] = []
    if not DATA_DIR.exists():
        return datasets
    for symbol_dir in sorted(DATA_DIR.iterdir()):
        if not symbol_dir.is_dir():
            continue
        symbol = symbol_dir.name
        for parquet_file in sorted(symbol_dir.glob("*.parquet")):
            head = _footer(parquet_file)
            if head is None:
                continue  # unreadable: the orphan scan reports it
            rows, start_ms, end_ms, source, market = head
            tail_file = Path(str(parquet_file) + ".tail")
            tail = _footer(tail_file) if tail_file.exists() else None
            if tail is not None:
                rows += tail[0]
                if tail[1] is not None and (start_ms is None or tail[1] < start_ms):
                    start_ms = tail[1]
                if tail[2] is not None and (end_ms is None or tail[2] > end_ms):
                    end_ms = tail[2]
            source_name = source or "ccxt"
            asset_class = classify_dataset_asset_class(symbol, source_name)
            datasets.append(
                {
                    "symbol": symbol_to_fs(symbol),
                    "timeframe": parquet_file.stem,
                    "source": source_name,
                    "start_ts": _to_iso(pd.Timestamp(start_ms, unit="ms", tz="UTC")) if start_ms is not None else None,
                    "end_ts": _to_iso(pd.Timestamp(end_ms, unit="ms", tz="UTC")) if end_ms is not None else None,
                    "row_count": rows,
                    "asset_class": asset_class,
                    "market_type": dataset_market_type(asset_class),
                    "market": market or "unstamped",
                }
            )
    datasets.sort(
        key=lambda row: (
            row.get("symbol", ""),
            row.get("timeframe", ""),
        )
    )
    return datasets


def _invalidate_catalog_cache() -> None:
    with _catalog_cache_lock:
        _catalog_cache["expires_at"] = 0.0
        _catalog_cache["datasets"] = []
    try:
        from forven.dataeng import catalog_index

        catalog_index.invalidate()
    except Exception as exc:  # the Data Manager catalog is an accelerator
        log.debug("catalog snapshot invalidation skipped: %s", exc)


def peek_cached_datasets() -> list[dict[str, Any]]:
    with _catalog_cache_lock:
        datasets = list(_catalog_cache.get("datasets", []))
    return [dict(item) for item in datasets]


def scan_datasets(force: bool = False) -> list[dict[str, Any]]:
    now = time.time()
    with _catalog_cache_lock:
        if not force and now < float(_catalog_cache.get("expires_at", 0.0)):
            return [dict(item) for item in list(_catalog_cache.get("datasets", []))]
    with _catalog_scan_lock:
        now = time.time()
        with _catalog_cache_lock:
            if not force and now < float(_catalog_cache.get("expires_at", 0.0)):
                return [dict(item) for item in list(_catalog_cache.get("datasets", []))]
        datasets = _scan_datasets_uncached()
        with _catalog_cache_lock:
            _catalog_cache["datasets"] = datasets
            _catalog_cache["expires_at"] = now + CATALOG_CACHE_TTL_SECONDS
    return [dict(item) for item in datasets]


def _coverage_entry_uncached(path: Path) -> dict[str, Any] | None:
    """Row count + date range for one series (cold parquet + tail sidecar),
    read from footer metadata only — never a full column load. Returns ``None``
    for empty or unreadable files (the matrix renders those as "not collected"),
    matching the old behaviour where an empty frame raised and the key was
    skipped."""
    if not _using_pyarrow():
        df = pd.read_parquet(path, columns=["timestamp"])
        rows = len(df)
        if rows == 0:
            return None
        ts = _as_utc_timestamp(df["timestamp"]).dropna().sort_values()
        if not len(ts):
            return None
        start_ms: int | None = _to_ms(ts.iloc[0])
        end_ms: int | None = _to_ms(ts.iloc[-1])
    else:
        rows, start_ms, end_ms = _footer_bounds(path)

    tail = Path(str(path) + ".tail")
    if tail.exists():
        try:
            t_rows, t_start, t_end = _footer_bounds(tail)
            rows += t_rows
            if t_start is not None and (start_ms is None or t_start < start_ms):
                start_ms = t_start
            if t_end is not None and (end_ms is None or t_end > end_ms):
                end_ms = t_end
        except Exception:
            pass

    if rows == 0 or start_ms is None or end_ms is None:
        return None
    start_ts = pd.Timestamp(start_ms, unit="ms", tz="UTC")
    end_ts = pd.Timestamp(end_ms, unit="ms", tz="UTC")
    return {
        "rows": rows,
        "from": start_ts.strftime("%Y-%m-%d"),
        "to": end_ts.strftime("%Y-%m-%d"),
        # Precise last-bar timestamp so the matrix can compute hour-granular,
        # timeframe-aware freshness.
        "to_ts": _to_iso(end_ts),
    }


def coverage_entry(path: Path) -> dict[str, Any] | None:
    """Cached per-series coverage entry, invalidated by cold+tail mtime/size.

    The cache key includes the TAIL sidecar's stat: an append only touches the
    tail, and keying on the cold file alone would serve a stale entry (stale
    freshness colour) for every freshly-appended series."""
    try:
        st = path.stat()
    except OSError:
        return None
    key = str(path)
    mtime_ns = st.st_mtime_ns
    size = st.st_size
    try:
        tail_st = Path(str(path) + ".tail").stat()
        mtime_ns = max(mtime_ns, tail_st.st_mtime_ns)
        size += tail_st.st_size
    except OSError:
        pass
    with _coverage_cache_lock:
        cached = _coverage_cache.get(key)
        if cached is not None and cached[0] == mtime_ns and cached[1] == size:
            return dict(cached[2]) if cached[2] is not None else None
    try:
        entry = _coverage_entry_uncached(path)
    except Exception:
        entry = None
    with _coverage_cache_lock:
        _coverage_cache[key] = (mtime_ns, size, entry)
    return dict(entry) if entry is not None else None


def list_data_sources() -> list[dict[str, Any]]:
    available_ccxt = ccxt is not None
    resolved: list[dict[str, Any]] = []
    for source in DATA_SOURCES:
        row = dict(source)
        if row["id"] in {"ccxt", "binance"} and not available_ccxt:
            row["available"] = False
        resolved.append(row)
    return resolved


def get_exchange(exchange_id: str):
    _ensure_ccxt()
    normalized = str(exchange_id or "binance").strip().lower() or "binance"
    with _exchange_cache_lock:
        existing = _exchange_cache.get(normalized)
        if existing is not None:
            return existing
        exchange_cls = getattr(ccxt, normalized, None)
        if exchange_cls is None:
            raise ValueError(f"Unsupported exchange: {exchange_id}")
        config: dict[str, Any] = {
            "enableRateLimit": True,
            "timeout": 30000,  # 30s — prevent indefinite hangs that leak threads
        }
        # Derivative-native exchange classes (binanceusdm/binancecoinm) must not
        # be forced to defaultType spot — they have no spot markets.
        if normalized not in ("binanceusdm", "binancecoinm"):
            config["options"] = {"defaultType": "spot"}
        exchange = exchange_cls(config)
        _exchange_cache[normalized] = exchange
        return exchange


def _retryable_ccxt_errors() -> tuple[type[BaseException], ...]:
    if ccxt is None:
        return tuple()
    return (ccxt.RateLimitExceeded, ccxt.NetworkError, ccxt.RequestTimeout)


def _fetch_ohlcv_once(exchange, symbol: str, timeframe: str, since: int | None, limit: int) -> list[list[Any]]:
    retryable = _retryable_ccxt_errors()
    max_attempts = 5
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            return exchange.fetch_ohlcv(symbol, timeframe=timeframe, since=since, limit=limit)
        except retryable as exc:  # type: ignore[misc]
            last_exc = exc
            sleep_seconds = min(60, 2 ** attempt)
            time.sleep(sleep_seconds)
        except Exception as exc:
            last_exc = exc
            break
    if last_exc:
        raise last_exc
    return []


def _rows_to_frame(rows: list[list[Any]]) -> pd.DataFrame:
    if not rows:
        return _normalize_ohlcv_frame(pd.DataFrame())
    frame = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], unit="ms", utc=True, errors="coerce")
    return _normalize_ohlcv_frame(frame)


def _fetch_range(
    exchange,
    ccxt_symbol: str,
    timeframe: str,
    start_ms: int,
    end_ms: int,
    limit_per_call: int = CHUNK_LIMIT,
    progress_callback = None,
    *,
    pages: DownloadPages | None = None,
    exchange_id: str = "",
) -> pd.DataFrame:
    timeframe_ms = _timeframe_to_ms(timeframe)
    cursor_ms = max(0, int(start_ms))
    bound_ms = int(end_ms)
    chunks: list[pd.DataFrame] = []
    seen_last_ts: set[int] = set()

    while cursor_ms <= bound_ms:
        # Follow the actual page chain. A progress count alone cannot tell us
        # the next cursor across venue caps, gaps or a torn checkpoint.
        path = pages.path(exchange_id, ccxt_symbol, timeframe, cursor_ms) if pages else None
        chunk = pages.read(path) if pages and path else None
        restored = chunk is not None
        requested_at = int(time.time() * 1000) if pages and not restored else None
        if chunk is None:
            rows = _fetch_ohlcv_once(exchange, ccxt_symbol, timeframe, cursor_ms, limit_per_call)
            if not rows:
                break
            chunk = _rows_to_frame(rows)
            batch = len(rows)
        else:
            batch = len(chunk)
        if chunk.empty:
            break

        last_ts_ms = _to_ms(chunk["timestamp"].iloc[-1])
        if last_ts_ms in seen_last_ts:
            break
        # Refetch the last page if it contained a forming candle. A restart
        # after that candle closes must never turn its partial price into history.
        if pages and path and requested_at is not None and last_ts_ms + timeframe_ms <= requested_at:
            pages.save(path, chunk)
        seen_last_ts.add(last_ts_ms)
        # CCXT requests a count from the cursor. Keep its original end for
        # paging and checkpoint replay, but trim rows past this window.
        if last_ts_ms > bound_ms:
            chunk = chunk[chunk["timestamp"] <= pd.Timestamp(bound_ms, unit="ms", tz="UTC")]
        chunks.append(chunk)

        next_cursor_ms = last_ts_ms + timeframe_ms
        if progress_callback is not None:
            progress_callback(next_cursor_ms, bound_ms, len(chunk))
        if next_cursor_ms > bound_ms:
            break
        # Stop early only when a short page has already reached the tail of the
        # requested window (allowing up to 2 bars for the unclosed live bar +
        # `now_ms + tf_ms` padding). Venues with smaller per-request page caps
        # (e.g. Coinbase's 300-bar cap) or a mid-range exchange gap return fewer
        # than `limit_per_call` rows while `next_cursor_ms` is still well before
        # `bound_ms` and must keep paging.
        if batch < limit_per_call and next_cursor_ms + 2 * timeframe_ms >= bound_ms:
            break
        cursor_ms = next_cursor_ms

        rate_limit = float(getattr(exchange, "rateLimit", 0) or 0)
        if not restored and rate_limit > 0:
            time.sleep(rate_limit / 1000.0)

    if not chunks:
        return _normalize_ohlcv_frame(pd.DataFrame())
    return merge_and_dedup(None, pd.concat(chunks, ignore_index=True))


def _build_dataset_record(
    symbol: str,
    timeframe: str,
    source: str,
    df: pd.DataFrame | None,
) -> dict[str, Any]:
    frame = _normalize_ohlcv_frame(df if df is not None else pd.DataFrame())
    asset_class = classify_dataset_asset_class(symbol, source)
    if frame.empty:
        return {
            "symbol": symbol_to_fs(symbol),
            "timeframe": timeframe,
            "source": source,
            "start_ts": None,
            "end_ts": None,
            "row_count": 0,
            "asset_class": asset_class,
            "market_type": dataset_market_type(asset_class),
        }
    return {
        "symbol": symbol_to_fs(symbol),
        "timeframe": timeframe,
        "source": source,
        "start_ts": _to_iso(frame["timestamp"].iloc[0]),
        "end_ts": _to_iso(frame["timestamp"].iloc[-1]),
        "row_count": int(len(frame)),
        "asset_class": asset_class,
        "market_type": dataset_market_type(asset_class),
    }


# ---------------------------------------------------------------------------
# Candle-path circuit breaker. The dataeng SourceRegistry breaker only ever
# guarded the derivatives fetch — the MAIN candle path retried a dead venue
# 5x with up-to-60s sleeps per symbol per cycle. One breaker per resolved
# exchange id (== per (source, candles)): after 3 consecutive failed fetches
# the venue fails fast, with a half-open retrial after 5 minutes. An empty
# window is NOT a failure (NoData is benign, mirroring the derivatives fix).
# ---------------------------------------------------------------------------

_candle_breakers_lock = threading.Lock()
_candle_breakers: dict[str, Any] = {}


def _candle_breaker(exchange_id: str):
    from forven.dataeng.source import CircuitBreaker

    key = str(exchange_id or "binance").strip().lower()
    with _candle_breakers_lock:
        breaker = _candle_breakers.get(key)
        if breaker is None:
            breaker = CircuitBreaker(failure_threshold=3, recovery_timeout_seconds=300.0)
            _candle_breakers[key] = breaker
        return breaker


# ---------------------------------------------------------------------------
# Venue-partitioned series (edge-data-expansion Run 5). A SECOND venue's
# candles for the same symbol must not collide with the primary lake path, so
# they live under the source=/market= partitioned layout the dataeng catalog
# already knows how to parse:
#   data/ohlcv/source=hyperliquid/market=perp/{SYMBOL}/{tf}.parquet
# Primary-lake tooling ignores these directories (no *.parquet directly under
# the source= dir), while catalog.scan_lake picks them up with the correct
# source/market identity.
# ---------------------------------------------------------------------------


def venue_parquet_path(source: str, market: str, symbol: str, timeframe: str) -> Path:
    src = _assert_safe_dataset_component("source", str(source or "").strip().lower())
    mkt = _assert_safe_dataset_component("market", str(market or "").strip().lower())
    fs_symbol = _assert_safe_dataset_component("symbol", symbol_to_fs(symbol))
    tf = _assert_safe_dataset_component("timeframe", timeframe)
    root = DATA_DIR.resolve()
    path = (root / f"source={src}" / f"market={mkt}" / fs_symbol / f"{tf}.parquet").resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"venue dataset path escapes the data directory: {source!r}/{symbol!r}")
    return path


def load_venue_frame(
    source: str,
    market: str,
    symbol: str,
    timeframe: str,
    *,
    start: object | None = None,
    end: object | None = None,
    as_of: object | None = None,
) -> pd.DataFrame | None:
    """Normalized read of a venue series (None when absent), optionally limited
    to bars in [start, end]. Venue series track additions but have no correction
    log. Pins before an unrecoverable change are refused."""
    path = venue_parquet_path(source, market, symbol, timeframe)
    if not path.exists():
        return None
    start_ts, end_ts = _utc_bound(start), _utc_bound(end)
    raw = _read_parquet_window(path, start_ts, end_ts, with_membership=as_of is not None)
    frame = _mask_window(_normalize_ohlcv_frame(raw, with_membership=as_of is not None), start_ts, end_ts)
    if as_of is not None:
        from forven.dataeng.revisions import visible_at

        try:
            pin = _utc_bound(as_of)
        except (TypeError, ValueError) as exc:
            raise AsOfReconstructionError(f"as_of is not a timestamp: {as_of!r}") from exc
        frame = visible_at(frame, pin)
    return frame


def _venue_lock(source: str, market: str, symbol: str, timeframe: str) -> threading.Lock:
    return _get_dataset_lock(f"{source}::{market}::{symbol_to_fs(symbol)}", timeframe)


def save_venue_frame(
    df: pd.DataFrame,
    source: str,
    market: str,
    symbol: str,
    timeframe: str,
    *,
    synthetic_ranges: list[tuple[int, int]] | None = None,
    patched_ranges: list[tuple[int, int]] | None = None,
) -> int:
    """Merge + atomically persist a venue series with the same write-boundary
    invariants as the primary lake (normalize, OHLC sanity, closed bars only,
    synthetic/patched bar ranges carried forward). Incoming bars win on
    duplicate timestamps. Returns rows added."""
    with _venue_lock(source, market, symbol, timeframe):
        return _save_venue_frame_locked(
            df, source, market, symbol, timeframe,
            synthetic_ranges=synthetic_ranges, patched_ranges=patched_ranges,
        )


def _save_venue_frame_locked(
    df: pd.DataFrame,
    source: str,
    market: str,
    symbol: str,
    timeframe: str,
    *,
    synthetic_ranges: list[tuple[int, int]] | None = None,
    patched_ranges: list[tuple[int, int]] | None = None,
) -> int:
    """save_venue_frame body; the caller holds _venue_lock."""
    path = venue_parquet_path(source, market, symbol, timeframe)
    incoming = _normalize_ohlcv_frame(df)
    if incoming.empty:
        return 0  # nothing new: never rewrite an unchanged file
    existing = (
        _normalize_ohlcv_frame(_read_parquet_window(path, None, None, with_membership=True), with_membership=True)
        if path.exists() else None
    )
    merged = merge_and_dedup(existing, incoming)
    merged = _reject_invalid_ohlc(merged, symbol, timeframe)
    merged = _drop_unclosed_bars(merged, _timeframe_to_ms(timeframe), int(time.time() * 1000))
    if merged is None or merged.empty:
        return 0
    _write_lake_parquet(
        merged, path, symbol=symbol, timeframe=timeframe, source=source, market=market,
        extra_meta=_range_stamps(path, synthetic_ranges, patched_ranges), prior=existing,
    )
    return max(0, len(merged) - (len(existing) if existing is not None else 0))


def _binance_perp_symbol(symbol: str, *, markets: Callable[[str], dict[str, Any]] | None = None) -> str | None:
    """The listed USD-M linear perp ("BTC/USDT:USDT") for a USDT/USDC pair, else
    None (spot is canonical only for bases without a perp). Raises when the USD-M
    market list cannot be loaded: guessing spot then would splice spot bars into
    a perp series — the silent perp->spot fallback this used to take. ``markets``
    loads a venue's list (advisory reads pass ``cached_markets_stale_ok``)."""
    ccxt_symbol = symbol_to_ccxt(symbol)
    parts = ccxt_symbol.split("/")
    if len(parts) == 2 and parts[1] in ("USDT", "USDC"):
        perp_symbol = f"{ccxt_symbol}:{parts[1]}"
        if perp_symbol in (markets or _cached_markets)("binanceusdm"):
            return perp_symbol
    return None


def _binance_listing(symbol: str, *, markets: Callable[[str], dict[str, Any]] | None = None) -> bool | None:
    """Whether Binance lists a USD-M perp or a spot market for the pair: True /
    False, or None when unknown (markets could not be loaded, or came back
    empty — a real Binance market list never is). A symbol that is not a
    BASE/QUOTE pair (an equity ticker such as "AAPL") is not Binance-listed.
    ``markets`` loads a venue's list (advisory reads pass ``cached_markets_stale_ok``)."""
    ccxt_symbol = symbol_to_ccxt(symbol)
    base, _, quote = ccxt_symbol.partition("/")
    if not base or not quote:
        return False
    load = markets or _cached_markets
    unknown = False
    for exchange_id, market_symbol in (("binanceusdm", f"{ccxt_symbol}:{quote}"), ("binance", ccxt_symbol)):
        try:
            markets_list = load(exchange_id)
        except Exception as exc:
            log.warning("Could not load %s markets to check %s: %s", exchange_id, ccxt_symbol, exc)
            unknown = True
            continue
        if not markets_list:
            unknown = True
        elif market_symbol in markets_list:
            return True
    return None if unknown else False


def _series_target(source: str, symbol: str) -> dict[str, Any]:
    """Where a write whose bars come from ``source`` is stored (see
    resolve_series_target)."""
    source = str(source or "").strip().lower()
    fs_symbol = symbol_to_fs(symbol)
    market = market_for_source(source)
    configured = history_source()
    if configured != "binance":
        # Binance is not this install's history source (often unreachable):
        # the configured venue owns the canonical series and Binance is not
        # consulted. Every other venue keeps its own venue series.
        canonical = source == configured
        destination = "canonical" if canonical else "venue"
    else:
        canonical = source in CANONICAL_SOURCES
        # A non-canonical source owns the canonical path only when Binance
        # provably lists neither market; an unknown listing takes the venue path.
        destination = "canonical" if canonical or _binance_listing(fs_symbol) is False else "venue"
    return {
        "venue": "canonical" if destination == "canonical" else f"{source}:{market}",
        "source": source,
        "market": market,
        "fs_symbol": fs_symbol,
        "canonical": canonical,
        "destination": destination,
    }


def resolve_series_target(exchange_id: str, symbol: str) -> dict[str, Any]:
    """Where a download from ``exchange_id`` for ``symbol`` is stored:
    ``{venue, source, market, fs_symbol, canonical, destination}``.

    The canonical family (binance -> binanceusdm when a USD-M perp is listed,
    binance spot otherwise; binanceusdm; binance-vision) writes the canonical
    series. Any other exchange (okx, bybit, coinbase, kraken, hyperliquid, a
    CSV file, polygon) writes the venue series ohlcv/source={src}/market={mkt}/
    — or the canonical path when Binance lists neither a perp nor a spot market
    for the pair (nothing canonical can exist for it). For "binance", raises
    when the USD-M market list cannot be loaded (see _binance_perp_symbol)."""
    source = _effective_exchange(exchange_id)
    if source == "binance" and _binance_perp_symbol(symbol) is not None:
        source = "binanceusdm"
    return _series_target(source, symbol)


def _resolve_ohlcv_target(exchange_id: str, symbol: str) -> tuple[Any, str, str]:
    """(exchange, ccxt_symbol, source_id) for an OHLCV fetch.

    Perp-canonical (data-manager overhaul Phase 1): for the default "binance"
    exchange, a USDT/USDC pair with a listed USD-M linear perp fetches the
    PERP klines (binanceusdm, "BTC/USDT:USDT") — matching the HL-perp
    execution venue and the Binance Vision futures history that deep-backfills
    the same series. Spot is the automatic fallback for bases without a perp;
    when the USD-M market list cannot be loaded the fetch fails (venue down)
    instead of guessing spot. Explicit non-binance exchange_ids are honoured
    unchanged (where their bars are stored is resolve_series_target's decision).
    """
    normalized = _effective_exchange(exchange_id)
    if normalized == "binance":
        try:
            perp_symbol = _binance_perp_symbol(symbol)
        except Exception as exc:
            log.warning("USD-M markets unavailable; not guessing spot vs perp for %s: %s", symbol, exc)
            raise
        if perp_symbol is not None:
            return get_exchange("binanceusdm"), perp_symbol, "binanceusdm"
    return get_exchange(normalized), symbol_to_ccxt(symbol), normalized


def _footer_dataset_record(
    fs_symbol: str, timeframe: str, source: str, *, venue: tuple[str, str] | None = None
) -> dict[str, Any]:
    """Dataset record (symbol/timeframe/source/bounds/row_count) built from
    cold+tail footers only — the append fast-path must not load the series
    just to describe it. ``venue=(source, market)`` describes a venue series."""
    rows = 0
    start_ms: int | None = None
    end_ms: int | None = None
    paths = (
        (venue_parquet_path(venue[0], venue[1], fs_symbol, timeframe),)
        if venue is not None
        else (parquet_path(fs_symbol, timeframe), tail_path(fs_symbol, timeframe))
    )
    for candidate in paths:
        if not candidate.exists():
            continue
        try:
            c_rows, c_start, c_end = _footer_bounds(candidate)
        except Exception:
            continue
        rows += c_rows
        if c_start is not None and (start_ms is None or c_start < start_ms):
            start_ms = c_start
        if c_end is not None and (end_ms is None or c_end > end_ms):
            end_ms = c_end
    asset_class = classify_dataset_asset_class(fs_symbol, source)
    return {
        "symbol": symbol_to_fs(fs_symbol),
        "timeframe": timeframe,
        "source": source,
        "start_ts": _to_iso(pd.Timestamp(start_ms, unit="ms", tz="UTC")) if start_ms is not None else None,
        "end_ts": _to_iso(pd.Timestamp(end_ms, unit="ms", tz="UTC")) if end_ms is not None else None,
        "row_count": rows,
        "asset_class": asset_class,
        "market_type": dataset_market_type(asset_class),
    }


def _estimate_limit_window_start(limit: int, timeframe: str, now_ms: int | None = None) -> int:
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    bars = max(int(limit), 1)
    tf_ms = _timeframe_to_ms(timeframe)
    # Small headroom in case of exchange gaps and clock skew.
    return max(0, now_ms - int(bars * tf_ms * 1.2))


# Venues whose public OHLC endpoint only ever serves the most-recent N candles.
# Kraken returns at most ~720 of the LATEST bars regardless of `since`, and — the
# part that actually crashes downloads — rejects any `since` older than that
# window outright with {"error":["EGeneral:Invalid arguments"]}. Every other
# venue pages backward from since=0, so this map is deliberately sparse: absence
# means "no cap, normal deep-history paging".
_VENUE_OHLCV_MAX_BARS: dict[str, int] = {"kraken": 720}


def _venue_ohlcv_max_bars(exchange_id: str) -> int | None:
    return _VENUE_OHLCV_MAX_BARS.get(str(exchange_id or "").strip().lower())


# Per-request OHLCV page size for venues whose REST endpoint caps a single
# fetch_ohlcv call below CHUNK_LIMIT (1000). Coinbase Advanced Trade caps at
# 300 candles per call; matching `limit_per_call` avoids single-shot truncation
# on the `limit` branch and keeps `_fetch_range` aligned with the venue's page
# window.
_VENUE_OHLCV_PAGE_LIMIT: dict[str, int] = {"coinbase": 300}


def _venue_ohlcv_page_limit(exchange_id: str) -> int:
    return _VENUE_OHLCV_PAGE_LIMIT.get(str(exchange_id or "").strip().lower(), CHUNK_LIMIT)


# Capped venues that ALSO expose a full-history public Trades feed we can
# aggregate into candles, bypassing the OHLC per-request cap. Kraken's Trades
# endpoint pages forward through the entire history from `since` (unlike its
# 720-capped OHLC endpoint), so trade reconstruction is the only way to backfill
# deep Kraken history.
_VENUE_TRADES_OHLCV: set[str] = {"kraken"}
TRADES_PAGE_LIMIT = 1000
_TRADES_CHECKPOINT_PAGES = 100  # flush finalized bars every ~100k trades


def _venue_builds_ohlcv_from_trades(exchange_id: str) -> bool:
    return str(exchange_id or "").strip().lower() in _VENUE_TRADES_OHLCV


def _fetch_trades_once(exchange, symbol: str, since: int | None, limit: int) -> list[dict[str, Any]]:
    retryable = _retryable_ccxt_errors()
    last_exc: Exception | None = None
    for attempt in range(5):
        try:
            return exchange.fetch_trades(symbol, since=since, limit=limit)
        except retryable as exc:  # type: ignore[misc]
            last_exc = exc
            time.sleep(min(60, 2 ** attempt))
        except Exception as exc:
            last_exc = exc
            break
    if last_exc:
        raise last_exc
    return []


def _bars_dict_to_frame(bars: dict[int, list[float]]) -> pd.DataFrame:
    if not bars:
        return _normalize_ohlcv_frame(pd.DataFrame())
    rows = [
        {
            "timestamp": pd.to_datetime(open_ms, unit="ms", utc=True),
            "open": o, "high": h, "low": l, "close": c, "volume": v,
        }
        for open_ms, (o, h, l, c, v) in sorted(bars.items())
    ]
    return _normalize_ohlcv_frame(pd.DataFrame(rows))


def _build_ohlcv_from_trades(
    exchange,
    ccxt_symbol: str,
    timeframe: str,
    start_ms: int,
    end_ms: int,
    progress_callback=None,
    checkpoint=None,
) -> pd.DataFrame:
    """Reconstruct OHLCV bars from a venue's paginated public Trades feed.

    Kraken's Trades endpoint pages forward through the FULL history from `since`
    (unlike its 720-capped OHLC endpoint), so aggregating trades into candles is
    the only way to backfill deep Kraken history. Trades arrive in time order, so
    aggregation streams into per-bucket accumulators; when a ``checkpoint`` is
    given, buckets before the currently-forming bar are finalized, flushed to it,
    and dropped — bounding memory and persisting progress on a multi-hour build.
    """
    tf_ms = _timeframe_to_ms(timeframe)
    cursor = max(0, int(start_ms))
    bound = int(end_ms)
    bars: dict[int, list[float]] = {}
    pages = 0

    while cursor <= bound:
        batch = _fetch_trades_once(exchange, ccxt_symbol, cursor, TRADES_PAGE_LIMIT)
        if not batch:
            break
        new_bars = 0
        for trade in batch:
            ts = int(trade.get("timestamp") or 0)
            if ts <= 0 or ts > bound:
                continue
            price = trade.get("price")
            if price is None:
                continue
            price = float(price)
            amount = float(trade.get("amount") or 0.0)
            bucket = (ts // tf_ms) * tf_ms
            acc = bars.get(bucket)
            if acc is None:
                bars[bucket] = [price, price, price, price, amount]
                new_bars += 1
            else:
                if price > acc[1]:
                    acc[1] = price
                if price < acc[2]:
                    acc[2] = price
                acc[3] = price
                acc[4] += amount

        last_ts = int(batch[-1].get("timestamp") or cursor)
        pages += 1
        if progress_callback is not None:
            # Progress counts candles built, not trades replayed.
            progress_callback(min(last_ts, bound), bound, new_bars)

        if checkpoint is not None and pages % _TRADES_CHECKPOINT_PAGES == 0:
            forming = (last_ts // tf_ms) * tf_ms
            done = {k: v for k, v in bars.items() if k < forming}
            if done:
                checkpoint(_bars_dict_to_frame(done))
                for k in done:
                    bars.pop(k, None)

        if len(batch) < TRADES_PAGE_LIMIT:
            break  # partial page => reached the tail of available trades
        # Trades are returned with ts >= cursor, so last_ts+1 always advances.
        cursor = last_ts + 1
        rate_limit = float(getattr(exchange, "rateLimit", 0) or 0)
        if rate_limit > 0:
            time.sleep(rate_limit / 1000.0)

    return _bars_dict_to_frame(bars)


def _forward_fill_ohlcv(frame: pd.DataFrame, tf_ms: int) -> pd.DataFrame:
    """Fill no-trade gaps with flat bars (O=H=L=C = prior close, volume 0).

    Candles reconstructed from a trades feed only exist for buckets that had
    trades, so thin/early history is riddled with holes that fail the gauntlet's
    gap gate. Exchange OHLC endpoints instead forward-fill empty periods with a
    flat bar; this makes a trade-built series follow that same convention
    (continuous, gap-free).

    HARDEN-DATA-OPS: callers apply this to the NEWLY-FETCHED window only, never
    to the merged series, and record what it fabricated via
    ``_fabricated_bar_ranges`` so the invented bars are marked in the lake
    metadata. Filling the merged frame also papered over every real exchange
    outage already in storage — permanently invisible to the quality gate.
    """
    if frame is None or frame.empty or len(frame) < 2:
        return frame
    frame = _normalize_ohlcv_frame(frame)
    start = _to_ms(frame["timestamp"].iloc[0])
    end = _to_ms(frame["timestamp"].iloc[-1])
    expected = (end - start) // tf_ms + 1
    if expected <= len(frame):
        return frame  # already continuous — nothing to fill
    full = pd.DatetimeIndex(
        pd.to_datetime(range(start, end + tf_ms, tf_ms), unit="ms", utc=True),
        name="timestamp",
    )
    filled = frame.set_index("timestamp").reindex(full)
    was_missing = filled["open"].isna()
    ff_close = filled["close"].ffill()
    for col in ("open", "high", "low", "close"):
        filled.loc[was_missing, col] = ff_close[was_missing]
    filled.loc[was_missing, "volume"] = 0.0
    return _normalize_ohlcv_frame(filled.reset_index())


def _is_cancellation(exc: BaseException) -> bool:
    """A cooperative job cancel raised out of a progress callback — not a venue
    failure, so it must never count against the candle breaker."""
    from forven.dataeng.jobs import JobCancelled

    return isinstance(exc, JobCancelled)


def _save_fetched_venue(
    target: dict[str, Any],
    timeframe: str,
    fetched: pd.DataFrame,
    *,
    synthetic_ranges: list[tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Persist a fetch whose destination is a venue series and describe it."""
    source, market, fs_symbol = target["source"], target["market"], target["fs_symbol"]
    added = save_venue_frame(fetched, source, market, fs_symbol, timeframe, synthetic_ranges=synthetic_ranges)
    if not venue_parquet_path(source, market, fs_symbol, timeframe).exists():
        raise RuntimeError(f"No OHLCV data fetched for {fs_symbol} {timeframe} from {source}")
    record = _footer_dataset_record(fs_symbol, timeframe, source, venue=(source, market))
    record.update(
        bars_fetched=int(len(fetched)),
        bars_new=int(added),
        destination="venue",
        venue=target["venue"],
        warning=(
            f"Stored as the separate {target['venue']} venue series; "
            "the canonical research series was not changed."
        ),
    )
    return record


def _fetch_ohlcv_polygon(
    symbol: str,
    timeframe: str,
    limit: int | None = 1000,
    since_ms: int | None = None,
    until_ms: int | None = None,
    all_available: bool = False,
    progress_callback=None,
) -> dict[str, Any]:
    """Fetch OHLCV data from Polygon.io and merge into local parquet store.
    Equity tickers own their canonical path; a Binance-listed pair lands in the
    polygon:spot venue series."""
    from forven.polygon_client import PolygonClient, PolygonError
    from forven.symbol_mapping import to_fs as sym_to_fs

    fs_symbol = sym_to_fs(symbol)
    now_ms = int(time.time() * 1000)
    target = _series_target("polygon", fs_symbol)
    if target["destination"] == "canonical":
        _enforce_series_venue(fs_symbol, timeframe, "polygon")  # refuse before fetching

    # Determine date range
    if since_ms is not None:
        from_date = datetime.fromtimestamp(since_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    elif all_available:
        from_date = "2015-01-01"  # Polygon has data from ~2003 for stocks
    else:
        # Default: fetch recent bars based on limit
        effective_limit = max(1, int(limit or 1000))
        tf_ms = _timeframe_to_ms(timeframe)
        start_ms = max(0, now_ms - int(effective_limit * tf_ms * 1.2))
        from_date = datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")

    if until_ms is not None:
        to_date = datetime.fromtimestamp(until_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    else:
        to_date = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")

    try:
        client = PolygonClient()
        fetched = client.fetch_aggs(symbol, timeframe, from_date, to_date)
    except PolygonError as exc:
        raise RuntimeError(f"Polygon fetch failed for {symbol} {timeframe}: {exc}") from exc
    finally:
        try:
            client.close()
        except Exception:
            pass

    # Polygon queries use whole dates. Trim the response to the requested
    # timestamps before publishing an intraday range.
    if since_ms is not None:
        fetched = fetched[fetched["timestamp"] >= pd.Timestamp(since_ms, unit="ms", tz="UTC")]
    if until_ms is not None:
        fetched = fetched[fetched["timestamp"] <= pd.Timestamp(until_ms, unit="ms", tz="UTC")]

    if progress_callback and not fetched.empty:
        progress_callback(0, 0, len(fetched))

    if target["destination"] == "venue":
        return _save_fetched_venue(target, timeframe, fetched)

    lock = _get_dataset_lock(fs_symbol, timeframe)
    with lock:
        # HARDEN-DATA-OPS (lake-overwrite-on-unreadable-read): the read LEADS a
        # replacing write, so an unreadable existing series must NOT be
        # swallowed into `current = None` — that silently replaced the whole
        # stored series with this one fetch window. Let it propagate; the
        # ingestion run reports FAILED and the lake is untouched.
        current = load_parquet(fs_symbol, timeframe)
        merged = merge_and_dedup(current, fetched)
        if merged.empty:
            raise RuntimeError(f"No OHLCV data fetched for {symbol} {timeframe} from Polygon")
        save_parquet(merged, fs_symbol, timeframe, source="polygon")

    base = _build_dataset_record(fs_symbol, timeframe, "polygon", merged)
    base["bars_fetched"] = int(len(fetched))
    base["bars_new"] = int(max(0, len(merged) - (len(current) if current is not None else 0)))
    base.update(destination="canonical", venue="canonical")
    return base


def fetch_ohlcv_chunked(
    symbol: str,
    timeframe: str,
    exchange_id: str = "binance",
    limit: int | None = 1000,
    since_ms: int | None = None,
    until_ms: int | None = None,
    all_available: bool = False,
    progress_callback = None,
    *,
    pages: DownloadPages | None = None,
) -> dict[str, Any]:
    # Route to Polygon for polygon exchange
    if exchange_id == "polygon":
        return _fetch_ohlcv_polygon(
            symbol=symbol,
            timeframe=timeframe,
            limit=limit,
            since_ms=since_ms,
            until_ms=until_ms,
            all_available=all_available,
            progress_callback=progress_callback,
        )

    fs_symbol = symbol_to_fs(symbol)
    exchange, ccxt_symbol, exchange_id = _resolve_ohlcv_target(exchange_id, symbol)
    # Venue-scoped writes (plan F1): a non-canonical exchange reads and writes its
    # own venue series end to end (snapshot, trades checkpoints, final merge); a
    # canonical write whose stored series belongs to another family is refused
    # here, before any page is fetched.
    target = _series_target(exchange_id, fs_symbol)
    venue_write = target["destination"] == "venue"
    if not venue_write:
        _enforce_series_venue(fs_symbol, timeframe, exchange_id)
    breaker = _candle_breaker(exchange_id)
    if not breaker.allow_request():
        raise RuntimeError(
            f"candle source {exchange_id} circuit is open after repeated failures; "
            f"failing fast for {ccxt_symbol} {timeframe} (half-open retrial in <=5min)"
        )
    now_ms = int(time.time() * 1000)
    tf_ms = _timeframe_to_ms(timeframe)

    # Only the all_available branch needs the existing frame up front; the
    # since_ms (keep-alive/incremental) and limit branches never read it, so
    # loading it here was a pure full-file read wasted on every keep-alive.
    snapshot: pd.DataFrame | None = None
    if all_available:
        # Also propagates (HARDEN-DATA-OPS): treating an unreadable series as
        # absent here used to send the run off to re-download the FULL history
        # before the merge read below hit the same corruption and failed anyway.
        # Fail fast on the read instead of paying for a doomed backfill.
        snapshot = (
            load_venue_frame(exchange_id, target["market"], fs_symbol, timeframe)
            if venue_write
            else load_parquet(fs_symbol, timeframe)
        )
    fetched_blocks: list[pd.DataFrame] = []

    end_ms_to_use = until_ms if until_ms is not None else (now_ms + tf_ms)

    # Kraken's REST OHLC endpoint returns at most ~N candles per request as the
    # window [since, now], and — the actual crash — rejects `since=0`/tiny values
    # with EGeneral:Invalid arguments (an input-validation quirk, NOT a "too far
    # back" limit: a valid old timestamp returns the recent window fine). Since
    # every request ends at now, deeper history than ~N bars back can't be paged
    # in one shot; larger local datasets are built by ACCUMULATION (each fetch
    # merges its recent window into the lake, so repeated/keep-alive downloads
    # grow it forward over time — which is why >N bars can already exist on disk).
    #
    # So: never send the since=0 that crashes, collapse an unservable request to
    # the recent window the venue CAN return, and MERGE (never truncate — the
    # merge below preserves everything already accumulated). Warn only when the
    # user EXPLICITLY picked a start date older than the reachable window; an
    # "all available" checkbox and a default/large bar-count are not shortfalls.
    capped_note: str | None = None
    venue_cap = _venue_ohlcv_max_bars(exchange_id)
    trades_venue = _venue_builds_ohlcv_from_trades(exchange_id)

    # Trades-venues (Kraken) get FULL history: a deep request is served by
    # reconstructing candles from the uncapped Trades feed instead of the
    # 720-capped OHLC endpoint. "Deep" = all_available, an explicit start older
    # than the OHLC window, or a bar-count beyond the cap. Recent/small requests
    # still take the fast OHLC path (much cheaper than replaying trades).
    use_trades = False
    if trades_venue and venue_cap is not None:
        reachable_start = now_ms - venue_cap * tf_ms
        if all_available:
            use_trades = True
        elif since_ms is not None and int(since_ms) < reachable_start:
            use_trades = True
        elif since_ms is None and limit is not None and int(limit) > venue_cap:
            use_trades = True

    if venue_cap is not None and not trades_venue:
        # Capped venue with NO trades fallback: collapse an unservable request to
        # the recent window (never send the since=0 that 400s) and MERGE, warning
        # only when the user explicitly picked a start older than the window.
        reachable_start = now_ms - venue_cap * tf_ms
        explicit_since_too_old = (
            not all_available
            and since_ms is not None
            and int(since_ms) < reachable_start
        )
        limit_branch_overshoots = (
            not all_available
            and since_ms is None
            and limit is not None
            and int(limit) > venue_cap
        )
        if all_available or explicit_since_too_old or limit_branch_overshoots:
            if explicit_since_too_old:
                capped_note = (
                    f"{exchange_id}'s history API returns at most ~{venue_cap} "
                    f"{timeframe} candles per request, so the earlier part of the "
                    f"requested range wasn't available — the most recent window was "
                    f"downloaded and merged."
                )
            all_available = False
            since_ms = None
            limit = venue_cap

    def _trades_checkpoint(partial: pd.DataFrame) -> None:
        # Persist finalized bars mid-build so a long full-history run is durable
        # and its progress is visible in the lake. Runs before the final merge
        # below acquires the same lock (sequential, no nesting).
        if partial is None or partial.empty:
            return
        if venue_write:
            save_venue_frame(partial, exchange_id, target["market"], fs_symbol, timeframe)
            return
        cp_lock = _get_dataset_lock(fs_symbol, timeframe)
        with cp_lock:
            # Propagates on an unreadable snapshot (HARDEN-DATA-OPS): this
            # checkpoint SAVES, so treating a corrupt cold file as absent would
            # replace the stored series mid-build. Raising aborts the trades
            # build and the ingestion run reports FAILED.
            cp_current = load_parquet(fs_symbol, timeframe)
            cp_merged = _drop_unclosed_bars(merge_and_dedup(cp_current, partial), tf_ms, now_ms)
            if not cp_merged.empty:
                save_parquet(cp_merged, fs_symbol, timeframe, source=exchange_id)

    def _trades_window(start: int, end: int) -> pd.DataFrame:
        return _build_ohlcv_from_trades(
            exchange, ccxt_symbol, timeframe, start, end,
            progress_callback=progress_callback, checkpoint=_trades_checkpoint,
        )

    page_limit = _venue_ohlcv_page_limit(exchange_id)

    def _candle_window(start: int, end: int) -> pd.DataFrame:
        return _fetch_range(
            exchange, ccxt_symbol, timeframe, start, end,
            limit_per_call=page_limit, progress_callback=progress_callback,
            pages=pages, exchange_id=exchange_id,
        )

    try:
        if use_trades:
            if all_available and snapshot is not None and not snapshot.empty:
                # Fill only the gaps around what's already accumulated.
                earliest = _to_ms(snapshot["timestamp"].iloc[0])
                latest = _to_ms(snapshot["timestamp"].iloc[-1])
                if latest + tf_ms <= end_ms_to_use:
                    fetched_blocks.append(_trades_window(latest + tf_ms, end_ms_to_use))
                if earliest - tf_ms > 0:
                    fetched_blocks.append(_trades_window(0, earliest - tf_ms))
            elif all_available:
                fetched_blocks.append(_trades_window(0, end_ms_to_use))
            elif since_ms is not None:
                fetched_blocks.append(_trades_window(int(since_ms), end_ms_to_use))
            else:  # bar-count beyond the cap
                fetched_blocks.append(_trades_window(now_ms - int(limit) * tf_ms, end_ms_to_use))
        elif all_available:
            if snapshot is not None and not snapshot.empty:
                earliest = _to_ms(snapshot["timestamp"].iloc[0])
                latest = _to_ms(snapshot["timestamp"].iloc[-1])
                if latest + tf_ms <= end_ms_to_use:
                    fetched_blocks.append(_candle_window(latest + tf_ms, end_ms_to_use))
                if earliest - tf_ms > 0:
                    fetched_blocks.append(_candle_window(0, earliest - tf_ms))
            else:
                fetched_blocks.append(_candle_window(0, end_ms_to_use))
        elif since_ms is not None:
            fetched_blocks.append(_candle_window(int(since_ms), end_ms_to_use))
        else:
            effective_limit = max(1, int(limit or 1000))
            if effective_limit <= page_limit:
                rows = _fetch_ohlcv_once(exchange, ccxt_symbol, timeframe, None, effective_limit)
                fetched_blocks.append(_rows_to_frame(rows))
            else:
                start_ms = _estimate_limit_window_start(effective_limit, timeframe, pages.started_ms if pages else now_ms)
                fetched_blocks.append(_candle_window(start_ms, end_ms_to_use))
    except CheckpointError:
        raise
    except Exception as exc:
        # A venue error (network/HTTP/exchange) counts against the breaker so a
        # dead venue fails fast after 3 strikes instead of paying the full
        # retry ladder per symbol. Empty windows never reach here (not errors),
        # and neither does a job cancel.
        if not _is_cancellation(exc):
            breaker.record_failure()
        raise
    breaker.record_success()

    # HARDEN-DATA-OPS (forward-filled-bars-unmarked): trade-reconstructed candles
    # skip no-trade buckets, so each fetched WINDOW is forward-filled to a
    # continuous series (exchange-OHLC convention) before it is merged.
    #
    # Per block, and BEFORE the merge, deliberately — the fill used to run on the
    # whole merged frame. That healed an already-stored gappy trade-built series,
    # but it also (a) fabricated flat bars across every real exchange outage in
    # the stored history, hiding it from the gap gate forever, and (b) is unsafe
    # once blocks are filled separately: the gap-fill shape here is two windows
    # either side of the existing snapshot, and filling their concatenation would
    # manufacture flat bars right across the snapshot's own range. Healing a
    # stored gappy series is now the backfill/gap-repair path's job, which
    # re-fetches the missing bars instead of inventing them.
    synthetic_ranges: list[tuple[int, int]] = []
    if use_trades and fetched_blocks:
        filled_blocks: list[pd.DataFrame] = []
        for block in fetched_blocks:
            filled = _forward_fill_ohlcv(block, tf_ms)
            synthetic_ranges.extend(_fabricated_bar_ranges(block, filled))
            filled_blocks.append(filled)
        fetched_blocks = filled_blocks

    fetched = merge_and_dedup(None, pd.concat(fetched_blocks, ignore_index=True) if fetched_blocks else None)

    if venue_write:
        record = _save_fetched_venue(target, timeframe, fetched, synthetic_ranges=synthetic_ranges or None)
        if capped_note is not None:
            record.update(capped=True, warning=f"{capped_note} {record['warning']}")
        return record

    lock = _get_dataset_lock(fs_symbol, timeframe)
    with lock:
        # Fast path for the incremental fetch (keep-alive, tail extension,
        # catch-up): strictly-newer closed bars append to the tail sidecar in
        # O(new bars) — no full read, no whole-file rewrite. Falls through to
        # the full merge path on first-time fetch, overlap (possible
        # restatement — the revision log must see the prior values), or any
        # bounds problem.
        # A trades-built deep backfill spans old→now and MUST take the full merge
        # path — the tail-append fast-path below would keep only strictly-newer
        # bars and silently drop everything it backfilled.
        if since_ms is not None and not use_trades and fetched.empty and (
            parquet_path(fs_symbol, timeframe).exists() or tail_path(fs_symbol, timeframe).exists()
        ):
            # Incremental fetch found nothing new: do NOT pay a full
            # read + whole-file rewrite of unchanged data (the old path did).
            record = _footer_dataset_record(fs_symbol, timeframe, exchange_id)
            record.update(bars_fetched=0, bars_new=0, destination="canonical", venue="canonical")
            return record

        if since_ms is not None and not use_trades and not fetched.empty:
            appended = _append_bars_locked(fs_symbol, timeframe, fetched, source=exchange_id)
            if appended is not None:
                record = _footer_dataset_record(fs_symbol, timeframe, exchange_id)
                record.update(
                    bars_fetched=int(len(fetched)), bars_new=int(appended),
                    destination="canonical", venue="canonical",
                )
                return record

        # HARDEN-DATA-OPS (lake-overwrite-on-unreadable-read): this read leads a
        # REPLACING write. Swallowing the exception into `current = None` turned
        # a transiently-locked or corrupt cold parquet into "series absent", and
        # the save below then overwrote years of OHLCV with this one fetch window
        # and unlinked the tail — silent, unrecoverable, traced only by the DEBUG
        # line that used to sit here. Propagate instead: the ingestion run
        # already surfaces FAILED, and the lake is left intact.
        current = load_parquet(fs_symbol, timeframe)
        merged = merge_and_dedup(current, fetched)
        # (The forward fill now runs per fetched BLOCK, before this merge — see
        # the synthetic_ranges build above.)
        # Never persist the in-progress bar: a fetch reaches now+tf, so the last
        # row is typically the forming candle. Drop any unclosed bar (and clean a
        # previously-persisted one) before writing the lake.
        merged = _drop_unclosed_bars(merged, tf_ms, now_ms)
        if merged.empty:
            raise RuntimeError(f"No OHLCV data fetched for {ccxt_symbol} {timeframe}")
        save_parquet(
            merged, fs_symbol, timeframe, source=exchange_id,
            synthetic_ranges=synthetic_ranges or None,
        )

    base = _build_dataset_record(fs_symbol, timeframe, exchange_id, merged)
    base["bars_fetched"] = int(len(fetched))
    base["bars_new"] = int(max(0, len(merged) - (len(current) if current is not None else 0)))
    base.update(destination="canonical", venue="canonical")
    if capped_note is not None:
        base["capped"] = True
        base["warning"] = capped_note
    return base


# Ingestion runs are `download` jobs in the one Data Manager job store
# (forven.dataeng.jobs / forven.dataeng.acquire). These wrappers keep the old
# run payload for the /data page, coverage.ensure_coverage and the catch-up
# bootstrap: id, symbol, timeframe, source, status (pending | running |
# completed | failed), since_ms/until_ms/all_available, bars_fetched,
# bars_new, started_at, completed_at, error, warning, capped.


def get_active_ingestion_runs() -> list[dict[str, Any]]:
    """The most recent download runs (newest first, at most 500), any status."""
    from forven.dataeng.acquire import ingestion_runs

    return ingestion_runs()


def get_ingestion_run(run_id: str) -> dict | None:
    """Keyed lookup of one download run in the old payload shape, or None."""
    from forven.dataeng.acquire import ingestion_run

    return ingestion_run(str(run_id))


def submit_ingestion(
    symbol: str,
    timeframe: str,
    exchange: str = "binance",
    limit: int | None = 1000,
    since_ms: int | None = None,
    until_ms: int | None = None,
    all_available: bool = False,
    *,
    origin: str = "user",
) -> dict:
    """Queue one download (a `download` job, deduplicated per series) and
    return it as an ingestion run."""
    from forven.dataeng.acquire import submit_ingestion_run

    return submit_ingestion_run(
        symbol,
        timeframe,
        exchange=exchange,
        limit=limit,
        since_ms=since_ms,
        until_ms=until_ms,
        all_available=all_available,
        origin=origin,
    )


def get_dataset_detail(symbol: str, timeframe: str) -> dict[str, Any]:
    fs_symbol = symbol_to_fs(symbol)
    path = parquet_path(fs_symbol, timeframe)
    datasets = scan_datasets()
    match = next((d for d in datasets if d["symbol"] == fs_symbol and d["timeframe"] == timeframe), None)
    if match is None:
        raise FileNotFoundError(f"dataset not found: {fs_symbol} {timeframe}")
    updated_mtime: float | None = None
    for candidate in (path, tail_path(fs_symbol, timeframe)):
        try:
            mtime = candidate.stat().st_mtime
        except OSError:
            continue
        if updated_mtime is None or mtime > updated_mtime:
            updated_mtime = mtime
    return {
        **match,
        "updated_at": _to_iso(datetime.fromtimestamp(updated_mtime, tz=timezone.utc)) if updated_mtime else None,
        "parquet_exists": path.exists(),
        "checksum": compute_checksum(fs_symbol, timeframe),
    }


def _drop_catalog_coverage(symbol: str, timeframe: str, path: Path) -> None:
    """Remove a deleted series' DuckDB coverage rows (HARDEN-DATA-OPS).

    Coverage rows used to outlive the parquet forever: the ghost's end_ts never
    advances, so it sat at the head of the staleness-ordered catch-up plan and
    burned a batch slot on every run — while ALSO counting as "covered", which
    suppressed the bootstrap task that would have re-created the series. Purely
    best-effort: the data-engine catalog is an accelerator, never a gate on a
    delete the operator asked for."""
    try:
        from forven.dataeng.catalog import Catalog

        catalog = Catalog()
        # Two passes on purpose: the exact stored path is the precise match, but
        # a row written under a differently-normalized path would survive it, so
        # sweep the (symbol, timeframe) as well.
        catalog.delete_series_coverage(path=path)
        catalog.delete_series_coverage(symbol=symbol_to_fs(symbol), timeframe=str(timeframe))
    except Exception as exc:
        log.debug("catalog coverage cleanup skipped for %s %s: %s", symbol, timeframe, exc)


def trash_dataset(
    symbol: str,
    timeframe: str,
    *,
    reason: str = "deleted",
    origin: str = "user",
) -> dict[str, Any] | None:
    """Move a canonical OHLCV series (cold file + tail sidecar, together) to
    the Data Manager trash (forven/dataeng/storage.py) and drop its catalog
    coverage. Restorable until the trash retention expires. Returns the
    ``TrashItem``, or None when the series is not stored. Consumer checks are
    the caller's job (api_domains/data_ops.delete_check)."""
    from forven.dataeng import storage

    fs_symbol = symbol_to_fs(symbol)
    path = parquet_path(symbol, timeframe)
    tail = tail_path(symbol, timeframe)
    with _get_dataset_lock(symbol, timeframe):
        if not path.exists() and not tail.exists():
            return None
        item = storage.trash_paths(
            [path, tail],
            kind="series",
            label=f"{fs_symbol} {timeframe}",
            reason=reason,
            series={"symbol": fs_symbol, "timeframe": str(timeframe), "stream": "ohlcv", "venue": "canonical"},
            origin=origin,
        )
    if item is None:
        return None
    _drop_catalog_coverage(symbol, timeframe, path)
    # Remove a now-empty symbol directory for cleanliness (rmdir refuses a
    # folder that still holds anything, e.g. backups).
    parent = path.parent
    if parent.exists() and not any(parent.glob("*.parquet")):
        try:
            parent.rmdir()
        except Exception:
            pass
    _invalidate_catalog_cache()
    days = int(storage.storage_settings()["trash_retention_days"])
    _log_data_action(
        "dataset_delete",
        f"Deleted dataset {fs_symbol} {timeframe} — moved to the trash (restorable for {days} days)",
        level="warning",
        symbol=fs_symbol,
        timeframe=timeframe,
        trash_id=item["id"],
        origin=origin,
        reason=reason,
    )
    return item


def delete_dataset(symbol: str, timeframe: str) -> bool:
    """Legacy entry point: move the series to the trash (see trash_dataset)."""
    return trash_dataset(symbol, timeframe) is not None


# A leftover .tmp lingers forever, so cleanup only needs to *eventually* catch it.
# An hour is comfortably longer than any real save_parquet write (sub-second), so a
# fresh/in-flight .tmp is never mistaken for a crash artifact even under heavy I/O.
_STALE_TMP_SECONDS = 3600


def _find_parquet_orphans() -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Locate storage-drift artifacts in the OHLCV lake WITHOUT logging or deleting.

    Each orphan carries ``safe_delete``, which is True ONLY for unambiguous junk:
    a STALE ``.tmp`` write artifact (a fresh one is an in-flight ``save_parquet``
    tmp→os.replace write and must never be touched) or a ZERO-BYTE parquet. A
    non-empty parquet that merely failed to read is reported with
    ``safe_delete=False`` — it may be transiently locked (common on Windows during a
    concurrent write), so it is surfaced for review but never auto-deleted.
    ``cataloged_missing`` = catalogued series whose backing parquet has vanished
    (rare; the catalogue is file-derived). Shared by the scan + cleanup paths.
    """
    orphans: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    now = time.time()

    if DATA_DIR.exists():
        for symbol_dir in sorted(DATA_DIR.iterdir()):
            if not symbol_dir.is_dir():
                continue
            symbol = symbol_dir.name
            for tmp_file in sorted(symbol_dir.glob("*.tmp")):
                try:
                    stat = tmp_file.stat()
                except OSError:
                    continue
                # A fresh .tmp is almost certainly an in-flight save_parquet write;
                # deleting it would corrupt that write. Only a stale one is leftover.
                if now - stat.st_mtime < _STALE_TMP_SECONDS:
                    continue
                orphans.append({
                    "symbol": symbol,
                    "timeframe": Path(tmp_file.stem).stem,  # "5m.parquet.tmp" -> "5m"
                    "path": str(tmp_file),
                    "size_bytes": int(stat.st_size),
                    "reason": "stale temp file",
                    "safe_delete": True,
                })
            for tail_file in sorted(symbol_dir.glob("*.parquet.tail")):
                try:
                    tail_stat = tail_file.stat()
                except OSError:
                    continue
                cold_sibling = Path(str(tail_file)[: -len(".tail")])
                # "5m.parquet.tail" -> timeframe "5m"
                tail_tf = Path(tail_file.stem).stem
                if tail_stat.st_size == 0:
                    orphans.append({
                        "symbol": symbol, "timeframe": tail_tf, "path": str(tail_file),
                        "size_bytes": 0, "reason": "empty tail sidecar", "safe_delete": True,
                    })
                elif not cold_sibling.exists():
                    # A tail can only be created next to an existing cold file;
                    # a stranded one holds real bars — review, never auto-delete.
                    orphans.append({
                        "symbol": symbol, "timeframe": tail_tf, "path": str(tail_file),
                        "size_bytes": int(tail_stat.st_size),
                        "reason": "tail sidecar without cold file — review manually",
                        "safe_delete": False,
                    })
            for pq_file in sorted(symbol_dir.glob("*.parquet")):
                timeframe = pq_file.stem
                seen.add((symbol, timeframe))
                try:
                    size = pq_file.stat().st_size
                except OSError:
                    continue
                if size == 0:
                    orphans.append({
                        "symbol": symbol, "timeframe": timeframe, "path": str(pq_file),
                        "size_bytes": 0, "reason": "empty file", "safe_delete": True,
                    })
                    continue
                try:
                    record = _dataset_from_file(pq_file, symbol, timeframe)
                    rows = int(record.get("row_count", 0) or 0)
                except Exception:
                    # Non-empty but unreadable — could be a transient lock, NOT
                    # safe to auto-delete. Surface for manual review only.
                    orphans.append({
                        "symbol": symbol, "timeframe": timeframe, "path": str(pq_file),
                        "size_bytes": int(size), "reason": "unreadable — review manually", "safe_delete": False,
                    })
                    continue
                if rows <= 0:
                    orphans.append({
                        "symbol": symbol, "timeframe": timeframe, "path": str(pq_file),
                        "size_bytes": int(size), "reason": "no rows — review manually", "safe_delete": False,
                    })

    cataloged_missing: list[dict[str, str]] = []
    for dataset in scan_datasets(force=True):
        sym = str(dataset.get("symbol") or "")
        tf = str(dataset.get("timeframe") or "")
        if (sym, tf) not in seen and not parquet_path(sym, tf).exists():
            cataloged_missing.append({"symbol": sym, "timeframe": tf})

    return orphans, cataloged_missing


def scan_parquet_orphans() -> dict[str, Any]:
    """Read-only storage-drift scan. Logs an ``orphan_scan`` action to the Data Log
    ONLY when drift is found, so the operator can re-scan freely without audit spam."""
    orphans, cataloged_missing = _find_parquet_orphans()
    if orphans or cataloged_missing:
        cleanable = sum(1 for orphan in orphans if orphan.get("safe_delete"))
        _log_data_action(
            "orphan_scan",
            f"Orphan scan: {len(orphans)} orphaned file(s) ({cleanable} auto-cleanable), "
            f"{len(cataloged_missing)} missing parquet",
            level="warning",
            orphan_count=len(orphans),
            cleanable=cleanable,
            missing_count=len(cataloged_missing),
        )
    return {
        "orphans": orphans,
        "cataloged_missing": cataloged_missing,
        "scanned_at": _now_iso(),
        "orphan_count": len(orphans),
    }


def cleanup_parquet_orphans() -> dict[str, Any]:
    """Move ONLY the unambiguously-safe orphans (stale ``.tmp`` + zero-byte
    parquet) to the Data Manager trash; orphans flagged ``safe_delete=False`` are
    left for manual review so a transiently-locked healthy parquet is never
    touched. Logs an ``orphan_cleanup`` action when anything is moved."""
    from forven.dataeng import storage

    orphans, _missing = _find_parquet_orphans()
    removed = 0
    skipped = 0
    bytes_freed = 0
    for orphan in orphans:
        if not orphan.get("safe_delete"):
            skipped += 1
            continue
        candidate = Path(str(orphan.get("path") or ""))
        try:
            item = storage.trash_paths(
                [candidate],
                kind="legacy",
                label=f"{orphan.get('symbol')}/{candidate.name}",
                reason=f"orphan cleanup: {orphan.get('reason')}",
            )
            if item is not None:
                bytes_freed += int(item["bytes"])
                removed += 1
        except (OSError, ValueError) as exc:
            log.warning("orphan cleanup: could not move %s to the trash: %s", candidate, exc)
    if removed:
        _invalidate_catalog_cache()
        _log_data_action(
            "orphan_cleanup",
            f"Moved {removed} orphaned file(s) ({bytes_freed:,} bytes) to the trash"
            + (f"; {skipped} left for review" if skipped else ""),
            removed=removed,
            bytes_freed=bytes_freed,
            skipped=skipped,
        )
    return {
        "removed": removed,
        "skipped": skipped,
        "bytes_freed": bytes_freed,
        "scanned": len(orphans),
        "scanned_at": _now_iso(),
    }


def dataset_ohlcv(symbol: str, timeframe: str, limit: int = 100, *, before: object | None = None) -> dict[str, Any]:
    """Most-recent ``limit`` bars for the data viewer.

    Project only bar opens across history, then load the requested price
    window with the same cold/tail merge as replays. This also handles gaps
    or a partially compacted series without counting a repeated bar twice.

    The optional research holdout cutoff excludes bars at or after that time
    from both prices and the reported count and bounds.
    """
    fs_symbol = symbol_to_fs(symbol)
    capped = max(1, int(limit))
    before_ts = _utc_bound(before)
    try:
        stamps = _stored_timestamp_index(fs_symbol, timeframe)
        if before_ts is not None:
            stamps = stamps[:stamps.searchsorted(before_ts)]
        if not len(stamps):
            raise FileNotFoundError(f"No bars in the requested window for {fs_symbol} {timeframe}")
        window = stamps[-capped:]
        rows = read_lake_frame(fs_symbol, timeframe, start=window[0], end=window[-1])
        if rows is None or not pd.DatetimeIndex(rows["timestamp"]).equals(window):
            raise ValueError("Stored candles changed during the windowed read")
        rows["timestamp"] = rows["timestamp"].map(_to_iso)
        return {
            "symbol": fs_symbol,
            "timeframe": timeframe,
            "source": get_dataset_source(symbol, timeframe) or "local",
            "is_fallback": False,
            "start": _to_iso(stamps[0]),
            "end": _to_iso(stamps[-1]),
            "row_count": len(stamps),
            "data": rows.to_dict("records"),
        }
    except FileNotFoundError:
        raise
    except Exception as exc:
        log.warning("windowed dataset_ohlcv failed for %s %s; full-load fallback: %s", fs_symbol, timeframe, exc)

    frame = load_parquet(fs_symbol, timeframe)
    if frame is None or frame.empty:
        raise FileNotFoundError(f"dataset not found: {fs_symbol} {timeframe}")
    if before_ts is not None:
        frame = frame[pd.to_datetime(frame["timestamp"], utc=True, errors="coerce") < before_ts]
        if frame.empty:
            raise FileNotFoundError(f"dataset has no bars before {before_ts.isoformat()}: {fs_symbol} {timeframe}")
    rows = frame.tail(capped).copy()
    rows["timestamp"] = rows["timestamp"].map(_to_iso)
    records = rows.to_dict("records")
    return {
        "symbol": fs_symbol,
        "timeframe": timeframe,
        "source": get_dataset_source(symbol, timeframe) or "local",
        "is_fallback": False,
        "start": _to_iso(frame["timestamp"].iloc[0]),
        "end": _to_iso(frame["timestamp"].iloc[-1]),
        "row_count": int(len(frame)),
        "data": records,
    }


def _freshness_for(timeframe: str, last_ts: pd.Timestamp) -> dict[str, Any]:
    """Freshness block of a quality report, classified through the freshness
    SLA at the pipeline tier — the gauntlet data gate's own rule — so the
    report can never call "fresh" what the gate blocks."""
    from forven.dataeng import sla

    last_ts = last_ts.tz_localize("UTC") if last_ts.tzinfo is None else last_ts.tz_convert("UTC")
    lag = sla.lag_seconds(last_ts) or 0.0
    try:
        allowed = sla.allowed_lag_seconds(timeframe, "pipeline")
        state = sla.classify(lag, timeframe, "pipeline")
    except ValueError:  # unrecognised timeframe: report the age, judge nothing
        allowed, state = None, "fresh"
    return {
        "last_update": _to_iso(last_ts),
        "hours_ago": round(lag / 3600.0, 3),
        "is_stale": state != "fresh",
        "state": state,
        "allowed_hours": round(allowed / 3600.0, 3) if allowed is not None else None,
    }


def compute_data_quality(symbol: str, timeframe: str) -> dict[str, Any]:
    """Quality report of a canonical OHLCV series in the legacy ``/data/quality``
    shape, scored by the one rubric (forven/dataeng/quality.py) and returned as
    ``quality_score``/``quality_issues``. ``gaps`` counts missing bars,
    ``outliers.close`` extreme log returns (8 sigma), ``outliers.volume``
    volumes beyond 3 sigma; ``gap_details`` lists the first 200 holes."""
    from forven.dataeng import quality

    fs_symbol = symbol_to_fs(symbol)
    tf_ms = _timeframe_to_ms(timeframe)
    paths = [p for p in (parquet_path(fs_symbol, timeframe), tail_path(fs_symbol, timeframe)) if p.exists()]
    if not paths:
        raise FileNotFoundError(f"dataset not found: {fs_symbol} {timeframe}")
    stats = quality.compute_stats(paths, tf_ms)
    if not stats["rows"]:
        raise FileNotFoundError(f"dataset not found: {fs_symbol} {timeframe}")
    score, issues = quality.score(stats)
    start = pd.Timestamp(stats["first_ms"], unit="ms", tz="UTC")
    end = pd.Timestamp(stats["last_ms"], unit="ms", tz="UTC")
    return {
        "symbol": fs_symbol,
        "timeframe": timeframe,
        "row_count": int(stats["rows"]),
        "start": _to_iso(start),
        "end": _to_iso(end),
        "duration_days": round(max(0.0, (end - start).total_seconds() / 86400.0), 6),
        "gaps": int(stats["missing_bars"]),
        "gap_details": [
            {"timestamp": _to_iso(pd.Timestamp(first, unit="ms", tz="UTC")) or "", "gap_size": f"{bars} bars"}
            for first, _last, bars in quality.list_gaps(paths, tf_ms)[:200]
        ],
        "null_values": int(stats["null_rows"]),
        "price_range": {"min": stats["price_min"] or 0.0, "max": stats["price_max"] or 0.0},
        "volume_stats": {
            "min": stats["volume_min"] or 0.0,
            "max": stats["volume_max"] or 0.0,
            "avg": stats["volume_avg"] or 0.0,
        },
        "outliers": {"close": int(stats["outliers"]), "volume": int(stats["volume_outliers"])},
        "integrity": {
            "invalid_high_low": int(stats["invalid_high_low"]),
            "invalid_close_range": int(stats["invalid_range"]),
        },
        "freshness": _freshness_for(timeframe, end),
        "quality_score": score,
        "quality_issues": issues,
    }


def compute_data_health() -> dict[str, Any]:
    datasets = scan_datasets()
    total_bytes = 0
    total_files = 0
    latest_end: str | None = None
    for item in datasets:
        path = parquet_path(item["symbol"], item["timeframe"])
        if path.exists():
            total_files += 1
            try:
                total_bytes += int(path.stat().st_size)
            except Exception:
                pass
            try:
                tail = tail_path(item["symbol"], item["timeframe"])
                if tail.exists():
                    total_bytes += int(tail.stat().st_size)
            except Exception:
                pass
        end_ts = item.get("end_ts")
        if isinstance(end_ts, str) and end_ts:
            if latest_end is None or end_ts > latest_end:
                latest_end = end_ts

    db_path = Path(FORVEN_DB)
    wal_path = Path(str(db_path) + "-wal")

    return {
        "db_path": str(db_path),
        "db_size_bytes": int(db_path.stat().st_size) if db_path.exists() else 0,
        "db_exists": db_path.exists(),
        "wal_present": wal_path.exists(),
        "wal_size_bytes": int(wal_path.stat().st_size) if wal_path.exists() else 0,
        "dataset_count": len(datasets),
        "total_parquet_files": total_files,
        "total_parquet_bytes": total_bytes,
        "last_ingestion_at": latest_end,
        "last_ingestion_status": "completed" if latest_end else None,
        "orphan_count": 0,
        "quality_avg_score": None,
        "checked_at": _now_iso(),
    }


def _decode_csv_content(content: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "latin1"):
        try:
            return content.decode(encoding)
        except Exception:
            continue
    return content.decode("utf-8", errors="ignore")


def _cell_is_numeric(value: Any) -> bool:
    text = str(value).strip().replace(",", "")
    if not text:
        return False
    try:
        float(text)
        return True
    except ValueError:
        return False


# Positional layouts for headerless exchange dumps (no column names). Keyed by
# column count. Kraken's downloadable OHLCVT export is the 7-column shape
# (timestamp, O, H, L, C, volume, trades); some variants insert a vwap column
# (8). Only the OHLCV columns are consumed downstream; extras are ignored.
_HEADERLESS_OHLCV_LAYOUTS: dict[int, list[str]] = {
    6: ["timestamp", "open", "high", "low", "close", "volume"],
    7: ["timestamp", "open", "high", "low", "close", "volume", "trades"],
    8: ["timestamp", "open", "high", "low", "close", "vwap", "volume", "trades"],
}


def _read_uploaded_csv(text: str) -> pd.DataFrame:
    """Parse an uploaded CSV, transparently handling headerless exchange dumps.

    A file whose first row is entirely numeric (e.g. Kraken's OHLCVT export) has
    no header — pandas would otherwise consume that first data row as column
    names. We detect that and re-read positionally, assigning canonical OHLCV
    names by column count so the normal mapping/parse path just works.
    """
    frame = pd.read_csv(io.StringIO(text))
    frame.columns = [str(c).strip() for c in frame.columns]
    if frame.columns.size and all(_cell_is_numeric(c) for c in frame.columns):
        frame = pd.read_csv(io.StringIO(text), header=None)
        ncols = int(frame.shape[1])
        layout = _HEADERLESS_OHLCV_LAYOUTS.get(ncols)
        if layout is None:
            raise ValueError(
                f"CSV has no header row and an unrecognized {ncols}-column layout. "
                f"Add a header line such as 'timestamp,open,high,low,close,volume'."
            )
        frame.columns = layout
    return frame


def _parse_timestamp_series(
    series: pd.Series, date_format: str | None = None, timezone_name: str | None = None
) -> pd.Series:
    """Timestamps → tz-aware UTC, auto-detecting epoch (s/ms/us/ns) columns.

    Exchange dumps ship raw epoch integers (Kraken uses seconds); parsing those
    as datetime strings silently yields 1970. When an explicit ``date_format`` is
    given we honour it; otherwise a mostly-numeric column is treated as epoch and
    the unit is inferred from magnitude, and anything else is parsed as a datetime
    string. Naive date/times are read in ``timezone_name`` (default UTC); epoch
    numbers and strings that carry an offset are absolute and ignore it.
    """
    if not date_format:
        numeric = pd.to_numeric(series, errors="coerce")
        if len(numeric) and numeric.notna().mean() >= 0.9:
            magnitude = float(numeric.dropna().abs().median() or 0.0)
            if magnitude >= 1e17:
                unit = "ns"
            elif magnitude >= 1e14:
                unit = "us"
            elif magnitude >= 1e11:
                unit = "ms"
            else:
                unit = "s"
            return pd.to_datetime(numeric, unit=unit, utc=True, errors="coerce")
    try:
        parsed = pd.to_datetime(series, format=date_format or None, errors="coerce")
    except (TypeError, ValueError):  # mixed UTC offsets: each string is absolute
        return pd.to_datetime(series, format=date_format or None, utc=True, errors="coerce")
    if not isinstance(parsed.dtype, pd.DatetimeTZDtype):
        parsed = parsed.dt.tz_localize(timezone_name or "UTC", ambiguous="NaT", nonexistent="NaT")
    return parsed.dt.tz_convert("UTC")


def _suggest_csv_mapping(columns: list[str]) -> tuple[str | None, dict[str, str], dict[str, bool]]:
    lower_map = {c.lower(): c for c in columns}
    timestamp_candidates = ["timestamp", "time", "datetime", "date", "ts"]
    ts_col = next((lower_map[c] for c in timestamp_candidates if c in lower_map), None)

    mappings: dict[str, str] = {}
    for canonical, aliases in {
        "open": ["open", "o"],
        "high": ["high", "h"],
        "low": ["low", "l"],
        "close": ["close", "c", "adj_close", "adjclose"],
        "volume": ["volume", "vol", "v"],
    }.items():
        mapped = next((lower_map[a] for a in aliases if a in lower_map), "")
        mappings[canonical] = mapped

    required = {name: bool(mappings.get(name)) for name in ("open", "high", "low", "close", "volume")}
    return ts_col, mappings, required


def preview_csv(content: bytes) -> dict[str, Any]:
    """Legacy /api/upload/csv/preview payload, built on the import preview
    (forven.dataeng.acquire.preview_import) so it shows the inferred cadence too."""
    from forven.dataeng.acquire import preview_import

    preview = preview_import(content, "upload.csv")
    mapping = preview["mapping"]
    ohlcv = ("open", "high", "low", "close", "volume")
    return {
        "columns": preview["columns"],
        "row_count": preview["rows"],
        "detected_timestamp_column": mapping["timestamp"],
        "has_required_columns": {name: bool(mapping[name]) for name in ohlcv},
        "suggested_mapping": {name: mapping[name] or "" for name in ohlcv},
        "sample_data": preview["sample"],
        "inferred_timeframe": preview["inferred_timeframe"],
        "timeframe_confidence": preview["timeframe_confidence"],
        "errors": preview["errors"],
        "warnings": preview["warnings"],
    }


def process_csv_upload(
    content: bytes,
    filename: str,
    symbol: str,
    timeframe: str,
    ts_col: str | None = None,
    date_format: str | None = None,
) -> dict[str, Any]:
    """Legacy /api/upload/csv: the same validated import as the new wizard
    (declared timeframe checked against the file, bar alignment, venue-scoped
    destination), patching an existing series add-only and otherwise creating
    a new one. Returns the stored series' dataset record."""
    from forven.dataeng.acquire import commit_import

    result = commit_import(
        content,
        filename,
        symbol=symbol,
        timeframe=timeframe,
        mode=None,
        conflict_policy="keep_existing",
        timestamp_column=ts_col,
        date_format=date_format,
    )
    series = result["series"]
    fs_symbol = series["symbol"]
    if result["destination"] == "venue":
        source, _, market = str(series["venue"]).partition(":")
        record = _footer_dataset_record(fs_symbol, timeframe, source, venue=(source, market))
    else:
        record = _footer_dataset_record(fs_symbol, timeframe, get_dataset_source(fs_symbol, timeframe) or "csv")
    record.update(
        filename=filename,
        destination=result["destination"],
        venue=series["venue"],
        rows_written=result["rows_written"],
        new_bars=result["new_bars"],
        kept=result["kept"],
    )
    if result["warnings"]:
        record["warning"] = " ".join(result["warnings"])
    return record


# Exchanges the symbol typeahead is allowed to load markets for. Mirrors the
# frontend exchange picker; gates which ccxt exchange we'll instantiate so an
# arbitrary/unknown id can't trigger a surprise market download.
_SYMBOL_SEARCH_EXCHANGES = {"binance", "bybit", "okx", "coinbase", "kraken"}


def search_source_symbols(
    source: str, query: str | None = None, limit: int = 200, exchange: str | None = None
) -> list[dict[str, Any]]:
    normalized_source = str(source or "").strip().lower()
    q = str(query or "").strip().lower()
    if not q:
        return []
    if normalized_source not in {"ccxt", "binance"}:
        return []
    # Binance Direct always searches binance; ccxt honours the selected exchange
    # (falling back to binance for anything outside the allow-list).
    if normalized_source == "binance":
        exchange_id = "binance"
    else:
        exchange_id = str(exchange or "binance").strip().lower() or "binance"
        if exchange_id not in _SYMBOL_SEARCH_EXCHANGES:
            exchange_id = "binance"
    return search_ccxt_symbols(q, exchange_id=exchange_id, limit=limit)


def _cached_markets(exchange_id: str) -> dict[str, Any]:
    """A venue's market list, cached for an hour. A failed refresh keeps serving
    the last good list (listings change rarely); with none to serve, the failure
    is remembered briefly so a Binance outage costs one timeout, not one per
    lookup — every perp/listing decision on the write path asks this."""
    now = time.time()
    key = exchange_id.lower()
    with _market_cache_lock:
        cached = _market_cache.get(key)
        if cached and now < float(cached.get("expires_at", 0.0)):
            if cached.get("error"):
                if ccxt is not None:
                    raise ccxt.ExchangeNotAvailable(f"{key} markets unavailable: {cached['error']}")
                raise RuntimeError(f"{key} markets unavailable: {cached['error']}")
            return dict(cached.get("markets", {}))

    exchange = get_exchange(exchange_id)
    try:
        markets = exchange.load_markets()
    except Exception as exc:
        with _market_cache_lock:
            stale = (_market_cache.get(key) or {}).get("markets")
            if stale:
                log.warning("Could not refresh %s markets; serving the last good list: %s", key, exc)
                _market_cache[key] = {"expires_at": now + MARKET_FAILURE_TTL_SECONDS, "markets": stale}
                return dict(stale)
            _market_cache[key] = {"expires_at": now + MARKET_FAILURE_TTL_SECONDS, "error": str(exc)[:300]}
        raise

    with _market_cache_lock:
        _market_cache[key] = {
            "expires_at": now + MARKET_CACHE_TTL_SECONDS,
            "markets": markets,
        }
    return dict(markets)


_market_refreshing: set[str] = set()


def cached_markets_stale_ok(exchange_id: str) -> dict[str, Any]:
    """A venue's market list for advisory reads (where can this be downloaded
    from?): an expired list is served at once while one background refresh
    runs, so only a venue never loaded since start-up waits for its load. The
    write path keeps asking ``_cached_markets``."""
    key = exchange_id.lower()
    with _market_cache_lock:
        cached = _market_cache.get(key) or {}
        markets = cached.get("markets")
        expired = time.time() >= float(cached.get("expires_at", 0.0))
        refresh = bool(markets) and expired and key not in _market_refreshing
        if refresh:
            _market_refreshing.add(key)
    if not markets:
        return _cached_markets(exchange_id)
    if refresh:
        threading.Thread(target=_refresh_markets, args=(key,), name=f"forven-markets-{key}", daemon=True).start()
    return dict(markets)


def _refresh_markets(key: str) -> None:
    try:
        _cached_markets(key)
    except Exception as exc:  # the stale list keeps serving; the next read retries
        log.debug("background %s markets refresh failed: %s", key, exc)
    finally:
        with _market_cache_lock:
            _market_refreshing.discard(key)


def search_ccxt_symbols(query: str, exchange_id: str = "binance", limit: int = 200) -> list[dict[str, Any]]:
    markets = _cached_markets(exchange_id)
    needle = str(query or "").strip().lower()
    items: list[dict[str, Any]] = []
    for m in markets.values():
        symbol = str(m.get("symbol") or "")
        if not symbol:
            continue
        # Spot-only: the fetch pipeline (symbol_to_ccxt) hardcodes market="spot"
        # and symbol_to_fs strips the settlement suffix, so a perp/future pick
        # (e.g. "BTC/USDT:USDT") would silently collapse to and fetch the SPOT
        # series. Don't offer markets we can't actually honour.
        if str(m.get("type") or "spot").lower() != "spot":
            continue
        base = str(m.get("base") or "")
        quote = str(m.get("quote") or "")
        if needle:
            hay = f"{symbol} {base} {quote}".lower()
            if needle not in hay:
                continue
        items.append(
            {
                "symbol": symbol_to_fs(symbol),
                "name": symbol,
                "type": m.get("type") or "spot",
                "exchange": exchange_id.lower(),
                "base": base or None,
                "quote": quote or None,
                "active": bool(m.get("active", True)),
            }
        )
        if len(items) >= max(1, int(limit)):
            break
    return items


def export_dataset_bytes(symbol: str, timeframe: str, format: str = "csv") -> tuple[bytes, str, str]:
    fs_symbol = symbol_to_fs(symbol)
    path = parquet_path(fs_symbol, timeframe)
    if not path.exists():
        raise FileNotFoundError(f"dataset not found: {fs_symbol} {timeframe}")

    fmt = str(format or "csv").strip().lower()
    if fmt == "parquet":
        # With a tail sidecar present the cold file alone silently omits the
        # most recent bars — export the merged series instead. Without a tail,
        # keep the cheap raw-bytes path.
        tail = tail_path(fs_symbol, timeframe)
        if tail.exists():
            frame = load_parquet(fs_symbol, timeframe)
            if frame is None:
                raise FileNotFoundError(f"dataset not found: {fs_symbol} {timeframe}")
            if not _using_pyarrow():
                _require_pyarrow_for_lake()
            buf = io.BytesIO()
            pq.write_table(frame_to_arrow(frame), buf, compression="zstd")
            data = buf.getvalue()
        else:
            data = path.read_bytes()
        filename = f"{fs_symbol}_{timeframe}.parquet"
        return data, "application/octet-stream", filename

    frame = load_parquet(fs_symbol, timeframe)
    if frame is None:
        raise FileNotFoundError(f"dataset not found: {fs_symbol} {timeframe}")
    frame = frame.copy()
    frame["timestamp"] = frame["timestamp"].map(_to_iso)
    payload = frame.to_csv(index=False).encode("utf-8")
    filename = f"{fs_symbol}_{timeframe}.csv"
    return payload, "text/csv; charset=utf-8", filename


def export_symbol_zip(symbol: str, format: str = "csv") -> tuple[bytes, str]:
    fs_symbol = symbol_to_fs(symbol)
    symbol_dir = DATA_DIR / fs_symbol
    if not symbol_dir.exists():
        raise FileNotFoundError(f"symbol not found: {fs_symbol}")

    fmt = str(format or "csv").strip().lower()
    if fmt not in {"csv", "parquet"}:
        raise ValueError("format must be csv or parquet")

    out = io.BytesIO()
    import zipfile

    with zipfile.ZipFile(out, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for parquet_file in sorted(symbol_dir.glob("*.parquet")):
            timeframe = parquet_file.stem
            data, _, filename = export_dataset_bytes(fs_symbol, timeframe, fmt)
            zf.writestr(filename, data)
    return out.getvalue(), f"{fs_symbol}_{fmt}.zip"
