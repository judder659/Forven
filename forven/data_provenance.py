"""Data-substrate provenance: fingerprint the SEMANTICS of the streams a
verdict was scored on, and treat a semantic change as staleness.

The incident this generalizes (2026-07-07): the basket-universe keepalive
rewrote funding history files mid-day, transiently flipping the measured
print cadence for some symbols from 8h to 1h. Every consumer that derives
per-hour rates from the print interval silently accrued ~8x funding on the
affected symbols — a +54%/yr "validated" result recomputed hours later on the
settled files was -14%/yr. Engine provenance (engine_provenance.py) already
protects verdicts against CODE changes; nothing protected them against DATA
semantics changing underneath.

The contract (mirrors engine provenance):

* every persisted backtest artifact is stamped at write time with a compact
  fingerprint of the SEMANTICS of each enrichment stream for its
  symbol/timeframe — print cadence and value-scale bucket, plus an "absent"
  marker for streams with no file. Appends do not move the fingerprint;
  cadence flips, unit rescales, and stream appearance/disappearance do;
* readers treat an artifact stamped with a DIFFERENT fingerprint as STALE
  evidence: policy._extract_gauntlet_verdict_payloads refuses its payload,
  the promotion gate blocks with a counter-exempt reason, and the standard
  missing-artifact flow re-runs the validation on the current data;
* artifacts WITHOUT a stamp (written before this module shipped) are
  grandfathered as current — staleness only fires on an explicit mismatch.

v1 scope note: ACTIVE strategies re-validate through the normal
missing-artifact path. Reviving ARCHIVED strategies after a lake-wide
semantic change remains the engine-version mechanism's job — a change that
big warrants a BACKTEST_ENGINE_VERSION bump (see the v2 log entry, which was
exactly such a data re-baseline).

The cache rechecks stream paths and file revisions on every read. Its time
limit bounds reuse even if the files have not changed.
"""

from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
import hashlib
import json
import logging
import math
import time
from typing import Any, Literal, TypeGuard

from forven.engine_provenance import DATA_FINGERPRINT_KEY, artifact_data_fingerprint

log = logging.getLogger("forven.data_provenance")

DATA_FINGERPRINT_DETAIL_KEY = "data_fingerprint_detail"
DATA_FINGERPRINT_VERSION_KEY = "data_fingerprint_version"
_FINGERPRINT_VERSION = 1
# The dataset identity dict (checksum/rows/span/market/as_of) that api_core
# stamps; it once lived under DATA_FINGERPRINT_KEY and shadowed the hash.
DATA_IDENTITY_KEY = "data_identity"

_TAIL_ROWS = 1500
_CACHE_TTL_SECONDS = 600.0
_Revision = tuple[tuple[str, str, int, int, int, int, int], ...]


def _quantize_cadence_hours(hours: float) -> float:
    """Quantize a measured print cadence so jitter never moves the fingerprint.

    >= 45 min rounds to whole hours (1h, 8h, 24h grids); sub-hourly rounds to
    the nearest quarter hour.
    """
    if hours >= 0.75:
        return float(round(hours))
    return round(hours * 4.0) / 4.0


def _scale_bucket(values) -> str:
    """Order-of-magnitude bucket of the p99 |value| — stable under appends,
    flips on unit changes (a per-8h -> per-hour rescale moves ~log10(8))."""
    import numpy as np

    arr = values.dropna().abs()
    arr = arr[arr > 0]
    if arr.empty:
        return "empty"
    p99 = float(np.percentile(arr, 99))
    if p99 <= 0 or not math.isfinite(p99):
        return "empty"
    return f"e{int(math.floor(math.log10(p99)))}"


