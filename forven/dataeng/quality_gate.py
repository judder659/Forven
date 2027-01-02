"""Data-quality preconditions for verdicts (edge-data-expansion Run 2).

A backtest/screen/gauntlet verdict is only as trustworthy as the series it
was scored on. This module answers ONE question — "is this series fit to
score a verdict over this window?" — and the pipeline fails CLOSED on a "no"
(the existing `blocked_data` retry path), deferring to the self-healing
backfill instead of promoting or archiving a strategy on defective data.

Also home to `dataset_fingerprint`: the compact identity of the data a
verdict was computed on (checksum/rows/span/market/as_of), stamped into
result payloads so drift is detectable instead of remembered.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

log = logging.getLogger("forven.dataeng.quality_gate")

# A series is scoreable when it holds at least this fraction of the bars its
# eval window implies (matches the catch-up planner's completeness threshold).
MIN_COMPLETENESS = 0.98
# Any single gap of at least this many bars inside the eval window
# fails the gate even when overall completeness passes — a contiguous hole
# distorts indicators/exits far more than scattered missing bars.
MAX_GAP_BARS = 12
# Freshness: when the window ends "now", the last stored bar may lag by at
# most the freshness SLA's "pipeline" tier (forven/dataeng/sla.py; Settings ->
# Data): max((missed_bars + 1) x timeframe, floor), 3 bars / 2 h by default.
# The same rule drives the collection queue, so the collector keeps pipeline
# series inside exactly the limit the gate enforces.


@dataclass
class QualityVerdict:
    ok: bool
    reasons: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "reasons": list(self.reasons), "details": dict(self.details)}


def _as_utc(value: object) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def check_series_quality(
    symbol: str,
    timeframe: str,
    *,
    window_start: object | None = None,
    window_end: object | None = None,
    warmup_bars: int = 0,
    min_completeness: float = MIN_COMPLETENESS,
    max_gap_bars: int = MAX_GAP_BARS,
) -> QualityVerdict:
    """Fitness of a stored series for scoring a verdict over a window.

    Checks (each failure appends a machine-readable reason):
    - exists: any data at all;
    - warmup: at least ``warmup_bars`` of history before ``window_start``;
    - listing: the symbol was listed across the window (symbol registry;
      unknown symbols pass — unknown != inactive);
    - completeness: bars present / bars expected inside the window;
    - max_gap: no single gap of ``max_gap_bars``+ inside the window;
    - freshness: last bar within the SLA's pipeline-tier allowance of a
      now-ish ``window_end`` (skipped for historical windows).

    Read cost: one series load (the caller is about to load it anyway) plus
    footer reads. Never raises — an internal error returns ok=False with an
    ``error:`` reason (defective gate must not silently pass data).
    """
    from forven.data import _timeframe_to_ms, load_parquet

    verdict = QualityVerdict(ok=True)
    try:
        tf_ms = _timeframe_to_ms(timeframe)
        frame = load_parquet(symbol, timeframe)
        if frame is None or frame.empty:
            return QualityVerdict(False, ["exists: no stored data"], {"symbol": symbol, "timeframe": timeframe})

        ts = frame["timestamp"]
        first_ts = _as_utc(ts.iloc[0])
        last_ts = _as_utc(ts.iloc[-1])
        now = pd.Timestamp.now(tz="UTC")
        start = _as_utc(window_start) if window_start is not None else first_ts
        end = _as_utc(window_end) if window_end is not None else now
        verdict.details.update(
            {
                "symbol": symbol,
                "timeframe": timeframe,
                "rows": int(len(frame)),
                "first_ts": first_ts.isoformat(),
                "last_ts": last_ts.isoformat(),
                "window_start": start.isoformat(),
                "window_end": end.isoformat(),
            }
        )

        if pd.isna(start) or pd.isna(end) or start > end:
            return QualityVerdict(False, ["window: invalid or reversed dates"], verdict.details)

        # Warmup history before the window.
        # Both lake readers return sorted, unique, UTC-normalized rows with
        # invalid OHLCV removed. Slice that index without re-sorting the lake.
        ts_utc = pd.DatetimeIndex(ts)
        if ts_utc.tz is None:
            ts_utc = ts_utc.tz_localize("UTC")
        lo = int(ts_utc.searchsorted(start, side="left"))
        hi = int(ts_utc.searchsorted(end, side="right"))
        step = pd.Timedelta(milliseconds=tf_ms)
        if warmup_bars > 0:
            required_first = start - step * int(warmup_bars)
            have = lo - int(ts_utc.searchsorted(required_first, side="left"))
            if have < int(warmup_bars):
                verdict.ok = False
                verdict.reasons.append(
                    f"warmup: {have} bars of pre-window history, {int(warmup_bars)} required"
                )

        # Listing window (symbol registry; unknown passes).
        try:
            from forven.dataeng.universe import symbol_active_at

            for point, label in ((start, "window_start"), (min(end, now), "window_end")):
                active = symbol_active_at(symbol, point)
                if active is False:
                    verdict.ok = False
                    verdict.reasons.append(f"listing: symbol not listed at {label} ({point.date()})")
        except Exception:
            pass

        # A historical request has two fixed edges. Clipping them to the file
        # would mark a short or even disjoint series complete. Rolling windows
        # have separate listing, minimum-history and live freshness checks.
        rolling = end >= now - step
        left, right = (max(start, first_ts), min(end, last_ts)) if rolling else (start, end)
        first_open = first_ts - ((first_ts - left) // step) * step
        last_open = first_ts + ((right - first_ts) // step) * step
        expected = max(0, int((last_open - first_open) // step) + 1)
        in_window = ts_utc[lo:hi]
        observed = len(in_window)
        completeness = min(1.0, observed / expected) if expected else 0.0
        worst_bars = expected if not observed else max(
            0,
            int((in_window[0] - first_open) // step),
            int((last_open - in_window[-1]) // step),
            int((in_window[1:] - in_window[:-1]).max() // step) - 1 if observed >= 2 else 0,
        )
        verdict.details.update(
            expected_bars=expected, observed_bars=observed,
            completeness=round(completeness, 5), worst_gap_bars=worst_bars,
        )
        if not observed or not expected or completeness < float(min_completeness):
            verdict.ok = False
            verdict.reasons.append(
                f"completeness: {completeness:.3f} < {float(min_completeness):.3f} "
                f"({observed}/{expected} bars in window)"
            )
        if worst_bars >= int(max_gap_bars):
            verdict.ok = False
            verdict.reasons.append(
                f"max_gap: {worst_bars}-bar hole inside the window (limit {int(max_gap_bars)})"
            )

        # Freshness only matters when the window ends around "now".
        if rolling:
            from forven.dataeng.sla import gate_allowed_staleness_hours

            staleness_hours = (now - last_ts).total_seconds() / 3600.0
            allowed_hours = gate_allowed_staleness_hours(timeframe)
            verdict.details["staleness_hours"] = round(staleness_hours, 2)
            verdict.details["allowed_staleness_hours"] = round(allowed_hours, 2)
            if staleness_hours > allowed_hours:
                verdict.ok = False
                verdict.reasons.append(
                    f"freshness: last bar {staleness_hours:.1f}h old (limit {allowed_hours:.1f}h)"
                )

        return verdict
    except Exception as exc:
        log.warning("quality gate errored for %s %s: %s", symbol, timeframe, exc)
        return QualityVerdict(False, [f"error: quality gate failed: {exc}"], {"symbol": symbol, "timeframe": timeframe})


def dataset_fingerprint(
    symbol: str, timeframe: str, *, as_of: object | None = None, stored_symbol: str | None = None,
) -> dict[str, Any]:
    """Compact identity of the data a verdict is computed on.

    Stamped into backtest result configs as ``data_identity`` so 'this PASS was
    scored on data X' is recorded — and drift (rebuilds, venue changes,
    restatements) is DETECTABLE by comparing identities instead of remembered
    by operators. A strategy's asset ("BTC", "BTC/USDT") resolves to the stored
    canonical pair ("BTC-USDT") first — the bare base used to resolve an
    ``ohlcv/BTC/`` path that does not exist, leaving 81% of identities empty.
    A loader that selected a legacy fallback supplies the actual stored
    symbol so its fingerprint names the same file. Cheap: footer reads +
    one file hash. Never raises."""
    from forven.data import (
        _footer_bounds,
        compute_checksum,
        get_dataset_market,
        get_dataset_source,
        parquet_path,
        symbol_to_fs,
        tail_path,
    )
    from forven.dataeng.coverage import canonical_market_symbol

    symbol = symbol_to_fs(stored_symbol or canonical_market_symbol(symbol) or str(symbol or ""))
    out: dict[str, Any] = {
        "symbol": str(symbol),
        "timeframe": str(timeframe),
        "checksum": None,
        "row_count": 0,
        "start_ts": None,
        "end_ts": None,
        "source": None,
        "market": None,
        "as_of": str(as_of) if as_of is not None else None,
    }
    try:
        rows = 0
        start_ms: int | None = None
        end_ms: int | None = None
        for candidate in (parquet_path(symbol, timeframe), tail_path(symbol, timeframe)):
            if not candidate.exists():
                continue
            c_rows, c_start, c_end = _footer_bounds(candidate)
            rows += c_rows
            if c_start is not None and (start_ms is None or c_start < start_ms):
                start_ms = c_start
            if c_end is not None and (end_ms is None or c_end > end_ms):
                end_ms = c_end
        out.update(
            {
                "checksum": compute_checksum(symbol, timeframe),
                "row_count": rows,
                "start_ts": pd.Timestamp(start_ms, unit="ms", tz="UTC").isoformat() if start_ms is not None else None,
                "end_ts": pd.Timestamp(end_ms, unit="ms", tz="UTC").isoformat() if end_ms is not None else None,
                "source": get_dataset_source(symbol, timeframe),
                "market": get_dataset_market(symbol, timeframe),
            }
        )
    except Exception as exc:
        out["error"] = str(exc)
    return out


def fingerprints_match(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool:
    """Whether two fingerprints describe the same data (checksum-level)."""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    return bool(a.get("checksum")) and a.get("checksum") == b.get("checksum")
