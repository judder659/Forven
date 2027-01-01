"""Decision journal for the trading desk: what each live or paper strategy did, and why.

One timeline per mode, built from the local database only:

* fills from ``trades`` (opened, closed, failed) with slippage against the
  signal price, the stop that protected the entry, and the recorded close reason;
* refused signals from ``scanner_signal_results``. The scanner re-evaluates every
  few minutes, so one refused signal repeats dozens of times. Consecutive refusals
  of the same strategy, signal and reason (numbers ignored) within
  ``EPISODE_GAP`` collapse into one episode with a count and a first/last time.
  Refused exits carry ``positioned``: whether a position was open at the time;
* regime-gate flags from ``regime_gate_events``.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from typing import Any

from forven.api_domains.live_fleet import (
    NOT_BLOCKS,
    _check_mode,
    _parse_ts,
    _reason_key,
    _trade_mode_sql,
    fleet_strategy_rows,
    held_at,
    is_transient_refusal,
    last_healthy_scan,
    recovered,
    trade_intervals,
)
from forven import receipt_estimates
from forven.db import get_db
from forven.execution_results import UNRESOLVED_COST_FLAGS
from forven.portfolio.scanner_reporting import results_table
from forven.trade_accounting import install_report_clock, reported_trades_sql

EPISODE_GAP = timedelta(hours=6)
MAX_DAYS = 90
MAX_EVENTS = 1000
_SCANNER_TS_FORMAT = "%Y-%m-%dT%H:%M:%S+00:00"


def _signal_data(blob: object) -> dict[str, Any]:
    try:
        data = json.loads(blob) if isinstance(blob, str) else blob
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _num(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _trade_events(conn: Any, mode: str, since: datetime, strategy_id: str | None) -> list[dict[str, Any]]:
    params: list[Any] = [mode, since.isoformat(), since.isoformat()]
    scope = ""
    if strategy_id:
        scope = " AND COALESCE(strategy_id, strategy) = ?"
        params.append(strategy_id)
    install_report_clock(conn)
    reports = reported_trades_sql(
        "id, COALESCE(strategy_id, strategy) AS sid, asset, direction, status, "
        "entry_price, exit_price, signal_entry_price, signal_exit_price, "
        "entry_slippage_bps, exit_slippage_bps, opened_at, closed_at, failure_reason, book, signal_data",
        f"WHERE {_trade_mode_sql(mode)} AND "
        f"(report_utc(opened_at)>=report_utc(?) OR report_utc(closed_at)>=report_utc(?)){scope}",
    )
    rows = conn.execute(f"SELECT *, net AS net_pnl_usd FROM ({reports})", params).fetchall()
    events: list[dict[str, Any]] = []
    for row in rows:
        data = _signal_data(row["signal_data"])
        status = str(row["status"] or "").upper()
        base = {
            "strategy_id": row["sid"],
            "trade_id": row["id"],
            "asset": row["asset"],
            "direction": row["direction"],
            "size": _num(row["size"]),
            "leverage": _num(row["leverage"]),
            "book": row["book"],
        }
        stop = _num(data.get("stop_loss_price") or data.get("stop_loss"))
        exchange_stop = _num(data.get("exchange_stop_price"))
        if status == "FAILED":
            events.append({
                **base,
                "kind": "failed",
                "at": row["opened_at"],
                "price": _num(row["entry_price"]),
                "failure_reason": row["failure_reason"],
            })
            continue
        # A partial child closes part of its parent's single entry.
        if data.get("partial_of") is None:
            events.append({
                **base,
                "kind": "opened",
                "at": row["opened_at"],
                "price": _num(row["entry_price"]),
                "signal_price": None if data.get("entry_reference_unavailable") else _num(row["signal_entry_price"]),
                "slippage_bps": None if data.get("entry_reference_unavailable") else _num(row["entry_slippage_bps"]),
                "stop_price": exchange_stop if exchange_stop is not None else stop,
                "take_profit_price": _num(data.get("take_profit_price") or data.get("take_profit")),
                "risk_usd": _num(data.get("sizing_loss_at_stop_usd")),
                "source": data.get("source"),
            })
        if status == "CLOSED" and row["closed_at"]:
            net = _num(row["net_pnl_usd"])
            events.append({
                **base,
                "kind": "closed",
                "at": row["closed_at"],
                "price": _num(row["exit_price"]),
                "signal_price": None if data.get("exit_reference_unavailable") else _num(row["signal_exit_price"]),
                "slippage_bps": None if data.get("exit_reference_unavailable") else _num(row["exit_slippage_bps"]),
                "stop_price": exchange_stop if exchange_stop is not None else stop,
                "net_pnl_usd": net,
                "measurement_status": row["measurement_status"],
                "close_reason": data.get("close_reason"),
                "exit_recovered_from": data.get("exit_recovered_from"),
            })
    return events


def _refusal_episodes(
    conn: Any,
    mode: str,
    since: datetime,
    strategy_ids: list[str],
) -> list[dict[str, Any]]:
    if not strategy_ids:
        return []
    ids = ",".join("?" for _ in strategy_ids)
    nb = ",".join("?" for _ in NOT_BLOCKS)
    results = results_table(conn, live=mode == "live")
    sizing = "CASE WHEN id < 0 THEN metrics_json END" if results == "scanner_execution_results" else "NULL"
    rows = conn.execute(
        f"""
        SELECT ts, strategy_id, signal_type, price, block_reason, {sizing} AS sizing
        FROM {results}
        WHERE strategy_id IN ({ids}) AND ts >= ?
          AND matched = 1 AND executed = 0 AND signal_type IN ('entry', 'exit')
          AND COALESCE(block_reason, '') NOT IN ({nb})
        ORDER BY strategy_id, signal_type, ts
        """,
        (*strategy_ids, since.strftime(_SCANNER_TS_FORMAT), *NOT_BLOCKS),
    ).fetchall()
    episodes: list[dict[str, Any]] = []
    # A new candle or direction is a distinct intent, even if both entries
    # were too small. Older unstructured refusals keep the time-gap rule.
    open_by_key: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    intervals_by_sid: dict[str, list[tuple[datetime, datetime | None]]] = {}
    for row in rows:
        ts = _parse_ts(row["ts"])
        if ts is None:
            continue
        reason = str(row["block_reason"])
        metadata = _signal_data(row["sizing"])
        receipt = metadata.get("portfolio_decision_id")
        key = (str(row["strategy_id"]), str(row["signal_type"]), _reason_key(reason),
               str(metadata.get("intent_id") or ""))
        current = open_by_key.get(key)
        if current is not None and ts - current["_last"] <= EPISODE_GAP:
            current["count"] += 1
            current["at"] = row["ts"]
            current["_last"] = ts
            current["last_price"] = _num(row["price"])
            current["reason"] = reason
            if receipt:
                current["portfolio_decision_id"] = receipt
            if current["_positioned_known"] and not current["positioned"]:
                current["positioned"] = held_at(current["_intervals"], ts)
            continue
        sid = str(row["strategy_id"])
        intervals = intervals_by_sid.get(sid)
        if intervals is None:
            intervals = trade_intervals(conn, sid, mode)
            intervals_by_sid[sid] = intervals
        is_exit = row["signal_type"] == "exit"
        current = {
            "_key": key,
            "_last": ts,
            "_intervals": intervals,
            "_positioned_known": is_exit,
            "kind": "exit_refused" if is_exit else "entry_refused",
            "strategy_id": sid,
            "first_at": row["ts"],
            "at": row["ts"],
            "count": 1,
            "reason": reason,
            "price": _num(row["price"]),
            "last_price": _num(row["price"]),
            "positioned": held_at(intervals, ts) if is_exit else None,
        }
        if receipt:
            current["portfolio_decision_id"] = receipt
        open_by_key[key] = current
        episodes.append(current)
    healthy_by_sid: dict[str, datetime | None] = {}
    for episode in episodes:
        sid = episode["strategy_id"]
        # A data outage that later scans have recovered from stays in the history
        # but no longer raises an alert.
        episode["recovered"] = False
        if is_transient_refusal(episode["reason"]):
            if sid not in healthy_by_sid:
                healthy_by_sid[sid] = last_healthy_scan(conn, sid)
            episode["recovered"] = recovered(episode["reason"], episode["_last"], healthy_by_sid[sid])
        for private in ("_key", "_last", "_intervals", "_positioned_known"):
            episode.pop(private, None)
    return episodes


def _regime_events(conn: Any, mode: str, since: datetime, strategy_id: str | None) -> list[dict[str, Any]]:
    params: list[Any] = [mode, since.isoformat()]
    scope = ""
    if strategy_id:
        scope = " AND strategy_id = ?"
        params.append(strategy_id)
    try:
        rows = conn.execute(
            f"""
            SELECT ts, strategy_id, asset, direction, regime, confidence, mode, decision, ref_price, mtm_pct
            FROM regime_gate_events
            WHERE {_trade_mode_sql(mode)} AND datetime(ts) >= datetime(?){scope}
            """,
            params,
        ).fetchall()
    except Exception:  # noqa: BLE001 — an older DB without the ledger still gets a journal
        return []
    return [
        {
            "kind": "regime_flag",
            "at": row["ts"],
            "strategy_id": row["strategy_id"],
            "asset": row["asset"],
            "direction": row["direction"],
            "regime": row["regime"],
            "confidence": _num(row["confidence"]),
            "gate_mode": row["mode"],
            "decision": row["decision"],
            "price": _num(row["ref_price"]),
            "mtm_pct": _num(row["mtm_pct"]),
        }
        for row in rows
    ]


def _unmeasured_close(row: Any, data: dict[str, Any]) -> dict[str, Any]:
    """Explain incomplete live closes without treating a ledger estimate as a fill."""
    if data.get("netting_close_mode") == "carried":
        return {"net_gap": "carried"}
    if any(data.get(flag) for flag in UNRESOLVED_COST_FLAGS) or data.get("emergency_ledger_adjustment"):
        return {"net_gap": "unresolved_fill"}
    if not data.get("netting"):
        return {"net_gap": "costs"}
    if not data.get("exit_exchange_order_id") and not data.get("exit_exchange_order_ids"):
        gap = "exit_order"
    elif not data.get("netting_account") or not data.get("netting_close_account"):
        gap = "account"
    else:
        gap = "netted_costs"
    # Explicit fill prices only. Legacy pnl_usd can reflect a mark, and
    # entry_price/exit_price can be signal prices on recovered positions.
    entry, exit_price, size = (_num(row[key]) for key in ("fill_entry_price", "fill_exit_price", "size"))
    side = {"long": 1, "short": -1}.get(str(row["direction"]).lower())
    if not side or not entry or not exit_price or not size or min(entry, exit_price, size) <= 0:
        return {"net_gap": "unresolved_fill"}
    return {"net_gap": gap, "recorded_fill_pnl_usd": _num((exit_price - entry) * size * side)}


def build_fills(mode: str = "live", *, limit: int = 1000) -> dict[str, Any]:
    """Compact trade rows for the desk's fills, performance and expectation views.

    Live covers every live trade (the whole real account). Paper is scoped to the
    strategies currently in paper, like the paper scorecard, so long-archived
    paper history does not swamp the book on screen.
    """
    mode = _check_mode(mode)
    limit = max(1, min(int(limit or 1000), 5000))
    with get_db() as conn:
        params: list[Any] = [mode]
        scope = ""
        if mode == "paper":
            ids = [str(row["id"]) for row in fleet_strategy_rows(conn, mode)]
            if not ids:
                return {"mode": mode, "fills": [], "truncated": False}
            scope = f" AND COALESCE(strategy_id, strategy) IN ({','.join('?' for _ in ids)})"
            params.extend(ids)
        params.append(limit + 1)
        install_report_clock(conn)
        reports = reported_trades_sql(
            "id, COALESCE(strategy_id, strategy) AS sid, asset, direction, status, "
            "entry_price, exit_price, fill_entry_price, fill_exit_price, signal_entry_price, signal_exit_price, "
            "entry_slippage_bps, exit_slippage_bps, opened_at, closed_at, created_at, "
            "failure_reason, book, regime, signal_data",
            f"WHERE {_trade_mode_sql(mode)}{scope}",
            latest="report_utc(COALESCE(opened_at, created_at)) DESC, id DESC",
        )
        rows = conn.execute(
            f"SELECT *, gross AS gross_pnl_usd, net AS net_pnl_usd FROM ({reports}) "
            "ORDER BY report_utc(COALESCE(opened_at, created_at)) DESC, id DESC",
            params,
        ).fetchall()
        estimates = receipt_estimates.read(conn, {
            str(r["asset"]).upper() for r in rows[:limit] if r["state"] == "CLOSED" and r["net"] is None
        }) if mode == "live" else {}
    fills: list[dict[str, Any]] = []
    for row in rows[:limit]:
        data = _signal_data(row["signal_data"])
        stop = _num(data.get("exchange_stop_price"))
        if stop is None:
            stop = _num(data.get("stop_loss_price") or data.get("stop_loss"))
        slice_blob = data.get("live_capital_slice")
        slice_usd = _num(slice_blob.get("slice_usd")) if isinstance(slice_blob, dict) else None
        if slice_usd is None:
            slice_usd = _num(data.get("kernel_equity_at_entry"))
        gross = _num(row["gross_pnl_usd"])
        net = _num(row["net_pnl_usd"])
        fills.append({
            "id": row["id"],
            "strategy_id": row["sid"],
            "asset": row["asset"],
            "direction": row["direction"],
            "status": str(row["status"] or "").upper(),
            "size": _num(row["size"]),
            "leverage": _num(row["leverage"]),
            "entry_price": _num(row["entry_price"]),
            "exit_price": _num(row["exit_price"]),
            "signal_entry_price": None if data.get("entry_reference_unavailable") else _num(row["signal_entry_price"]),
            "signal_exit_price": None if data.get("exit_reference_unavailable") else _num(row["signal_exit_price"]),
            "entry_slippage_bps": None if data.get("entry_reference_unavailable") else _num(row["entry_slippage_bps"]),
            "exit_slippage_bps": None if data.get("exit_reference_unavailable") else _num(row["exit_slippage_bps"]),
            "opened_at": row["opened_at"],
            "closed_at": row["closed_at"],
            "gross_pnl_usd": gross,
            **({"reconstruction": estimates[row["id"]]}
               if net is None and row["state"] == "CLOSED" and row["id"] in estimates else {}),
            **(_unmeasured_close(row, data) if mode == "live" and row["state"] == "CLOSED" and net is None else {}),
            "net_pnl_usd": net,
            "measurement_status": row["measurement_status"],
            "costs_usd": gross - net if gross is not None and net is not None else None,
            "close_reason": data.get("close_reason"),
            "exit_recovered_from": data.get("exit_recovered_from"),
            "stop_price": stop,
            "take_profit_price": _num(data.get("take_profit_price") or data.get("take_profit")),
            "risk_usd": _num(data.get("sizing_loss_at_stop_usd")),
            "slice_usd": slice_usd,
            "book": row["book"],
            "regime": row["regime"],
            "source": data.get("source"),
            "failure_reason": row["failure_reason"],
        })
    return {"mode": mode, "fills": fills, "truncated": len(rows) > limit}


def build_journal(
    mode: str = "live",
    *,
    strategy_id: str | None = None,
    days: int = 30,
    limit: int = 400,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Newest-first decision timeline for ``mode`` (optionally one strategy)."""
    mode = _check_mode(mode)
    now = now or datetime.now(timezone.utc)
    days = max(1, min(int(days or 30), MAX_DAYS))
    limit = max(1, min(int(limit or 400), MAX_EVENTS))
    since = now - timedelta(days=days)
    sid = str(strategy_id or "").strip() or None
    with get_db() as conn:
        if sid:
            scope_ids = [sid]
        else:
            scope_ids = [str(row["id"]) for row in fleet_strategy_rows(conn, mode)]
        events = [
            *_trade_events(conn, mode, since, sid),
            *_refusal_episodes(conn, mode, since, scope_ids),
            *_regime_events(conn, mode, since, sid),
        ]
    # A close can be in the window even when its entry is not, and vice versa.
    events = [event for event in events if (stamp := _parse_ts(event.get("at"))) and since <= stamp < now]
    events.sort(key=lambda event: _parse_ts(event.get("at")) or since, reverse=True)
    counts: dict[str, int] = {}
    for event in events:
        counts[event["kind"]] = counts.get(event["kind"], 0) + 1
    return {
        "mode": mode,
        "strategy_id": sid,
        "generated_at": now.isoformat(),
        "window_days": days,
        "episode_gap_hours": EPISODE_GAP.total_seconds() / 3600,
        "counts": counts,
        "truncated": len(events) > limit,
        "events": events[:limit],
    }
