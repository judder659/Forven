"""Non-authoritative timestamps from existing checks. No venue calls or position writes."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from typing import Any

from forven.portfolio.execution import clean_receipt, latest_quote
from forven.portfolio.ledger import event
from forven.portfolio.models import identity
from forven.portfolio.protection import shared_stops
from forven.portfolio.sizing import fmt, positive
from forven.trade_payload import parse_trade_signal_data

log = logging.getLogger(__name__)
Connection = Callable[[float], AbstractContextManager[sqlite3.Connection]]


def bracket_present(
    order: Mapping[str, Any], row: Mapping[str, Any], stop: object
) -> bool:
    """Verify the stop ID's reported terms. Do not substitute a take profit."""
    try:
        if (order.get("coin") or order.get("asset")) != row["asset"]:
            return False
        if any(
            key in order and order[key] is not True
            for key in ("reduceOnly", "reduce_only", "isTrigger")
        ):
            return False
        if "side" in order and order["side"] != (
            "A" if row["direction"] == "long" else "B"
        ):
            return False
        if (
            order.get("tpsl") not in (None, "sl")
            or "take profit" in str(order.get("orderType", "")).lower()
        ):
            return False
        if "sz" in order and positive(order["sz"]) < positive(row["size"]):
            return False
        if "triggerPx" in order and positive(order["triggerPx"]) != positive(stop):
            return False
        return True
    except (ValueError, KeyError, TypeError):
        return False


def _save_first(conn: sqlite3.Connection, trade_id: str, kind: str, at: int) -> None:
    # Require a durable order acknowledgement and an open, confirmed position.
    # Never reinterpret an old observation as the current protection status.
    conn.execute(
        """INSERT INTO portfolio_first_protection(trade_id,kind,observed_ms)
           SELECT a.trade_id,?,? FROM portfolio_strict_acknowledgements a
           JOIN trades t ON t.id=a.trade_id
           JOIN portfolio_strict_context c ON c.trade_id=t.id
           WHERE a.trade_id=? AND a.received_ms<=? AND c.netted=?
             AND t.status='OPEN' AND t.execution_type='live' AND t.fill_entry_price>0
           ON CONFLICT(trade_id) DO NOTHING""",
        (kind, at, trade_id, at, int(kind == "disaster_stop")),
    )


def bracket_check(
    conn: sqlite3.Connection, row: dict, orders: Sequence[dict], observed_ms: int
) -> None:
    """Only the independently read stop can establish first observation."""
    try:
        sd = parse_trade_signal_data(row.get("signal_data"))
        oid = str(sd.get("exchange_stop_order_id") or "")
        if not oid or sd.get("netting") or not row.get("fill_entry_price"):
            return
        for order in orders:
            if str(order.get("oid") or order.get("order_id")) != oid:
                continue
            if not bracket_present(order, row, sd.get("stop_loss_price")):
                return
            # An ID alone establishes identity but not coverage. Require actual
            # direction and size, plus evidence it is the accepted stop.
            if (
                order.get("side")
                and order.get("sz")
                and conn.execute(
                    "SELECT 1 FROM portfolio_strict_acknowledgements WHERE trade_id=? AND stop_id=?",
                    (row["id"], oid),
                ).fetchone()
            ):
                _save_first(conn, row["id"], "bracket_stop", observed_ms)
            return
    except Exception:
        log.warning("Bracket timing unavailable", exc_info=True)


