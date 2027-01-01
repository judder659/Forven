"""Ledger-only evidence checks. Never change a position or grant permission."""

from __future__ import annotations

import math
import re
import sqlite3
from collections import defaultdict
from typing import Any

from forven.evidence_quality import stop_issue
from forven.trade_payload import parse_trade_signal_data


def paper_window(
    conn: sqlite3.Connection, sid: str, start: str | None, end: str | None
) -> list[dict]:
    """Reconstruct the parity rows available before the transition, including errors."""
    if not start or not end or start >= end:
        return []
    result = []
    # This check also runs inside a time-limited order recheck. Seek both
    # strategy indexes and avoid SQLite's much broader closed-status index.
    for raw in conn.execute(
        """SELECT id,asset,direction,entry_price,fill_entry_price,exit_price,fill_exit_price,
                  opened_at,closed_at,signal_data,pnl_pct,net_pnl_pct
           FROM trades WHERE (strategy_id=:sid OR strategy=:sid)
           AND COALESCE(NULLIF(strategy_id,''),strategy)=:sid
           AND +status='CLOSED' AND execution_type IN ('paper','paper_challenger')
           AND closed_at>=:start AND closed_at<:end ORDER BY closed_at,id""",
        {"sid": sid, "start": start, "end": end},
    ):
        row = dict(raw)
        data = parse_trade_signal_data(row.pop("signal_data"))
        if (
            not data.get("pnl_is_equity_fraction")
            or data.get("forced_test_signal")
            or data.get("paper_test_simulation")
        ):
            continue
        row["problem"] = stop_issue(row, data)
        row["weight"] = data.get("container_weight", 1.0)
        row["net"] = (
            row["net_pnl_pct"] if row["net_pnl_pct"] is not None else row["pnl_pct"]
        )
        result.append(row)
    return result


def compounded(rows: list[dict]) -> float | None:
    if not rows or any(
        type(r["net"]) not in (float, int) or not math.isfinite(r["net"]) for r in rows
    ):
        return None
    total = math.prod(max(0.0, 1.0 + r["net"]) for r in rows)
    value = (total - 1) * 100
    return value if math.isfinite(value) else None


def home_problem(rows: list[dict], asset: str) -> str | None:
    home = [r for r in rows if r["asset"] == asset]
    if any(r["problem"] for r in home):
        return "unresolved_home_evidence"
    value = compounded(home)
    if value is None:
        return "missing_home_evidence"
    return "nonpositive_home" if value <= 0 else None


def increase_hold(conn: sqlite3.Connection, sid: str) -> str | None:
    """Veto increases based on a pooled admission lacking positive home evidence.

    Re-read the actual paper stay, even after basket changes and engine renewals.
    Only a new paper stay and ordinary gated admission replace that evidence.
    Later live profits, a new backtest or an omitted loss cannot clear the hold.
    """
    row = conn.execute(
        """SELECT s.symbol,k.value AS basket,
            (SELECT created_at FROM strategy_events WHERE strategy_id=s.id AND from_state='paper'
             AND to_state IN ('live_graduated','live','deployed') AND created_at<=p.entered_at
             ORDER BY id DESC LIMIT 1) AS promoted
           FROM strategies s JOIN strategy_probation p ON p.strategy_id=s.id
           LEFT JOIN kv k ON k.key='forven:multi_coin:'||s.id WHERE s.id=?""",
        (sid,),
    ).fetchone()
    if not row:
        return None  # Existing authorization checks own absent or inactive records.
    asset = str(row["symbol"] or "").upper().replace("-", "/").split("/")[0]
    basket = parse_trade_signal_data(row["basket"])
    start = conn.execute(
        """SELECT created_at FROM strategy_events WHERE strategy_id=? AND from_state IS NOT 'paper'
           AND to_state='paper' AND created_at<? ORDER BY id DESC LIMIT 1""",
        (sid, row["promoted"]),
    ).fetchone()
    rows = paper_window(conn, sid, start[0], row["promoted"]) if start else []
    if not basket and not any(r["asset"] != asset for r in rows):
        return None
    reason = home_problem(rows, asset)
    if basket.get("home") and basket["home"] != asset:
        reason = "market_changed"
    if reason:
        return (
            f"{reason} · {asset} needs verified profitable results from a fresh paper period and "
            "a new admission before increasing exposure."
        )
    return None


def _historical_drawdown(rows: list[dict]) -> float | None:
    """Original retirement calculation, never a replacement measurement."""
    if not rows:
        return None
    daily: dict[str, float] = defaultdict(float)
    for row in rows:
        net, weight = row["net"], row["weight"]
        if (
            type(net) not in (int, float)
            or not math.isfinite(net)
            or type(weight) not in (int, float)
            or not 0 < weight <= 1
        ):
            return None
        daily[row["closed_at"][:10]] += net * weight
    peak = equity = 1.0
    worst = 0.0
    for day in sorted(daily):
        equity *= 1.0 + daily[day]
        if not math.isfinite(equity):
            return None
        peak = max(peak, equity)
        worst = max(worst, 1 - equity / peak)
    return round(worst * 100, 5) if math.isfinite(worst * 100) else None


def retirement_reviews(
    conn: sqlite3.Connection, flagged: set[str]
) -> list[dict[str, Any]]:
    """Check the archived reason against the original ledger. No recovery authority."""
    if not flagged:
        return []
    result = []
    events = conn.execute(
        """SELECT e.id,e.strategy_id,e.reason,e.created_at,
           (SELECT created_at FROM strategy_events WHERE strategy_id=e.strategy_id
              AND to_state='paper' AND from_state IS NOT 'paper' AND id<e.id ORDER BY id DESC LIMIT 1) AS start
           FROM strategy_events e WHERE e.from_state='paper' AND e.to_state='archived'
           AND e.reason LIKE '%forward drawdown%reached%' ORDER BY e.id DESC"""
    )
    for event in events:
        match = re.search(
            r"forward drawdown ([0-9]+(?:\.[0-9]+)?)% reached ([0-9]+(?:\.[0-9]+)?)%",
            event["reason"],
        )
        if not match or not event["start"]:
            continue
        rows = paper_window(
            conn, event["strategy_id"], event["start"], event["created_at"]
        )
        ids = [r["id"] for r in rows if r["problem"]]
        if not flagged.intersection(ids):
            continue
        recorded, threshold = map(float, match.groups())
        before = _historical_drawdown(rows)
        after = _historical_drawdown([r for r in rows if not r["problem"]])
        reproduced = before is not None and round(before, 1) == recorded
        result.append(
            dict(
                strategy_id=event["strategy_id"],
                event_id=event["id"],
                at=event["created_at"],
                flagged=ids,
                recorded_pct=recorded,
                threshold_pct=threshold,
                reproduced=reproduced,
                sensitivity_pct=after,
                disposition="review_drawdown"
                if reproduced and after is not None and after < threshold <= recorded
                else "unresolved",
            )
        )
    return result
