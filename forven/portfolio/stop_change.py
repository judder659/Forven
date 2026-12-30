"""Commit additional stop risk with the reviewed book, before retiring the old stop.

The exchange replacement must be reduce-only. The previous order stays in
service until this commit succeeds. A lost reply or a writer race gives no
permission to remove the old protection. All calls here are local SQLite only.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from forven.portfolio.book import current_equity, kv, timestamp
from forven.portfolio.guards import generation
from forven.portfolio.models import identity
from forven.portfolio.sizing import fmt, positive
from forven.price_snapshot import PRICE_MAX_AGE_SECONDS
from forven.trade_payload import parse_trade_signal_data


def same_position(conn: sqlite3.Connection, trade: dict[str, Any]) -> dict[str, Any]:
    cursor = conn.execute(
        "SELECT * FROM trades WHERE id=? AND status='OPEN' AND execution_type='live'",
        (trade["id"],),
    )
    cursor.row_factory = sqlite3.Row
    row = cursor.fetchone()
    if not row or any(
        trade.get(key) != row[key]
        for key in (
            "asset",
            "size",
            "fill_entry_price",
            "direction",
            "book",
            "strategy_id",
            "leverage",
            "signal_data",
            "opened_at",
        )
    ):
        raise ValueError("position_changed")
    return parse_trade_signal_data(row["signal_data"])


@dataclass(frozen=True)
class Authorization:
    trade_id: str
    strategy: str
    token: str
    account: str
    equity: Decimal
    mark: Decimal
    stop: Decimal
    charge: Decimal
    previous: Decimal
    netted: bool

    def commit(
        self,
        conn: sqlite3.Connection,
        trade: dict[str, Any],
        updates: dict[str, Any],
        *,
        now_ms: int,
    ) -> None:
        if (
            not conn.in_transaction
            or trade["id"] != self.trade_id
            or positive(updates["stop_loss_price"]) != self.stop
        ):
            raise ValueError("stop_terms_changed")
        data = same_position(conn, trade)
        if generation(conn, self.strategy) != self.token:
            raise ValueError("book_changed")
        if (
            current_equity(
                conn,
                network="mainnet",
                account_scope=self.account,
                now_ms=now_ms,
                netted=self.netted,
            )
            != self.equity
        ):
            raise ValueError("equity_changed")
        state = kv(conn, "daemon_state")
        checked = timestamp(state.get("last_tick_ts"))
        if not checked or not 0 <= now_ms - checked <= PRICE_MAX_AGE_SECONDS * 1000:
            raise ValueError("stale_mark")
        if positive(state["last_prices"][trade["asset"]]) != self.mark:
            raise ValueError("mark_changed")
        if not self.netted and not updates.get("exchange_stop_order_id"):
            raise ValueError("protection_unknown")
        conn.execute(
            """INSERT INTO portfolio_stop_changes
                (trade_id,scope,at_ms,source,units,entry,previous_stop,stop,mark,risk_usd)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                self.trade_id,
                identity("mainnet", self.account),
                now_ms,
                updates["stop_loss_source"],
                fmt(positive(trade["size"])),
                fmt(positive(trade["fill_entry_price"])),
                fmt(self.previous),
                fmt(self.stop),
                fmt(self.mark),
                fmt(self.charge),
            ),
        )
        _store(conn, self.trade_id, data, updates)


def _store(conn: sqlite3.Connection, trade_id: str, data: dict, updates: dict) -> None:
    old = data.get("exchange_stop_order_id")
    if old and updates.get("exchange_stop_order_id"):
        note_cancellation(data, str(old), pending=True)
    data.update(updates)
    for key in (
        "stop_loss_replace_failed",
        "stop_loss_replace_failed_at",
        "protective_stop_unarmed",
    ):
        data.pop(key, None)
    conn.execute(
        "UPDATE trades SET signal_data=? WHERE id=?", (json.dumps(data), trade_id)
    )


def note_cancellation(data: dict, oid: str, *, pending: bool) -> None:
    key = "protective_cancel_pending_order_ids"
    orders = {str(x) for x in data.get(key) or ()}
    if pending:
        orders.add(oid)
    else:
        orders.discard(oid)
    if orders:
        data[key] = sorted(orders)
    else:
        data.pop(key, None)


@dataclass(frozen=True)
class Tightening:
    """A restoration or reduction needs position identity but no spare capital."""

    trade_id: str
    account: str | None
    stop: Decimal
    netted: bool

    def commit(
        self, conn: sqlite3.Connection, trade: dict, updates: dict, *, now_ms: int
    ) -> None:
        from forven.portfolio.protection import stop_price

        if (
            not conn.in_transaction
            or trade["id"] != self.trade_id
            or positive(updates["stop_loss_price"]) != self.stop
            or (not self.netted and not updates.get("exchange_stop_order_id"))
        ):
            raise ValueError("stop_terms_changed")
        data = same_position(conn, trade)
        before = stop_price(data)
        if before is not None:
            sign = 1 if trade["direction"] == "long" else -1
            try:
                old = positive(before)
            except ValueError:
                old = None
            if old is not None and sign * (self.stop - old) < 0:
                raise ValueError("stop_would_widen")
        _store(conn, self.trade_id, data, updates)