def stream_semantics(symbol: str, timeframe: str) -> dict[str, Any]:
    """Per-stream semantic descriptors for a symbol/timeframe context.

    Resolves stream files exactly as the production enrichment join does
    (hub._available_enrichment_specs), so the fingerprint describes the data
    the engine actually reads.
    """
    import pandas as pd

    from forven.dataeng.hub import _available_enrichment_specs

    out: dict[str, Any] = {}
    specs = _available_enrichment_specs(
        str(symbol or ""), str(timeframe or "1h"), include_macro=False, exclude_streams=set()
    )
    for spec in specs:
        # One iv spec exists per column (iv_btc / iv_eth) under the same
        # stream name — key by output column so both are described.
        key = spec.output_columns[0] if spec.output_columns else spec.stream
        try:
            if not spec.path.exists():
                out[key] = "absent"
                continue
            frame = pd.read_parquet(spec.path)
            if frame.empty or "timestamp" not in frame.columns:
                out[key] = "absent"
                continue
            tail = frame.tail(_TAIL_ROWS)
            ts = pd.to_datetime(tail["timestamp"], utc=True, errors="coerce").dropna()
            gaps = ts.sort_values().diff().dropna()
            if gaps.empty:
                out[key] = "absent"
                continue
            cadence = _quantize_cadence_hours(float(gaps.median().total_seconds()) / 3600.0)
            value_col = next((c for c in spec.source_columns if c in tail.columns), None)
            scale = _scale_bucket(pd.to_numeric(tail[value_col], errors="coerce")) if value_col else "empty"
            out[key] = {"cadence_h": cadence, "scale": scale}
        except Exception:
            # A selected stream that cannot be read is an infrastructure
            # failure. It cannot attest to evidence collected without it.
            log.debug("stream semantics unreadable for %s %s %s", symbol, timeframe, key, exc_info=True)
            raise
    return out