def shared_check(connect: Connection, sweep: dict, observed_ms: int) -> None:
    """Record a verified shared stop once, after the sweep's maintenance has finished."""
    if (
        sweep.get("network") != "mainnet"
        or not sweep.get("resting_stops")
        or not sweep.get("account")
    ):
        return
    try:
        from forven.portfolio.guards import open_rows

        with connect(0.01) as conn:
            if not conn.execute(
                """SELECT 1 FROM trades t JOIN portfolio_strict_context c ON c.trade_id=t.id
                   LEFT JOIN portfolio_first_protection f ON f.trade_id=t.id
                   WHERE t.status='OPEN' AND c.netted=1 AND f.trade_id IS NULL LIMIT 1"""
            ).fetchone():
                return
            conn.execute("BEGIN IMMEDIATE")
            rows = open_rows(conn)
            if not any(r.get("shared_order") for r in rows):
                return
            carried = dict(conn.execute("SELECT coin,units FROM live_netting_carry"))
            verified, problems = shared_stops(
                conn, rows, sweep=sweep, network="mainnet", fresh=True, carry=carried
            )
            for row in rows:
                asset = row["asset"]
                if row["shared_order"] and asset in verified and asset not in problems:
                    _save_first(conn, row["id"], "disaster_stop", observed_ms)
    except Exception:
        log.warning("Shared stop timing unavailable", exc_info=True)


def exit_start(testnet: bool, asset: str) -> dict:
    """Local handoff time. Use only a quote already available at that instant."""
    if testnet:
        return {}
    try:
        now = time.time_ns() // 1_000_000
        return {
            "exit_requested_ms": now,
            "decision_quote": latest_quote("mainnet", asset, now),
        }
    except Exception:
        return {}


def exit_report(
    connect: Connection,
    trade_id: str,
    start: dict,
    result: object,
    outcome: str,
    requested: object,
) -> dict | None:
    """Best-effort, post-response diagnostics. Preserve partial and repeated attempts separately."""
    if not start:
        return None
    try:
        reply = result if isinstance(result, dict) else {}
        record = (
            clean_receipt(
                {**(clean_receipt(reply.get("portfolio_execution")) or {}), **start}
            )
            or {}
        )
        if not record.get("exit_requested_ms"):
            return None
        received = time.time_ns() // 1_000_000
        if reply.get("netting_fill_price_estimated") or reply.get(
            "netting_carry_sent_units"
        ):
            state = "carry_or_estimate"
        elif outcome in {"filled", "partial", "unfilled"}:
            state = outcome
        else:
            state = "unknown"
        data = {
            "outcome": state,
            "requested_units": fmt(positive(requested)),
            "execution": record,
        }
        with connect(0.01) as conn:
            row = conn.execute(
                "SELECT scope_id,decision_id FROM portfolio_strict_context WHERE trade_id=?",
                (trade_id,),
            ).fetchone()
            if row:
                conn.execute("BEGIN IMMEDIATE")
                event(
                    conn,
                    row[0],
                    identity("exit_report", trade_id, record),
                    "exit_report",
                    row[1] or trade_id,
                    start["exit_requested_ms"],
                    received,
                    data,
                )
        return record
    except Exception:
        log.warning("Exit timing unavailable", exc_info=True)
        return None


def exit_details(data: dict, entry_side: str, *, include_quotes: bool = False) -> dict:
    """Report exit price moves on the opposite side. Carry cannot supply a fill."""
    from forven.portfolio.execution import benchmarks

    evidence = clean_receipt(data.get("execution")) or {}
    confirmed = data.get("outcome") in {"filled", "partial"}
    report = {
        "outcome": data.get("outcome"),
        "requested_units": data.get("requested_units"),
        **{
            k: evidence.get(k)
            for k in ("exit_requested_ms", "submitted_ms", "ack_ms", "duration_us")
        },
        "filled_units": evidence.get("filled_units") if confirmed else None,
        "fill_price": evidence.get("fill_price") if confirmed else None,
    }
    if include_quotes and confirmed:
        side = {"long": "short", "short": "long"}.get(entry_side)
        report["quotes"] = benchmarks(
            {
                "side": side,
                "decision_ms": evidence.get("exit_requested_ms"),
                "decision_quote": evidence.get("decision_quote"),
            },
            None,
            {},
            [],
            live=True,
            order=evidence,
        )
        # A close handoff is a decision benchmark, not a signal-known quote.
        report["quotes"]["stages"] = report["quotes"]["stages"][1:]
    return report
