"""Strict IOC evidence, shared by admission, restart recovery and operator history.

Only an order-specific reply supplies a fill. The independent wallet snapshot
must agree before replaying it. No retries, credential reads or network calls.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from forven.portfolio.execution import clean_receipt
from forven.portfolio.models import encode, identity
from forven.portfolio.sizing import ZERO, positive
from forven.portfolio.timeline import bracket_present, exit_details
from forven.trade_payload import parse_trade_signal_data


def scope_id(account_scope: str | None) -> str:
    from forven.portfolio.book import scope_view

    return identity(scope_view("mainnet", account_scope))


def acknowledge(
    conn: sqlite3.Connection,
    *,
    trade_id: str,
    attempt: str,
    client_id: str,
    venue_id: str,
    stop_id: str | None,
    target_id: str | None,
    evidence: dict,
    received_ms: int,
) -> bool:
    """Persist the received facts separately from the later trade/stop writes."""
    receipt = clean_receipt(evidence) or {}
    if not conn.in_transaction or not venue_id or not client_id:
        raise ValueError("invalid_acknowledgement")
    recorded = conn.execute(
        """INSERT INTO portfolio_strict_acknowledgements
             (trade_id,venue_id,stop_id,target_id,received_ms,price,units,evidence)
           SELECT s.trade_id,?,?,?,?,?,?,? FROM portfolio_strict_submissions s
           JOIN portfolio_strict_preflights p USING(trade_id)
           JOIN portfolio_strict_intents i USING(trade_id)
           WHERE s.trade_id=? AND p.attempt=? AND s.client_id=? AND i.refused_ms IS NULL
             AND s.submitted_ms<=?
           ON CONFLICT(trade_id) DO NOTHING""",
        (
            venue_id,
            stop_id,
            target_id,
            received_ms,
            receipt.get("fill_price"),
            receipt.get("filled_units"),
            encode(receipt),
            trade_id,
            attempt,
            client_id,
            received_ms,
        ),
    )
    return recorded.rowcount == 1


def unresolved(trade: Mapping[str, Any]) -> bool:
    sd = parse_trade_signal_data(trade.get("signal_data"))
    return bool(
        not trade.get("fill_entry_price")
        or sd.get("pending_open_reconcile")
        or sd.get("fill_persistence_failed")
        or sd.get("entry_finalization_state")
        in {"order_pending", "pending_reconciliation", "reconcile_required"}
    )


def detached(conn: sqlite3.Connection) -> bool:
    """A deleted/failed trade or a premature close cannot release an unknown submission."""
    return (
        conn.execute(
            """SELECT 1 FROM portfolio_strict_intents i LEFT JOIN trades t ON t.id=i.trade_id
           WHERE i.refused_ms IS NULL AND (t.id IS NULL OR t.execution_type IS NOT 'live'
             OR (t.status IS NOT 'OPEN' AND (t.status IS NOT 'CLOSED'
                 OR COALESCE(t.fill_entry_price,0)<=0))) LIMIT 1"""
        ).fetchone()
        is not None
    )


def active_claims(conn: sqlite3.Connection) -> list[dict]:
    """Facts that would invalidate a position snapshot taken during a submission."""
    cursor = conn.execute(
        """SELECT t.id,t.book,t.size,t.fill_entry_price,t.direction,t.asset,
                  c.account_tag,c.scope_id,c.netted,c.book AS claimed_book,
                  c.asset AS claimed_asset,c.side AS claimed_side,
                  p.claimed_ms,s.submitted_ms,a.received_ms,i.refused_ms
           FROM trades t JOIN portfolio_strict_preflights p ON p.trade_id=t.id
           LEFT JOIN portfolio_strict_context c USING(trade_id)
           LEFT JOIN portfolio_strict_submissions s USING(trade_id)
           LEFT JOIN portfolio_strict_acknowledgements a USING(trade_id)
           LEFT JOIN portfolio_strict_intents i USING(trade_id)
           WHERE t.status='OPEN' AND t.execution_type='live' ORDER BY t.id"""
    )
    cursor.row_factory = sqlite3.Row
    return [dict(row) for row in cursor]


def strict_ids(conn: sqlite3.Connection) -> set[str]:
    return {
        r[0]
        for r in conn.execute(
            """SELECT t.id FROM trades t JOIN portfolio_strict_preflights p ON t.id=p.trade_id
           WHERE t.status='OPEN' AND t.execution_type='live'"""
        )
    }


def _matching_wallet(
    row: dict,
    others: Sequence[dict],
    units: Decimal,
    price: Decimal,
    positions: Sequence[dict],
    netted: bool,
) -> bool:
    signed = units if row["direction"] == "long" else -units
    for other in others:
        if other["id"] == row["id"] or other["asset"] != row["asset"]:
            continue
        sd = parse_trade_signal_data(other.get("signal_data"))
        if (
            not netted
            or unresolved(other)
            or sd.get("pending_close_reconcile")
            or not sd.get("netting")
        ):
            return False
        signed += positive(other["size"]) * (1 if other["direction"] == "long" else -1)
    matches = [p for p in positions if p["asset"] == row["asset"]]
    if not matches:
        return signed == ZERO
    if len(matches) != 1:
        return False
    position = matches[0]
    actual = positive(position["size"]) * (1 if position["direction"] == "long" else -1)
    if abs(actual - signed) > Decimal("1e-12"):
        return False
    return netted or abs(positive(position["entry_price"]) - price) <= price * Decimal(
        "1e-9"
    )


def restore(
    conn: sqlite3.Connection,
    *,
    trades: Sequence[dict],
    positions: Sequence[dict],
    orders: Sequence[dict],
    account_scope: str | None,
    account_tag: str,
    netted: bool,
    netting_account: str | None,
    now_ms: int,
) -> list[str]:
    """Replay an interrupted fill write only for the original wallet, request and trade.

    The caller supplies only trades routed to this account. Require a fresh
    writer lock and re-read the original records before applying evidence.
    """
    if not account_scope or not account_tag or (netted and not netting_account):
        return []
    if not conn.in_transaction:
        raise ValueError("writer_required")
    from forven.portfolio import maker_close
    from forven.transition_evidence import result_object

    scope = scope_id(account_scope)
    recovered = []
    for trade in trades:
        if not unresolved(trade):
            continue
        tid = trade["id"]
        cursor = conn.execute(
            """SELECT s.*,p.leverage,c.source,c.strategy_id,c.book,a.venue_id,a.stop_id,a.target_id,
                       a.received_ms,a.price AS fill_price,a.units AS filled,a.evidence
               FROM portfolio_strict_submissions s JOIN portfolio_strict_context c USING(trade_id)
               JOIN portfolio_strict_preflights p USING(trade_id)
               JOIN portfolio_strict_intents i USING(trade_id)
               JOIN portfolio_strict_acknowledgements a USING(trade_id)
               WHERE s.trade_id=? AND i.refused_ms IS NULL AND c.scope_id=? AND c.account_tag=s.account_tag
                 AND s.account_tag=? AND c.netted=? AND c.asset=s.asset AND c.side=s.side
                 AND p.confirmed_ms IS NOT NULL AND a.received_ms BETWEEN s.submitted_ms AND ?""",
            (tid, scope, account_tag, int(netted), now_ms),
        )
        cursor.row_factory = sqlite3.Row
        data = cursor.fetchone()
        if not data or not data["filled"] or not data["fill_price"]:
            continue
        sd = result_object(trade["signal_data"])
        if sd is None or maker_close.KEY in sd or maker_close.emergency_pending(sd):
            continue
        sd = dict(sd)
        qty, price = positive(data["filled"]), positive(data["fill_price"])
        if (
            trade.get("fill_entry_price") is not None
            or trade["direction"] != data["side"]
            or trade["asset"] != data["asset"]
            or data["book"] != trade.get("book")
            or (trade.get("strategy_id") or trade.get("strategy"))
            != data["strategy_id"]
            or sd.get("pending_close_reconcile")
            or qty > positive(data["units"])
            or (
                sd.get("entry_exchange_order_id")
                and str(sd["entry_exchange_order_id"]) != data["venue_id"]
            )
            or (
                sd.get("entry_exchange_client_order_id")
                and sd["entry_exchange_client_order_id"] != data["client_id"]
            )
            or not _matching_wallet(trade, trades, qty, price, positions, netted)
        ):
            continue
        if netted:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if any(
                name in tables
                and conn.execute(
                    f"SELECT 1 FROM {name} WHERE coin=?", (data["asset"],)
                ).fetchone()
                for name in ("live_netting_carry_pending", "live_netting_carry")
            ):
                continue
        active = {
            str(o.get("oid") or o.get("order_id"))
            for o in orders
            if (o.get("coin") or o.get("asset")) == trade["asset"]
        }
        if data["venue_id"] in active:
            continue
        sd.update(
            entry_exchange_client_order_id=data["client_id"],
            entry_exchange_order_id=data["venue_id"],
            filled_size=float(qty),
            sizing_filled_units=float(qty),
            sizing_submitted_units=float(positive(data["units"])),
            exchange_leverage=data["leverage"],
            entry_finalization_state="finalized_reconciled",
            entry_finalized_at=datetime.fromtimestamp(
                now_ms / 1000, timezone.utc
            ).isoformat(),
            portfolio_execution=clean_receipt(json.loads(data["evidence"])),
            netting=netted,
            exchange_stop_requested=not netted,
            stop_loss_price=float(positive(data["stop"])),
            entry_recovered_from="matched_ioc_receipt",
        )
        if netted:
            sd["netting_account"] = netting_account
        else:
            sd["exchange_stop_order_id"] = (
                data["stop_id"]
                if data["stop_id"] in active
                and any(
                    str(o.get("oid") or o.get("order_id")) == data["stop_id"]
                    and bracket_present(o, {**trade, "size": qty}, data["stop"])
                    for o in orders
                )
                else None
            )
            sd["exchange_take_profit_order_id"] = (
                data["target_id"] if data["target_id"] in active else None
            )
        for k in (
            "pending_open_reconcile",
            "pending_open_reconcile_at",
            "fill_persistence_failed",
            "open_execution_failure_reason",
        ):
            sd.pop(k, None)
        if not conn.execute(
            """UPDATE trades SET entry_price=?,fill_entry_price=?,size=?,signal_data=?
               WHERE id=? AND status='OPEN' AND execution_type='live' AND fill_entry_price IS NULL
                 AND size=? AND signal_data IS ? AND direction=? AND asset=? AND book IS ?""",
            (
                float(price),
                float(price),
                float(qty),
                json.dumps(sd),
                tid,
                trade["size"],
                trade["signal_data"],
                trade["direction"],
                trade["asset"],
                trade.get("book"),
            ),
        ).rowcount:
            continue
        conn.execute(
            "UPDATE portfolio_positions SET entry_price=? WHERE trade_id=?",
            (float(price), tid),
        )
        recovered.append(tid)
    return recovered


def recent(conn: sqlite3.Connection, scope: str) -> list[dict]:
    """Latest authorized attempts for this exact route set, without addresses or client IDs."""
    cursor = conn.execute(
        """SELECT c.trade_id,c.source,c.strategy_id,c.side,c.asset,c.book,
                  CASE WHEN EXISTS (
                    SELECT 1 FROM portfolio_decisions d JOIN portfolio_batches b USING(batch_id)
                    WHERE d.decision_id=c.decision_id AND b.scope=c.scope_id AND b.mode='observe'
                      AND b.run_id='scanner' AND d.strategy_id=c.strategy_id AND d.asset=c.asset
                      AND d.side=c.side
                  ) THEN c.decision_id END AS decision_id,
                  p.claimed_ms,p.confirmed_ms,p.units,p.worst_price,p.stop,p.reserved_usd,
                  s.submitted_ms,s.price_limit,s.units AS submitted_units,i.refused_ms,
                  a.received_ms AS ack_ms,a.price AS reported_price,a.units AS reported_units,
                  CASE WHEN a.stop_id IS NOT NULL THEN a.received_ms END AS stop_ack_ms,
                  f.observed_ms AS protection_verified_ms, f.kind AS protection_kind,
                  (SELECT e.payload FROM portfolio_events e
                   WHERE e.scope=c.scope_id AND e.subject=COALESCE(c.decision_id,c.trade_id)
                     AND e.kind='exit_report' ORDER BY e.seq DESC LIMIT 1) AS last_exit,
                  t.status,t.fill_entry_price,t.signal_data
           FROM portfolio_strict_context c JOIN portfolio_strict_preflights p USING(trade_id)
           JOIN portfolio_strict_intents i USING(trade_id)
           LEFT JOIN portfolio_strict_submissions s USING(trade_id)
           LEFT JOIN portfolio_strict_acknowledgements a USING(trade_id)
           LEFT JOIN portfolio_first_protection f USING(trade_id)
           LEFT JOIN trades t ON t.id=c.trade_id
           WHERE c.scope_id=? ORDER BY c.at_ms DESC,c.trade_id DESC LIMIT 20""",
        (scope,),
    )
    cursor.row_factory = sqlite3.Row
    rows = []
    for raw in cursor:
        row = dict(raw)
        status = row["status"]
        if row["refused_ms"] is not None:
            state = (
                "entry_refused"
                if not row["fill_entry_price"]
                else "submission_unmatched"
            )
        elif status not in {"OPEN", "CLOSED"} or (
            status == "CLOSED" and not row["fill_entry_price"]
        ):
            state = "unmatched_claim"
        elif not unresolved(row):
            state = "closed" if status == "CLOSED" else "open"
        elif row["ack_ms"]:
            state = "acknowledged"
        elif row["submitted_ms"]:
            state = "submission_unknown"
        elif row["confirmed_ms"]:
            state = "leverage_confirmed"
        else:
            state = "preflight"
        row.pop("signal_data")
        row.pop("status")
        row.pop("fill_entry_price")
        if row["last_exit"]:
            row["last_exit"] = exit_details(json.loads(row["last_exit"]), row["side"])
        row["state"] = state
        row["book"] = row["book"] or "main"
        rows.append(row)
    return rows