def _semantics_digest(semantics: dict[str, Any]) -> str:
    """Use the original v1 encoding for both stored and current stream maps."""
    return hashlib.sha1(
        json.dumps(semantics, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()[:12]


def _source_revision(symbol: str, timeframe: str) -> _Revision:
    from forven.dataeng.hub import _available_enrichment_specs

    files = []
    for spec in _available_enrichment_specs(symbol, timeframe, include_macro=False, exclude_streams=set()):
        st = spec.path.stat()
        files.append((spec.stream, str(spec.path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    return tuple(files)


@lru_cache(maxsize=256)
def _cached_fingerprint(
    symbol: str, timeframe: str, revision: _Revision, period: int,
) -> tuple[str, dict[str, Any]]:
    detail = stream_semantics(symbol, timeframe)
    if revision != _source_revision(symbol, timeframe):
        raise RuntimeError("Data changed during provenance verification. Retry the check.")
    return _semantics_digest(detail), detail


def data_fingerprint(symbol: str, timeframe: str) -> tuple[str, dict[str, Any]]:
    """Reuse a projection only while the same stream revisions are available."""
    asset = str(symbol or "").strip().upper()
    bars = str(timeframe or "1h").strip().lower()
    revision = _source_revision(asset, bars)
    digest, detail = _cached_fingerprint(asset, bars, revision, int(time.monotonic() // _CACHE_TTL_SECONDS))
    return digest, deepcopy(detail)


def clear_fingerprint_cache() -> None:
    _cached_fingerprint.cache_clear()


def stamp_data_fingerprint(config: dict | None, symbol: str, timeframe: str) -> dict:
    """Return ``config`` with the current data fingerprint stamped.

    An existing stamp is preserved (completion writers merge over the
    submission-time config). A non-string value under the key is the legacy
    dataset-identity dict, not a stamp: it moves to ``data_identity`` and the
    hash is stamped. Failure-proof: stamping must never break artifact
    persistence, so any fault returns the config unstamped.
    """
    stamped = dict(config) if isinstance(config, dict) else {}
    existing = stamped.get(DATA_FINGERPRINT_KEY)
    if isinstance(existing, str) and existing:
        return stamped
    if existing is not None and not isinstance(existing, str):
        stamped.setdefault(DATA_IDENTITY_KEY, stamped.pop(DATA_FINGERPRINT_KEY))
    try:
        digest, semantics = data_fingerprint(symbol, timeframe)
        stamped[DATA_FINGERPRINT_KEY] = digest
        stamped[DATA_FINGERPRINT_DETAIL_KEY] = semantics
        stamped[DATA_FINGERPRINT_VERSION_KEY] = _FINGERPRINT_VERSION
    except Exception:
        log.debug("data fingerprint stamping failed for %s %s", symbol, timeframe, exc_info=True)
    return stamped


_STRICT_SCALE_STREAMS = frozenset({"funding_rate"})


def _scale_exp(value: object) -> int | None:
    if isinstance(value, str) and value.startswith("e"):
        try:
            exponent = int(value[1:])
        except ValueError:
            return None
        return exponent if value == f"e{exponent}" else None
    return None


def _valid_stream_detail(detail: object) -> TypeGuard[dict[str, Any]]:
    """Require the writer's v1 shape before comparing values (True == 1.0 in Python)."""
    if not isinstance(detail, dict):
        return False
    for name, entry in detail.items():
        if not isinstance(name, str) or not name.strip():
            return False
        if entry == "absent":
            continue
        if not isinstance(entry, dict) or entry.keys() != {"cadence_h", "scale"}:
            return False
        hours = entry["cadence_h"]
        if type(hours) not in (int, float) or hours < 0 or not math.isfinite(hours):
            return False
        if entry["scale"] != "empty" and _scale_exp(entry["scale"]) is None:
            return False
    return True


def _details_semantically_equivalent(stamped_detail: object, current_detail: object) -> bool:
    """True when two stream-semantics maps differ only by a 1-decade p99 regime
    drift on non-funding market streams (e.g. basis moving 10.5 bps -> 9.5 bps
    across the 1e-3 boundary). Stream presence/absence, cadence changes, any
    funding_rate scale change, and >=2-decade unit rescales remain stale."""
    if not _valid_stream_detail(stamped_detail) or not _valid_stream_detail(current_detail):
        return False
    if set(stamped_detail.keys()) != set(current_detail.keys()):
        return False
    for key, old_val in stamped_detail.items():
        new_val = current_detail.get(key)
        if old_val == new_val:
            continue
        if not isinstance(old_val, dict) or not isinstance(new_val, dict):
            return False
        if old_val["cadence_h"] != new_val["cadence_h"]:
            return False
        if key in _STRICT_SCALE_STREAMS:
            return False
        old_exp = _scale_exp(old_val.get("scale"))
        new_exp = _scale_exp(new_val.get("scale"))
        if old_exp is None or new_exp is None or abs(old_exp - new_exp) > 1:
            return False
    return True


DataArtifactStatus = Literal["unstamped", "unavailable", "conflicting", "current", "equivalent", "stale"]


def data_artifact_status(config: object, symbol: str, timeframe: str) -> DataArtifactStatus:
    """Reject conflicting v1 evidence before considering allowed scale drift.

    Legacy unstamped records retain their prior treatment. A digest-only
    record can match exactly but cannot claim semantic equivalence.
    """
    if isinstance(config, (str, bytes, bytearray)):
        try:
            config = json.loads(config)
        except (ValueError, TypeError):
            return "unavailable"
    stamped = artifact_data_fingerprint(config)
    if isinstance(config, dict):
        version = config.get(DATA_FINGERPRINT_VERSION_KEY, _FINGERPRINT_VERSION)
        if type(version) is not int or version != _FINGERPRINT_VERSION:
            return "conflicting"
        if stamped is None and (DATA_FINGERPRINT_DETAIL_KEY in config or DATA_FINGERPRINT_VERSION_KEY in config):
            return "conflicting"
    if stamped is None:
        return "unstamped"
    detail = None
    if isinstance(config, dict) and DATA_FINGERPRINT_DETAIL_KEY in config:
        detail = config[DATA_FINGERPRINT_DETAIL_KEY]
        try:
            if not _valid_stream_detail(detail) or _semantics_digest(detail) != stamped:
                return "conflicting"
        except (ValueError, TypeError, OverflowError):
            return "conflicting"
    try:
        current, current_detail = data_fingerprint(symbol, timeframe)
    except Exception:
        return "unavailable"
    if stamped == current:
        return "current"
    return "equivalent" if _details_semantically_equivalent(detail, current_detail) else "stale"


def is_stale_data_artifact(config: object, symbol: str, timeframe: str) -> bool:
    """An unavailable read is not a measured change in stream semantics."""
    return data_artifact_status(config, symbol, timeframe) in {"stale", "conflicting", "unavailable"}


__all__ = [
    "DATA_FINGERPRINT_KEY",
    "DATA_FINGERPRINT_DETAIL_KEY",
    "DATA_FINGERPRINT_VERSION_KEY",
    "DATA_IDENTITY_KEY",
    "artifact_data_fingerprint",
    "clear_fingerprint_cache",
    "data_artifact_status",
    "data_fingerprint",
    "is_stale_data_artifact",
    "stamp_data_fingerprint",
    "stream_semantics",
]
