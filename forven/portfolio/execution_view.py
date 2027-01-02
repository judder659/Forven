"""Read-only operational evidence for the active execution path."""

from __future__ import annotations
import json
import sqlite3
import time
from typing import Any

from forven.candle_intervals import INTERVAL_TO_MS
from forven.portfolio.book import timestamp
from forven.portfolio.guards import _bar_key


def bar_end(data: dict) -> int:
    interval = INTERVAL_TO_MS.get(str(data.get("portfolio_timeframe") or "").lower())
    if not interval:
        raise ValueError("timeframe_missing")
    return int(float(_bar_key(data["portfolio_signal_bar"])) * 1000) + interval


def signal_window(data: dict, now_ms: int) -> None:
    if (
        not int(float(_bar_key(data["portfolio_signal_bar"])) * 1000)
        <= now_ms
        < bar_end(data)
    ):
        raise ValueError("signal_outside_entry_window")


def recent(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Keep local decisions, venue acknowledgements and stop observations distinct."""
    out = []
    for r in conn.execute("""SELECT i.trade_id,c.strategy_id,c.asset,c.at_ms,c.side,i.refused_ms,
        p.claimed_ms,s.submitted_ms,a.received_ms,a.price,f.observed_ms,t.signal_data,t.closed_at,
        t.failure_reason,t.signal_entry_price,t.status,t.entry_price
        FROM portfolio_strict_intents i JOIN portfolio_strict_context c USING(trade_id)
        JOIN trades t ON t.id=i.trade_id LEFT JOIN portfolio_strict_preflights p USING(trade_id)
        LEFT JOIN portfolio_strict_submissions s USING(trade_id)
        LEFT JOIN portfolio_strict_acknowledgements a USING(trade_id)
        LEFT JOIN portfolio_first_protection f USING(trade_id)
        ORDER BY i.rowid DESC LIMIT 12"""):
        sd = json.loads(r["signal_data"] or "{}")
        signal = timestamp(sd.get("portfolio_signal_bar"))
        ref = (
            sd.get("kernel_historical_entry_price")
            or r["signal_entry_price"]
            or r["entry_price"]
        )
        signed = 1 if r["side"] == "long" else -1
        status = (
            "local_refusal"
            if r["refused_ms"] and not r["submitted_ms"]
            else "venue_refusal"
            if r["refused_ms"]
            else "acknowledged"
            if r["received_ms"]
            else "submission_unknown"
            if r["submitted_ms"]
            else "preflight"
        )
        out.append(
            {
                k: r[k]
                for k in (
                    "trade_id",
                    "asset",
                    "strategy_id",
                    "at_ms",
                    "claimed_ms",
                    "refused_ms",
                    "submitted_ms",
                    "received_ms",
                    "observed_ms",
                )
            }
            | {
                "signal_ms": signal,
                "state": status,
                "closed_ms": timestamp(r["closed_at"]),
                "reference_bps": round(
                    signed * (float(r["price"]) / float(ref) - 1) * 1e4, 2
                )
                if ref and r["price"]
                else None,
                "signal_to_ack_s": round((r["received_ms"] - signal) / 1000, 1)
                if signal and r["received_ms"]
                else None,
                "send_to_stop_s": round(
                    (r["observed_ms"] - r["submitted_ms"]) / 1000, 3
                )
                if r["observed_ms"] and r["submitted_ms"]
                else None,
                "signal_expired": bool(
                    signal and time.time_ns() // 1_000_000 >= bar_end(sd)
                ),
            }
        )
    return out


def local_refusals(conn: sqlite3.Connection, sid: str, rows: list) -> list:
    """Classify a duplicate only when its original same-bar intent definitively never sent."""
    if not any("entry_event_already_claimed" in str(r["block_reason"]) for r in rows):
        return rows
    try:
        proofs = []
        for r in conn.execute(
            """SELECT i.refused_ms,t.signal_data,t.failure_reason,c.asset FROM portfolio_strict_intents i
            JOIN portfolio_strict_context c USING(trade_id) JOIN trades t ON t.id=i.trade_id
            LEFT JOIN portfolio_strict_submissions s USING(trade_id)
            LEFT JOIN portfolio_strict_acknowledgements a USING(trade_id)
            WHERE c.strategy_id=? AND t.status='FAILED' AND i.refused_ms IS NOT NULL
            AND s.trade_id IS NULL AND a.trade_id IS NULL""",
            (sid,),
        ):
            sd = json.loads(r["signal_data"])
            proofs.append(
                (int(r["refused_ms"]), bar_end(sd), r["failure_reason"], r["asset"])
            )
        result = []
        for row in rows:
            when = timestamp(row["ts"])
            reason = str(row["block_reason"])
            ended = any(
                when
                and begin - 300_000 <= when < end
                and asset in reason
                and (
                    "entry_event_already_claimed" in reason
                    or (failure and failure in reason)
                )
                for begin, end, failure, asset in proofs
            )
            result.append({**dict(row), "local_no_send": True} if ended else row)
        return result
    except (sqlite3.Error, KeyError, TypeError, ValueError):
        return rows
