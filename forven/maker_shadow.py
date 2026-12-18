"""Strictly paper-only, read-only shadow evaluator for post-only maker entries.

Compares recorded taker fills on closed paper trades against simulated parallel
post-only limit entries using stored OHLCV bar data. Never places orders,
never modifies the database, and never imports ``forven.exchange`` or
``forven.scanner``.

Run directly with::

    python -m forven.maker_shadow --database PATH --days 30
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sqlite3
from bisect import bisect_left
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from forven.candle_intervals import INTERVAL_TO_MS
from forven.symbols import normalize_symbol
from forven.transition_evidence import PAPER_FORWARD_SQL

log = logging.getLogger("forven.maker_shadow")

TAKER_FEE_BPS = 4.5
MAKER_FEE_BPS = 1.5
DEFAULT_TIMEOUT_BARS = 1
DEFAULT_DAYS = 30
MIN_DAYS = 1
MAX_DAYS = 365
DEFAULT_TIMEFRAME = "4h"
MIN_SAMPLE_SIZE = 30
_LONG_SIDES = frozenset({"long", "buy"})
_SHORT_SIDES = frozenset({"short", "sell"})
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_PNL_DIGITS = 8
_BPS_DIGITS = 2
_PCT_DIGITS = 2

BarLoader = Callable[[str, str], Sequence[Mapping[str, Any]] | None]


@dataclass(frozen=True)
class MakerShadowConfig:
    """Immutable parameters governing one maker-vs-taker shadow evaluation."""

    days: int = DEFAULT_DAYS
    timeframe: str = DEFAULT_TIMEFRAME
    offset_bps: float = 0.0
    taker_fee_bps: float = TAKER_FEE_BPS
    maker_fee_bps: float = MAKER_FEE_BPS
    timeout_bars: int = DEFAULT_TIMEOUT_BARS
    strict_cross: bool = True


@dataclass(frozen=True)
class MakerShadowReport:
    """Structured summary of simulated post-only maker fills vs taker baseline."""

    window_days: int
    timeframe: str
    offset_bps: float
    taker_fee_bps: float
    maker_fee_bps: float
    timeout_bars: int
    strict_cross: bool
    generated_at: str
    since: str
    min_sample_size: int
    total_evaluated: int
    trades_without_bar_data: int
    filled_count: int
    fill_rate_pct: float | None
    missed_count: int
    missed_winners: int
    missed_winner_pnl_pct: float
    missed_losers: int
    missed_loser_pnl_pct: float
    missed_net_pnl_pct: float
    taker_sum_pnl_pct: float
    taker_sum_pnl_usd: float
    maker_sum_pnl_pct: float
    delta_pnl_pct: float
    adverse_selection_bps: float | None
    recommendation: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clamp_days(days: int) -> int:
    return max(MIN_DAYS, min(int(days), MAX_DAYS))


def _utc_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _finite_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _parse_ts(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _to_epoch_ms(dt: datetime) -> int:
    return (dt - _EPOCH) // timedelta(milliseconds=1)


def _normalize_side(side: str) -> str:
    token = str(side or "").strip().lower()
    if token in _LONG_SIDES:
        return "long"
    if token in _SHORT_SIDES:
        return "short"
    raise ValueError(f"Unsupported trade side: {side!r}")


def _compute_limit_price(side: str, reference_price: float, offset_bps: float) -> float:
    offset_frac = offset_bps / 1e4
    if side == "long":
        return reference_price * (1.0 - offset_frac)
    return reference_price * (1.0 + offset_frac)


def simulate_maker_entry(
    side: str,
    limit_price: float,
    bars_after_signal: Sequence[Mapping[str, Any]],
    *,
    strict_cross: bool = True,
) -> bool:
    """Return True if a post-only limit order fills in ``bars_after_signal``.

    When ``strict_cross`` is True (the default), requires the market to trade
    strictly through ``limit_price`` (``low < limit_price`` for longs,
    ``high > limit_price`` for shorts) rather than assuming a touch-only fill.
    """
    normalized_side = _normalize_side(side)
    limit = _finite_float(limit_price)
    if limit is None or limit <= 0.0:
        return False

    for bar in bars_after_signal:
        if not isinstance(bar, Mapping):
            continue
        if normalized_side == "long":
            low = _finite_float(bar.get("low"))
            if low is None:
                continue
            if low < limit if strict_cross else low <= limit:
                return True
        else:
            high = _finite_float(bar.get("high"))
            if high is None:
                continue
            if high > limit if strict_cross else high >= limit:
                return True
    return False


def _candidate_fs_symbols(asset: str) -> list[str]:
    raw = str(asset or "").strip()
    if not raw:
        return []
    candidates: list[str] = []
    check = normalize_symbol(raw)
    if check.ok:
        candidates.append(check.symbol.replace("/", "-"))
    # If caller passed a bare coin (e.g. "BTC") with no explicit quote, fall
    # back to USDC if USDT is absent from the local lake.
    upper = raw.upper()
    if "/" not in upper and "-" not in upper and "_" not in upper:
        usdc = f"{upper}-USDC"
        if usdc not in candidates:
            candidates.append(usdc)
    elif "/" in upper:
        direct = upper.split(":", 1)[0].replace("/", "-")
        if direct not in candidates:
            candidates.append(direct)
    elif "-" in upper:
        direct = upper.split(":", 1)[0]
        if direct not in candidates:
            candidates.append(direct)
    return candidates


def make_parquet_bar_loader(
    timeframe: str = DEFAULT_TIMEFRAME,
    *,
    ohlcv_dir: Path | None = None,
    timeout_bars: int = DEFAULT_TIMEOUT_BARS,
    min_start: datetime | None = None,
) -> BarLoader:
    """Build a cached, read-only bar loader backed by local OHLCV parquet files.

    Returns up to ``timeout_bars`` contiguous bars starting at or after
    ``opened_at`` (zero lookahead before ``opened_at``), ignoring gapped bars
    beyond ``opened_at + bar_duration * timeout_bars``.
    """
    from forven.data import _resolve_data_dir, read_lake_files

    tf = timeframe.strip().lower()
    if not tf or "/" in tf or "\\" in tf or ".." in tf:
        raise ValueError(f"Invalid timeframe: {timeframe!r}")
    root = (Path(ohlcv_dir) if ohlcv_dir is not None else _resolve_data_dir()).resolve()
    bar_dur_ms = INTERVAL_TO_MS.get(tf)
    max_bars = max(1, int(timeout_bars))
    cache: dict[str, tuple[list[int], list[dict[str, float]]] | None] = {}

    def _load_series(asset: str) -> tuple[list[int], list[dict[str, float]]] | None:
        key = str(asset or "").strip().upper()
        if key in cache:
            return cache[key]
        if not root.is_dir():
            cache[key] = None
            return None
        for fs_sym in _candidate_fs_symbols(asset):
            cold = (root / fs_sym / f"{tf}.parquet").resolve()
            if not cold.is_relative_to(root):
                continue
            tail = cold.with_suffix(".parquet.tail")
            if not cold.exists() and not tail.exists():
                continue
            try:
                frame = read_lake_files(cold, tail, start=min_start)
            except Exception:
                log.warning("Cannot read OHLCV lake files for %s %s", fs_sym, tf, exc_info=True)
                continue
            if frame is None or frame.empty:
                continue
            ts_ms = (frame["timestamp"].astype("int64") // 1_000_000).tolist()
            bars = [
                {
                    "open": float(o),
                    "high": float(h),
                    "low": float(lo),
                    "close": float(c),
                }
                for o, h, lo, c in zip(
                    frame["open"].tolist(),
                    frame["high"].tolist(),
                    frame["low"].tolist(),
                    frame["close"].tolist(),
                    strict=False,
                )
            ]
            series = (ts_ms, bars)
            cache[key] = series
            return series
        cache[key] = None
        return None

    def _load(asset: str, opened_at: str) -> list[dict[str, float]]:
        opened_dt = _parse_ts(opened_at)
        if opened_dt is None:
            return []
        series = _load_series(asset)
        if series is None:
            return []
        ts_ms, bars = series
        opened_ms = _to_epoch_ms(opened_dt)
        end_ms = opened_ms + bar_dur_ms * max_bars if bar_dur_ms is not None else None
        idx = bisect_left(ts_ms, opened_ms)
        out: list[dict[str, float]] = []
        while idx < len(ts_ms) and len(out) < max_bars:
            if end_ms is not None and ts_ms[idx] >= end_ms:
                break
            out.append(bars[idx])
            idx += 1
        return out

    return _load


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(row[1]) for row in rows}


def _fetchall_dicts(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    columns = [col[0] for col in (cursor.description or ())]
    if not columns:
        return []
    return [dict(zip(columns, row, strict=False)) for row in cursor.fetchall()]


def _recommendation(total_evaluated: int, delta_pnl_pct: float) -> str:
    if total_evaluated < MIN_SAMPLE_SIZE:
        return "insufficient_sample"
    if delta_pnl_pct <= 0.0:
        return "keep_taker"
    return "candidate_for_live_trial"


def _load_closed_paper_trades(
    conn: sqlite3.Connection,
    *,
    since_iso: str,
    timeframe: str,
) -> list[dict[str, Any]]:
    cols = _table_columns(conn, "trades")
    required = {"asset", "direction", "status", "execution_type", "net_pnl_pct", "opened_at", "timeframe"}
    if not cols or not required.issubset(cols):
        return []

    has_signal_entry = "signal_entry_price" in cols
    has_symbol = "symbol" in cols
    has_pnl_usd = "pnl_usd" in cols
    has_closed_at = "closed_at" in cols
    has_signal_data = "signal_data" in cols

    select_parts = [
        "t.asset AS asset",
        "t.symbol AS symbol" if has_symbol else "NULL AS symbol",
        "t.direction AS direction",
        "t.entry_price AS entry_price" if "entry_price" in cols else "NULL AS entry_price",
        "t.signal_entry_price AS signal_entry_price" if has_signal_entry else "NULL AS signal_entry_price",
        "t.net_pnl_pct AS net_pnl_pct",
        "t.pnl_usd AS pnl_usd" if has_pnl_usd else "NULL AS pnl_usd",
        "t.opened_at AS opened_at",
    ]
    ts_expr = (
        "COALESCE(NULLIF(TRIM(t.closed_at), ''), t.opened_at)"
        if has_closed_at
        else "t.opened_at"
    )
    where_parts = [
        "LOWER(COALESCE(t.execution_type, '')) IN ('paper', 'paper_challenger')",
        "UPPER(COALESCE(t.status, '')) = 'CLOSED'",
        "LOWER(TRIM(COALESCE(t.timeframe, ''))) = ?",
        "NULLIF(TRIM(COALESCE(t.opened_at, '')), '') IS NOT NULL",
        f"datetime({ts_expr}) >= datetime(?)",
    ]
    if has_signal_data:
        where_parts.append(f"({PAPER_FORWARD_SQL.replace('signal_data', 't.signal_data')})")

    order_expr = "t.opened_at"
    if "id" in cols:
        order_expr += ", t.id"

    sql = (
        f"SELECT {', '.join(select_parts)} "
        f"FROM trades t "
        f"WHERE {' AND '.join(where_parts)} "
        f"ORDER BY {order_expr}"
    )
    return _fetchall_dicts(conn.execute(sql, (timeframe, since_iso)))


def evaluate_maker_shadow_from_conn(
    conn: sqlite3.Connection,
    *,
    days: int = DEFAULT_DAYS,
    timeframe: str = DEFAULT_TIMEFRAME,
    offset_bps: float = 0.0,
    taker_fee_bps: float = TAKER_FEE_BPS,
    maker_fee_bps: float = MAKER_FEE_BPS,
    bar_loader: BarLoader | None = None,
    timeout_bars: int = DEFAULT_TIMEOUT_BARS,
    strict_cross: bool = True,
    now: datetime | None = None,
    ohlcv_dir: Path | None = None,
) -> dict[str, Any]:
    """Evaluate simulated post-only maker fills vs taker baseline using ``conn``.

    Strictly read-only: executes only ``SELECT`` / ``PRAGMA table_info`` queries
    on ``conn`` and never modifies application or exchange state.
    """
    offset = _finite_float(offset_bps)
    if offset is None or offset < 0.0:
        raise ValueError(f"offset_bps must be a finite non-negative number, got {offset_bps!r}")
    taker_bps = _finite_float(taker_fee_bps)
    maker_bps = _finite_float(maker_fee_bps)
    if taker_bps is None or maker_bps is None:
        raise ValueError("taker_fee_bps and maker_fee_bps must be finite numbers")
    if int(timeout_bars) < 1:
        raise ValueError(f"timeout_bars must be >= 1, got {timeout_bars!r}")

    config = MakerShadowConfig(
        days=_clamp_days(days),
        timeframe=str(timeframe or DEFAULT_TIMEFRAME).strip().lower(),
        offset_bps=offset,
        taker_fee_bps=taker_bps,
        maker_fee_bps=maker_bps,
        timeout_bars=int(timeout_bars),
        strict_cross=bool(strict_cross),
    )

    now_dt = _utc_now(now)
    since_dt = now_dt - timedelta(days=config.days)
    since_iso = since_dt.isoformat()

    rows = _load_closed_paper_trades(conn, since_iso=since_iso, timeframe=config.timeframe)

    loader = bar_loader
    if loader is None and rows:
        opened_dates = [dt for r in rows if (dt := _parse_ts(r.get("opened_at"))) is not None]
        earliest_open = min(opened_dates) if opened_dates else since_dt
        loader = make_parquet_bar_loader(
            config.timeframe,
            ohlcv_dir=ohlcv_dir,
            timeout_bars=config.timeout_bars,
            min_start=min(since_dt, earliest_open) - timedelta(days=1),
        )

    entry_adjustment = (config.taker_fee_bps - config.maker_fee_bps) / 1e4 + (
        config.offset_bps / 1e4 if config.offset_bps > 0.0 else 0.0
    )

    total_evaluated = 0
    trades_without_bar_data = 0
    filled_count = 0
    missed_count = 0
    missed_winners = 0
    missed_losers = 0
    missed_winner_pnl = 0.0
    missed_loser_pnl = 0.0
    missed_net_pnl = 0.0
    taker_sum_pnl = 0.0
    taker_sum_usd = 0.0
    maker_sum_pnl = 0.0
    filled_taker_sum = 0.0

    for row in rows:
        net_pnl = _finite_float(row.get("net_pnl_pct"))
        if net_pnl is None:
            continue
        entry_price = _finite_float(row.get("entry_price"))
        if entry_price is None or entry_price <= 0.0:
            entry_price = _finite_float(row.get("signal_entry_price"))
        if entry_price is None or entry_price <= 0.0:
            continue
        opened_at = str(row.get("opened_at") or "").strip()
        if not opened_at:
            continue
        try:
            side = _normalize_side(str(row.get("direction") or ""))
        except ValueError:
            continue

        asset = str(row.get("asset") or row.get("symbol") or "").strip()
        if not asset or loader is None:
            trades_without_bar_data += 1
            continue

        bars = loader(asset, opened_at)
        window = list(bars)[: config.timeout_bars] if bars else []
        if not window:
            trades_without_bar_data += 1
            continue

        total_evaluated += 1
        taker_sum_pnl += net_pnl
        pnl_usd = _finite_float(row.get("pnl_usd"))
        if pnl_usd is not None:
            taker_sum_usd += pnl_usd

        limit_price = _compute_limit_price(side, entry_price, config.offset_bps)
        filled = simulate_maker_entry(side, limit_price, window, strict_cross=config.strict_cross)
        if filled:
            filled_count += 1
            filled_taker_sum += net_pnl
            maker_sum_pnl += net_pnl + entry_adjustment
        else:
            missed_count += 1
            missed_net_pnl += net_pnl
            if net_pnl > 0.0:
                missed_winners += 1
                missed_winner_pnl += net_pnl
            elif net_pnl < 0.0:
                missed_losers += 1
                missed_loser_pnl += net_pnl

    fill_rate_pct = (
        round((filled_count / total_evaluated) * 100.0, _PCT_DIGITS)
        if total_evaluated > 0
        else None
    )
    if filled_count > 0 and total_evaluated > 0:
        mean_filled_taker = filled_taker_sum / filled_count
        mean_all_taker = taker_sum_pnl / total_evaluated
        adverse_selection_bps: float | None = round(
            (mean_filled_taker - mean_all_taker) * 1e4, _BPS_DIGITS
        )
    else:
        adverse_selection_bps = None

    delta_pnl_pct = round(maker_sum_pnl - taker_sum_pnl, _PNL_DIGITS)
    report = MakerShadowReport(
        window_days=config.days,
        timeframe=config.timeframe,
        offset_bps=config.offset_bps,
        taker_fee_bps=config.taker_fee_bps,
        maker_fee_bps=config.maker_fee_bps,
        timeout_bars=config.timeout_bars,
        strict_cross=config.strict_cross,
        generated_at=now_dt.isoformat(),
        since=since_iso,
        min_sample_size=MIN_SAMPLE_SIZE,
        total_evaluated=total_evaluated,
        trades_without_bar_data=trades_without_bar_data,
        filled_count=filled_count,
        fill_rate_pct=fill_rate_pct,
        missed_count=missed_count,
        missed_winners=missed_winners,
        missed_winner_pnl_pct=round(missed_winner_pnl, _PNL_DIGITS),
        missed_losers=missed_losers,
        missed_loser_pnl_pct=round(missed_loser_pnl, _PNL_DIGITS),
        missed_net_pnl_pct=round(missed_net_pnl, _PNL_DIGITS),
        taker_sum_pnl_pct=round(taker_sum_pnl, _PNL_DIGITS),
        taker_sum_pnl_usd=round(taker_sum_usd, 2),
        maker_sum_pnl_pct=round(maker_sum_pnl, _PNL_DIGITS),
        delta_pnl_pct=delta_pnl_pct,
        adverse_selection_bps=adverse_selection_bps,
        recommendation=_recommendation(total_evaluated, delta_pnl_pct),
    )
    return report.to_dict()


def evaluate_maker_shadow(
    *,
    database: Path | None = None,
    days: int = DEFAULT_DAYS,
    timeframe: str = DEFAULT_TIMEFRAME,
    offset_bps: float = 0.0,
    taker_fee_bps: float = TAKER_FEE_BPS,
    maker_fee_bps: float = MAKER_FEE_BPS,
    bar_loader: BarLoader | None = None,
    timeout_bars: int = DEFAULT_TIMEOUT_BARS,
    strict_cross: bool = True,
    now: datetime | None = None,
    ohlcv_dir: Path | None = None,
) -> dict[str, Any]:
    """Open ``database`` (strictly read-only) or the configured DB and evaluate."""
    kwargs: dict[str, Any] = {
        "days": days,
        "timeframe": timeframe,
        "offset_bps": offset_bps,
        "taker_fee_bps": taker_fee_bps,
        "maker_fee_bps": maker_fee_bps,
        "bar_loader": bar_loader,
        "timeout_bars": timeout_bars,
        "strict_cross": strict_cross,
        "now": now,
        "ohlcv_dir": ohlcv_dir,
    }
    if database is not None:
        uri = database.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            return evaluate_maker_shadow_from_conn(conn, **kwargs)

    from forven.db import get_db

    with get_db() as conn:
        return evaluate_maker_shadow_from_conn(conn, **kwargs)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path, help="Path to SQLite database (opened read-only).")
    parser.add_argument("--days", default=DEFAULT_DAYS, type=int, help="Lookback window in days (1-365).")
    parser.add_argument("--timeframe", default=DEFAULT_TIMEFRAME, help="Trade/bar timeframe (default: 4h).")
    parser.add_argument("--offset-bps", default=0.0, type=float, help="Passive limit offset in bps (>= 0).")
    parser.add_argument("--taker-fee-bps", default=TAKER_FEE_BPS, type=float, help="Taker fee in bps per side.")
    parser.add_argument("--maker-fee-bps", default=MAKER_FEE_BPS, type=float, help="Maker fee in bps per side.")
    parser.add_argument("--timeout-bars", default=DEFAULT_TIMEOUT_BARS, type=int, help="Subsequent bars to wait.")
    parser.add_argument("--ohlcv-dir", default=None, type=Path, help="Optional override for local OHLCV directory.")
    parser.add_argument(
        "--allow-touch",
        action="store_true",
        help="Allow touch-only fills (low <= limit / high >= limit) instead of strict cross.",
    )
    args = parser.parse_args()
    result = evaluate_maker_shadow(
        database=args.database,
        days=args.days,
        timeframe=args.timeframe,
        offset_bps=args.offset_bps,
        taker_fee_bps=args.taker_fee_bps,
        maker_fee_bps=args.maker_fee_bps,
        timeout_bars=args.timeout_bars,
        strict_cross=not args.allow_touch,
        ohlcv_dir=args.ohlcv_dir,
    )
    print(json.dumps(result, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
