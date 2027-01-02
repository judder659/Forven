"""Bounded, read-only evidence available to Brain research specialists."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import json
import math
import re
import sqlite3
from typing import Any

SOURCE_HELP = (
    "Name the decisive local read. Use returns:BTC/USDT,ETH/USDT@4h for aligned underlying "
    "market returns (1-4 symbols), result:<exact saved backtest ID> for saved job ID, whole-window flag, scored window, coverage and splits, "
    "strategy:S12345 for strategy source, trades:S12345 or trades:open for local ledger entries "
    "(risk-manager only), workspace:<relative file> for an existing report, or unavailable for operator-only evidence, "
    "unrecorded runtime inputs, exchange orders or unavailable capabilities. A declaration or "
    "a new experiment cannot substitute for historical evidence."
)
TOOLS = {"returns": "analyze_local_returns", "result": "get_result_evidence", "workspace": "read_file",
         "strategy": "read_strategy_source", "trades": "get_recent_trades"}
MAX_BARS = 500_000


def _number(value: float) -> float | None:
    return round(float(value), 8) if math.isfinite(value) else None


def market_returns(symbols: list[str], timeframe: str, data: Any, cutoff: Any) -> dict:
    """Cache only compact aggregates. Invalidate on either lake file, policy or closed-bar boundary."""
    import pandas as pd

    if (not isinstance(symbols, list) or not 1 <= len(symbols) <= 4
            or not all(isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9]{1,18}[-/][A-Za-z0-9]{1,10}", s)
                       for s in symbols) or not re.fullmatch(r"[1-9]\d{0,3}[mhdw]", timeframe)):
        raise ValueError("Expected 1-4 market pairs and a fixed bar interval.")
    pairs = tuple(sorted(data.symbol_to_fs(s.upper()) for s in symbols))
    if len(set(pairs)) != len(pairs):
        raise ValueError("Duplicate markets.")
    interval = pd.Timedelta(milliseconds=data._timeframe_to_ms(timeframe))
    now = pd.Timestamp.now(tz="UTC")
    limit = min(now, cutoff) if cutoff is not None else now
    # The key uses a bar boundary, never the clock in the evidence fingerprint.
    end = limit.floor(interval) - interval
    files = tuple((str(path), stat.st_mtime_ns, stat.st_size, stat.st_ino)
                  for s in pairs for path in (data.parquet_path(s, timeframe), data.tail_path(s, timeframe))
                  if path.exists() for stat in [path.stat()])
    return _aggregate(data, pairs, timeframe, interval, end, cutoff, files)


@lru_cache(maxsize=32)
def _aggregate(data: Any, pairs: tuple[str, ...], timeframe: str, interval: Any, end: Any,
               cutoff: Any, files: tuple) -> dict:
    import numpy as np
    import pandas as pd

    series = {}
    coverage = {}
    for symbol in pairs:
        stamps = data._stored_timestamp_index(symbol, timeframe)
        stamps = stamps[:stamps.searchsorted(end, side="right")]
        if not 3 <= len(stamps) <= MAX_BARS:
            raise ValueError(f"{symbol} needs 3-{MAX_BARS} eligible closed bars.")
        frame = data.read_lake_frame(symbol, timeframe, end=end)
        if frame is None or not pd.DatetimeIndex(frame["timestamp"]).equals(stamps):
            raise ValueError("Series changed during read.")
        close = frame.set_index("timestamp")["close"].astype(float)
        if not np.isfinite(close).all() or (close <= 0).any() or not close.index.is_unique:
            raise ValueError("Invalid close prices or duplicate timestamps.")
        adjacent = close.index.to_series().diff().eq(interval)
        series[symbol] = close.pct_change(fill_method=None).where(adjacent)
        coverage[symbol] = dict(source=data.get_dataset_source(symbol, timeframe) or "unknown",
                                bars=len(close), first=stamps[0].isoformat(), last=stamps[-1].isoformat(),
                                discontinuities=int((~adjacent).sum()) - 1)
    # Compute returns before joining. An absent bar must never become a multi-bar return.
    common = pd.concat(series, axis=1, join="inner").dropna()
    if len(common) < 2 or not np.isfinite(common.to_numpy()).all():
        raise ValueError("Insufficient aligned one-bar returns.")
    corr = common.corr()
    tails = common.quantile([0.05, 0.95])
    return {
        "timeframe": timeframe, "aligned_returns": len(common),
        "first_return_bar": common.index[0].isoformat(), "last_return_bar": common.index[-1].isoformat(),
        "holdout_cutoff": cutoff.isoformat() if cutoff is not None else None,
        "coverage": coverage,
        "pearson": {f"{a}/{b}": _number(corr.at[a, b]) for i, a in enumerate(pairs) for b in pairs[i+1:]},
        "returns": {s: {"mean": _number(common[s].mean()), "std": _number(common[s].std()),
                        "p05": _number(tails.at[0.05, s]), "p95": _number(tails.at[0.95, s])} for s in pairs},
        "joint_upper_5pct_count": int(common.ge(tails.loc[0.95]).all(axis=1).sum()),
        "joint_lower_5pct_count": int(common.le(tails.loc[0.05]).all(axis=1).sum()),
        "method": "All eligible merged closed bars, UTC open timestamps, simple close returns, "
                  "exact intersection, inclusive marginal quantiles. Underlying markets only, not strategy P&L.",
        "sample_id": hashlib.sha256(pd.util.hash_pandas_object(common).values.tobytes()).hexdigest(),
    }


def result_evidence(conn: sqlite3.Connection, result_id: str, cutoff: Any) -> dict:
    """Project only named metrics from one research-visible local receipt."""
    import pandas as pd

    row = conn.execute("""
        SELECT result_id,strategy_id,symbol,timeframe,start_date,end_date,metrics_json,config_json
        FROM backtest_results WHERE result_id=? AND result_type='backtest' AND deleted_at IS NULL
    """, (result_id,)).fetchone()
    if not row:
        raise ValueError("No eligible backtest receipt.")
    metrics = json.loads(row["metrics_json"])
    config = json.loads(row["config_json"])
    if not isinstance(config, dict) or not isinstance(metrics, dict):
        raise ValueError("Unreadable receipt.")
    for obj in (config, metrics):
        if str(obj.get("status") or "succeeded").lower() not in {"complete", "completed", "success", "succeeded"}:
            raise ValueError("No successful saved backtest.")
    pinned = config.get("pinned_request")
    identity = config.get("data_identity")
    ends = [row["end_date"], *(obj.get("end_date") or obj.get("end") for obj in (
        metrics, config, pinned, metrics.get("in_sample"), metrics.get("out_of_sample")
    ) if isinstance(obj, dict) and (obj.get("end_date") or obj.get("end")))]
    for raw in ends:
        end = pd.to_datetime(raw, utc=True, errors="coerce")
        if not isinstance(end, pd.Timestamp) or (cutoff is not None and end >= cutoff):
            raise ValueError("No eligible dated backtest receipt.")
    keys = ("total_trades", "sharpe", "sharpe_ratio", "sharpe_is_reliable", "profit_factor",
            "total_return_pct", "max_drawdown_pct", "win_rate", "start_date", "end_date")
    out = {k: row[k] for k in row.keys() if k not in {"metrics_json", "config_json"}}
    for obj, fields in (
        (config, ("job_id", "engine_version", "whole_window", "scored_input_sha256")),
        (metrics, ("scored_window", "data_source", "funding_coverage_pct", "open_interest_coverage_pct",
                   "ls_ratio_coverage_pct", "taker_ratio_coverage_pct")),
        (pinned, ("step_id", "bars", "whole_window")),
        (identity, ("source", "market", "row_count", "as_of")),
    ):
        if isinstance(obj, dict):
            for field in fields:
                value = obj.get(field)
                if isinstance(value, (int, float, bool)) or (isinstance(value, str) and len(value) <= 100):
                    out[field] = value
    splits = {}
    for name in ("overall", "in_sample", "out_of_sample"):
        section = metrics.get(name, metrics if name == "overall" else None)
        if isinstance(section, dict):
            values = {k: section[k] for k in keys if isinstance(section.get(k), (int, float, bool))
                      or (k.endswith("_date") and isinstance(section.get(k), str) and len(section[k]) <= 40)}
            if values:
                splits[name] = values
    if not splits:
        raise ValueError("No reported summary metrics.")
    return {**out, "reported_metrics": splits,
            "limits": "Saved fields only. Coverage does not prove per-bar routing. Never infer absent splits or job mode."}


def parse_source(source: str) -> tuple[str, str]:
    if not isinstance(source, str) or len(source) > 240 or not source.isprintable():
        raise ValueError("Invalid evidence source.")
    kind, _, ref = source.strip().partition(":")
    if kind not in TOOLS or not ref.strip():
        raise ValueError("No concrete read-only evidence source.")
    return kind, ref.strip()


def gap_proof(source: str, value: Any, additional: list[dict] | None = None) -> dict:
    """Bind all readings to one specialist call. Keep single-source fingerprints compatible."""
    parts = [source, value, *(additional or [])]
    encoded = json.dumps(parts, sort_keys=True, allow_nan=False).encode()
    if len(encoded) > 32768:
        raise ValueError("Gap evidence exceeds the 32 KiB review limit. Supply a narrower report.")
    proof = {"fingerprint": hashlib.sha256(encoded).hexdigest(), "source": source, "evidence": value}
    if additional:
        proof["additional"] = additional
    return proof


def receipt(source: str, tool: str, value: Any) -> dict:
    digest = hashlib.sha256(json.dumps([tool, value], sort_keys=True, allow_nan=False).encode()).hexdigest()
    result = {"source": source, "tool": tool, "fingerprint": digest}
    if tool == "analyze_local_returns":
        result.update(first_return_bar=value.get("first_return_bar"), last_return_bar=value["last_return_bar"],
                      holdout_cutoff=value["holdout_cutoff"],
                      timeframe=value["timeframe"], sample_id=value["sample_id"])
    if tool == "get_result_evidence":
        # Availability only. The specialist still has to read and interpret the receipt.
        result["fields"] = sorted(value.keys() - {"limits"})
        result["job_id"] = value.get("job_id")
    return result


def required_through(text: str) -> str | None:
    """Read an explicit window end, including legacy requests for candles complete by a UTC time."""
    match = re.search(
        r"(?i)\b(?:required through|complete by|complete through|coverage through|completed by)"
        r"[:* \t]+(\d{4}-\d\d-\d\d(?:[ T]\d\d:\d\d(?::\d\d(?:\.\d+)?)?)?(?:Z| UTC|[+-]\d\d:\d\d)?)", text,
    )
    if not match:
        if re.search(r"(?i)required through:", text):
            raise ValueError("Invalid market window.")
        return None
    end = datetime.fromisoformat(match[1].upper().replace(" UTC", "+00:00").replace("Z", "+00:00"))
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return end.astimezone(timezone.utc).isoformat()


def require_window(evidence: dict, through: str) -> None:
    """The holdout must permit the endpoint and the last eligible *aligned* bar must be present."""
    end = datetime.fromisoformat(through)
    cutoff = evidence.get("holdout_cutoff")
    latest = evidence.get("last_return_bar")
    tf = evidence.get("timeframe") or ""
    if (not latest or not re.fullmatch(r"[1-9]\d{0,3}[mhdw]", tf)
            or (cutoff and datetime.fromisoformat(cutoff) < end)
            or datetime.now(timezone.utc) < end):
        raise ValueError(f"Waiting for permitted market data through {through}.")
    seconds = int(tf[:-1]) * {"m": 60, "h": 3600, "d": 86400, "w": 604800}[tf[-1]]
    # At 07:54 on 4h bars the 00:00 open is the last fully closed candle.
    first = evidence.get("first_return_bar")
    if (datetime.fromisoformat(latest) + timedelta(seconds=2 * seconds) <= end
            or (first and datetime.fromisoformat(first) + timedelta(seconds=seconds) > end)):
        raise ValueError(f"Waiting for aligned closed bars through {through}.")
