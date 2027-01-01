"""Prospective study ledger from ordinary, newly closed paper scanner bars only."""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime
from typing import Any

import pandas as pd

PREFIX = "forven:paper_bar:v1:"
KEY = "forven:paper_panel:v1"
COLUMNS = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "open_interest",
    "basis",
    "taker_buy_sell_ratio",
    "funding_rate",
    "_funding_accrued_prior",
    "_funding_covered_hours_prior",
    "iv_btc",
    "iv_eth",
    "long_liq_usd",
    "short_liq_usd",
)


def snapshot(
    frame: pd.DataFrame, asset: str, now: datetime, venue: str, costs: dict
) -> dict | None:
    from forven.venue_observations import context

    t = frame.index[-1]
    if (
        venue != "binance"
        or not isinstance(t, pd.Timestamp)
        or t.tz is None
        or t != t.floor("4h")
        or not t + pd.Timedelta(hours=4) <= now < t + pd.Timedelta(hours=8)
    ):
        return None
    fields = {}
    row = frame.iloc[-1]
    for k in COLUMNS:
        if k in row and pd.notna(row[k]) and math.isfinite(float(row[k])):
            fields[k] = float(row[k])
    if isinstance(row.get("sector"), str) and row["sector"].strip():
        fields["sector"] = row["sector"].strip()
    if not all(k in fields for k in COLUMNS[:5]):
        return None
    received = int(now.timestamp() * 1000)
    return dict(
        version=1,
        asset=asset,
        venue=venue,
        fields=fields,
        received_ms=received,
        opened_ms=t.value // 1000000,
        context=context("mainnet", asset, received),
        fee_bps=costs["fee_bps"],
        slippage_bps=costs["slippage_bps"],
    )


def record(conn: sqlite3.Connection, item: dict) -> None:
    key = PREFIX + str(item["opened_ms"]) + ":" + item["asset"]
    if conn.execute("SELECT 1 FROM kv WHERE key=?", (key,)).fetchone():
        return
    # Only settlement observations already in the local ledger can enter
    # the spread. Never backfill an earlier decision from a later history.
    end = item["opened_ms"]
    rows = conn.execute(
        """SELECT timestamp_ms,value FROM market_data_history WHERE asset=?
        AND metric_type='funding_rate' AND source='hyperliquid_history'
        AND timestamp_ms>=? AND timestamp_ms<? ORDER BY timestamp_ms""",
        (item["asset"], end - 8 * 3600000, end),
    ).fetchall()
    if [r[0] for r in rows] == list(range(end - 8 * 3600000, end, 3600000)) and all(
        math.isfinite(r[1]) for r in rows
    ):
        item = {**item, "hl_settled_8h": math.fsum(r[1] for r in rows)}
    conn.execute(
        "INSERT OR IGNORE INTO kv(key,value) VALUES (?,?)",
        (key, json.dumps(item, allow_nan=False)),
    )


def load(conn: sqlite3.Connection, now: datetime) -> list[dict]:
    """Freeze the first observation per asset, retaining departed assets."""
    limit = int(now.timestamp() * 1000)
    return [
        r
        for raw in conn.execute(
            "SELECT value FROM kv WHERE key GLOB ? ORDER BY key", (PREFIX + "*",)
        )
        if (r := json.loads(raw[0]))["received_ms"] <= limit
    ]


def evaluate(rows: list[dict], now: datetime) -> dict[str, Any]:
    from forven.alpha_studies import study

    if not rows:
        return {"scope": "paper", "observations": 0, "status": "awaiting_first_scan"}
    first = min(rows, key=lambda r: (r["received_ms"], r["asset"]))
    start = pd.to_datetime(first["opened_ms"], unit="ms", utc=True)
    end = min(pd.Timestamp(now).floor("4h"), start + pd.Timedelta(days=180))
    groups: dict[str, list] = {}
    for row in rows:
        t = pd.to_datetime(row["opened_ms"], unit="ms", utc=True)
        if start <= t < end:
            context = row.get("context") or {}
            groups.setdefault(row["asset"] + "/USDT", []).append(
                {
                    "time": t,
                    **row["fields"],
                    "venue_received_at": pd.to_datetime(
                        context.get("received_ms"), unit="ms", utc=True
                    ),
                    "hl_premium": context.get("premium"),
                    "hl_oi": context.get("oi_units"),
                    "hl_settled_8h": row.get("hl_settled_8h"),
                }
            )
    status = dict(
        scope="paper",
        observations=sum(map(len, groups.values())),
        started=start.isoformat(),
        markets=len(groups),
        status="collecting"
        if end < start + pd.Timedelta(days=180)
        else "window_closed",
    )
    if end - start < pd.Timedelta(days=21) or len(groups) < 3:
        return status
    frames = {}
    for key, values in groups.items():
        frame = pd.DataFrame(values).set_index("time").sort_index()
        frame = frame.reindex(
            index=pd.date_range(start, end, freq="4h", inclusive="left"),
            columns=[
                *COLUMNS,
                "sector",
                "hl_premium",
                "hl_oi",
                "venue_received_at",
                "hl_settled_8h",
            ],
        )
        for name, source in (("hl", "hl_oi"), ("binance", "open_interest")):
            series = pd.to_numeric(frame[source], errors="coerce")
            frame[name + "_oi_change_8h"] = series.where(series > 0).pct_change(
                2, fill_method=None
            )
        accrued = frame["_funding_accrued_prior"].where(
            frame["_funding_covered_hours_prior"] == 4
        )
        frame["binance_settled_8h"] = accrued.rolling(2).sum()
        liq = frame["long_liq_usd"] + frame["short_liq_usd"]
        upper = liq.shift().rolling(120).quantile(0.95)
        frame["liquidation_burst"] = (
            (liq > upper).astype(float).where(liq.notna() & upper.notna())
        )
        frames[key] = frame
    return {
        **study(frames, end, first["fee_bps"], first["slippage_bps"], paper=True),
        **status,
    }
