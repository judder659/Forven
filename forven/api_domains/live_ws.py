from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

from fastapi import WebSocket, WebSocketDisconnect

from forven import api_core as core
from forven.api_security import WS_PROTOCOL, require_api_access_ws
from forven.async_utils import spawn
from forven.db import get_open_trades, kv_read_scope
from forven.notification_catalog import category_for_event, normalize_severity
from forven.notifications import is_actionable_notification, notification_ack_token, notification_scope
from forven.price_snapshot import finite_number, fresh_prices

WS_TICK_SECONDS = 1.0
WS_PING_INTERVAL_SECONDS = 3.0
WS_SEND_TIMEOUT_SECONDS = 2.5
# Keep a slow frame in flight through one grace interval. Cancelling it early
# can lose a trade, halt, or notification whose cursor has already advanced.
WS_SEND_TIMEOUT_GRACE = 2
WS_READ_TIMEOUT_SECONDS = 2.5

_UNPUSHED_NOTIFICATION_STATUSES = {"suppressed", "dropped"}
_PUSHED_NOTIFICATION_METADATA = ("execution_type", "execution_mode", "strategy_id", "trade_id", "asset", "test_notification")
_T = TypeVar("_T")


class ConnectionManager:
    """Serialize frames per client without blocking other clients on a slow reader."""

    def __init__(self) -> None:
        self.active: list[WebSocket] = []
        self._writers: dict[WebSocket, asyncio.Lock] = {}

    async def connect(self, ws: WebSocket) -> None:
        if WS_PROTOCOL in getattr(ws, "scope", {}).get("subprotocols", []):
            await ws.accept(subprotocol=WS_PROTOCOL)
        else:
            await ws.accept()
        self._writers[ws] = asyncio.Lock()
        self.active.append(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self._writers.pop(ws, None)
        if ws in self.active:
            self.active.remove(ws)

    async def send(self, ws: WebSocket, message: dict) -> bool:
        writer = self._writers.get(ws)
        if writer is None:
            return False
        try:
            async with asyncio.timeout(WS_SEND_TIMEOUT_SECONDS * WS_SEND_TIMEOUT_GRACE), writer:
                if self._writers.get(ws) is not writer:
                    return False
                await ws.send_json(message)
            return True
        except TimeoutError:
            core.log.warning("WebSocket backpressure exceeded the send deadline, requesting a reconnect")
        except Exception:
            core.log.debug("WebSocket send failed", exc_info=True)
        self.disconnect(ws)
        try:
            async with asyncio.timeout(1):
                await ws.close(code=1013)
        except Exception:
            pass  # The peer may already have closed.
        return False

    async def broadcast(self, message: dict) -> None:
        await asyncio.gather(*(self.send(ws, message) for ws in tuple(self.active)))


ws_manager = ConnectionManager()


def _read(operation: Callable[[], _T]) -> _T | None:
    """A missed observation must never become a zero balance or a cleared risk flag."""
    try:
        return operation()
    except (sqlite3.Error, OSError, TypeError, ValueError, KeyError, OverflowError):
        core.log.debug("WebSocket observation unavailable", exc_info=True)
        return None


@dataclass
class _Snapshot:
    daemon: dict | None = None
    risk: dict | None = None
    trades: dict[str, dict] | None = None
    pending: dict[int, dict] | None = None
    log_id: int | None = None
    logs: list[dict] | None = None
    notification_id: int | None = None
    notifications: list[dict] | None = None


def _snapshot(log_id: int | None, notification_id: int | None) -> _Snapshot:
    """Read each stream once per tick. Missing optional tables are isolated."""
    frame = _Snapshot(log_id=log_id, notification_id=notification_id)
    with core.get_db() as conn, kv_read_scope(connection=conn):
        def rows(sql: str, values: tuple = ()) -> list[dict]:
            return [dict(row) for row in conn.execute(sql, values)]

        daemon = _read(lambda: core.kv_get("daemon_state", None))
        risk = _read(lambda: core.kv_get("risk_state", None))
        frame.daemon = daemon if isinstance(daemon, dict) else None
        frame.risk = risk if isinstance(risk, dict) else None
        pending = _read(lambda: rows(
            "SELECT id, approval_type, target_type, target_id, requested_status, reason, created_at "
            "FROM approvals WHERE status = 'pending_approval' ORDER BY id"
        ))
        if pending is not None:
            frame.pending = {int(item["id"]): item for item in pending}
        if log_id is None:
            frame.log_id = _read(lambda: int(conn.execute("SELECT COALESCE(MAX(id),0) FROM activity_log").fetchone()[0]))
        else:
            frame.logs = _read(lambda: rows("SELECT * FROM activity_log WHERE id > ? ORDER BY id LIMIT 20", (log_id,)))
            if frame.logs:
                frame.log_id = int(frame.logs[-1]["id"])
        if notification_id is None:
            frame.notification_id = _read(lambda: int(
                conn.execute("SELECT COALESCE(MAX(id),0) FROM notifications").fetchone()[0]
            ))
        else:
            frame.notifications = _read(lambda: rows(
                "SELECT id, event_type, severity, source, title, summary, body, dedupe_key, status, metadata, created_at "
                "FROM notifications WHERE id > ? ORDER BY id LIMIT 25", (notification_id,)
            ))
            if frame.notifications:
                frame.notification_id = int(frame.notifications[-1]["id"])

    # A fill can arrive between two identical quotes, or while the feed is down.
    trades = _read(get_open_trades)
    if isinstance(trades, list) and all(isinstance(t, dict) and t.get("id") is not None for t in trades):
        # The scanner registers OPEN before order submission. This is a
        # notification baseline, never the risk ledger. A reservation that
        # later fails must not generate an open and an invented close.
        frame.trades = {str(t["id"]): t for t in trades if _confirmed_trade(t)}
    return frame


def _confirmed_trade(trade: dict, *, closing: bool = False) -> bool:
    if str(trade.get("execution_type") or "").lower() != "live":
        return True
    price = finite_number(trade.get("fill_exit_price" if closing else "fill_entry_price"))
    if price is None or price <= 0 or trade.get("status") != ("CLOSED" if closing else "OPEN"):
        return False
    raw = trade.get("signal_data")
    try:
        sd = raw if isinstance(raw, dict) else json.loads(raw or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(sd, dict) and not (
        sd.get("pending_open_reconcile") or sd.get("fill_persistence_failed")
        or sd.get("entry_finalization_state") in {"order_pending", "pending_reconciliation", "reconcile_required"}
        or (closing and (sd.get("emergency_ledger_adjustment") or sd.get("pending_close_reconcile")))
    )


def _position_pnl(trades: dict[str, dict] | None, prices: dict[str, float]) -> list[dict]:
    positions = []
    for key, trade in (trades or {}).items():
        asset = trade.get("asset")
        mark = prices.get(asset) if isinstance(asset, str) else None
        entry = finite_number(trade.get("entry_price"))
        direction = str(trade.get("direction") or "").lower()
        if mark is None or entry is None or entry <= 0 or direction not in ("long", "short"):
            continue
        pct = (mark - entry) / entry * (1 if direction == "long" else -1)
        if math.isfinite(pct):
            positions.append({"id": trade.get("id", key), "asset": asset, "pnl_pct": round(pct, 6), "current_price": mark})
    return positions


def _read_closed_trades(trade_ids: list[str]) -> list[dict]:
    if not trade_ids:
        return []
    placeholders = ",".join("?" for _ in trade_ids)
    with core.get_db() as conn:
        rows = conn.execute(
            # Older paper ledgers lack fill columns. Only _trade_summary's
            # explicit allowlist is sent to the websocket.
            f"SELECT * FROM trades WHERE id IN ({placeholders})",
            trade_ids,
        ).fetchall()
    return [dict(r) for r in rows]


def _notification_event(row: dict) -> dict:
    try:
        metadata = json.loads(row.get("metadata") or "{}")
    except (TypeError, ValueError):
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    severity = normalize_severity(row.get("severity"))
    return {
        "id": int(row["id"]),
        "ack_token": notification_ack_token(row),
        "notification_scope": notification_scope(),
        "event_type": str(row.get("event_type") or ""),
        "category": category_for_event(row.get("event_type"), severity, metadata),
        "severity": severity,
        "source": row.get("source"),
        "title": row.get("title"),
        "summary": row.get("summary"),
        "status": row.get("status"),
        "created_at": row.get("created_at"),
        "actionable": is_actionable_notification({**row, "severity": severity}),
        "metadata": {key: metadata[key] for key in _PUSHED_NOTIFICATION_METADATA if key in metadata},
    }


def _trade_summary(trade: dict) -> dict:
    return {
        "id": str(trade.get("id")),
        "display_id": trade.get("display_id"),
        "asset": trade.get("asset"),
        "direction": trade.get("direction"),
        "strategy": trade.get("strategy"),
        "execution_type": trade.get("execution_type"),
        "source": trade.get("source"),
        "entry_price": trade.get("entry_price"),
        "exit_price": trade.get("exit_price"),
        "pnl_pct": trade.get("net_pnl_pct") if trade.get("net_pnl_pct") is not None else trade.get("pnl_pct"),
        "status": trade.get("status"),
    }


def _activity_messages(entries: list[dict]) -> list[dict]:
    if not entries:
        return []
    messages = [{"type": "logs", "entries": entries}]
    for entry in entries:
        if entry.get("level") == "trade":
            messages.append({"type": "trade", "data": entry})
        mapped = core._classify_activity_log_event(entry)
        if mapped:
            messages.append({"type": "event", "event": mapped, "data": entry})
            messages.append({"type": mapped, "data": entry})
            if mapped in {"task_queued", "task_completed", "task_failed"}:
                messages.append({"type": "event", "event": "task_status_changed", "data": entry})
                messages.append({"type": "task_status_changed", "data": entry})
    return messages


@dataclass
class _RiskState:
    kill_switch_active: bool | None = None
    daily_loss_halt: bool | None = None
    warning_bucket: int = -1

    def observe(self, risk: dict | None, daemon: dict | None, *, initial: bool = False) -> list[dict]:
        messages = []
        for field, kind in (("kill_switch_active", "kill_switch"), ("daily_loss_halt", "daily_loss_halt")):
            value = (risk or {}).get(field)
            if not isinstance(value, bool):
                continue  # A missing or corrupt flag can never announce clearance.
            last = getattr(self, field)
            setattr(self, field, value)
            if initial or last is value or (last is None and not value):
                continue
            data = {field: value, "ts": core._now()}
            if field == "kill_switch_active":
                messages.append({"type": "kill_switch_activated" if value else "kill_switch_cleared", "data": data})
            messages.append({"type": "risk_alert", "data": {"kind": kind, **data}})

        snapshot = (daemon or {}).get("risk")
        drawdown = finite_number(snapshot.get("drawdown_pct")) if isinstance(snapshot, dict) else None
        if not initial and drawdown is not None:
            if drawdown < 0.08:
                self.warning_bucket = -1
            else:
                bucket = int(drawdown * 100) if math.isfinite(drawdown * 100) else -1
                if bucket != self.warning_bucket and bucket >= 0:
                    self.warning_bucket = bucket
                    messages.append({"type": "risk_alert", "data": {
                        "kind": "drawdown_warning", "drawdown_pct": drawdown, "ts": core._now(),
                    }})
        return messages


async def _trade_event(current: dict[str, dict], previous: dict[str, dict]) -> dict:
    opened = sorted(current.keys() - previous.keys())
    closed_ids = sorted(previous.keys() - current.keys())
    closed_rows: dict[str, dict] = {}
    if closed_ids:
        try:
            async with asyncio.timeout(WS_READ_TIMEOUT_SECONDS):
                rows = await asyncio.to_thread(_read_closed_trades, closed_ids)
            closed_rows = {str(row["id"]): row for row in rows}
        except (sqlite3.Error, OSError, TypeError, ValueError):
            core.log.debug("Could not enrich live trade changes", exc_info=True)
    confirmed_closed = []
    for key in closed_ids:
        row = closed_rows.get(key)
        if str(previous[key].get("execution_type") or "").lower() == "live":
            if not row or row.get("execution_type") != "live" or not _confirmed_trade(row, closing=True):
                continue
        confirmed_closed.append(_trade_summary(row or previous[key]))
    return {
        "type": "trade",
        "data": {
            "opened": [_trade_summary(current[key]) for key in opened],
            "closed": confirmed_closed,
        },
    }


async def _drain_client_messages(ws: WebSocket) -> int | None:
    """Consume client frames so pong traffic cannot fill the receive buffer."""
    try:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                code = msg.get("code")
                return int(code) if code is not None else None
    except WebSocketDisconnect as exc:
        return exc.code
    except Exception:
        core.log.debug("WebSocket receive loop aborted", exc_info=True)
        return None


async def _observe(previous: _Snapshot | None = None) -> _Snapshot:
    log_id = previous.log_id if previous else None
    notification_id = previous.notification_id if previous else None
    try:
        async with asyncio.timeout(WS_READ_TIMEOUT_SECONDS):
            return await asyncio.to_thread(_snapshot, log_id, notification_id)
    except (sqlite3.Error, OSError, TypeError, ValueError):
        core.log.debug("WebSocket could not read live snapshot", exc_info=True)
        return _Snapshot(log_id=log_id, notification_id=notification_id)


async def websocket_endpoint(ws: WebSocket) -> None:
    # HTTP middleware does not cover handshakes. Require the same key and
    # cross-site origin restrictions before accepting or reading any state.
    if not await require_api_access_ws(ws):
        return

    client = getattr(ws, "client", None)
    client_label = f"{getattr(client, 'host', 'unknown')}:{getattr(client, 'port', '')}".rstrip(":")
    receiver: asyncio.Task[int | None] | None = None
    await ws_manager.connect(ws)
    try:
        core.log.info("WebSocket connected: %s", client_label)
        frame = await _observe()
        daemon = frame.daemon or {}
        prices = fresh_prices(daemon)
        trades = frame.trades
        pnl = _position_pnl(trades, prices)
        pending = frame.pending
        risk = _RiskState()
        risk.observe(frame.risk, daemon, initial=True)
        init = {"type": "init", "data": {**daemon, "last_prices": prices}, "positions": pnl}
        if not await ws_manager.send(ws, core.json_safe_payload(init)):
            return

        receiver = spawn(_drain_client_messages(ws), name="ws-client-receiver")
        last_ping_sent = time.monotonic()
        while not receiver.done() and ws in ws_manager.active:
            await asyncio.sleep(WS_TICK_SECONDS)
            if receiver.done():
                break
            now = time.monotonic()
            if now - last_ping_sent >= WS_PING_INTERVAL_SECONDS:
                if not await ws_manager.send(ws, {"type": "ping", "ts": core._now()}):
                    break
                last_ping_sent = now

            frame = await _observe(frame)
            messages = risk.observe(frame.risk, frame.daemon)
            if frame.daemon is not None:
                daemon = frame.daemon
            marks = fresh_prices(daemon)
            if marks != prices:
                messages.append({"type": "prices", "prices": marks})
                prices = marks

            # The initial baseline may be unknown. A subsequent successful
            # read establishes it without inventing orders, closures or approvals.
            if frame.trades is not None:
                if trades is not None and frame.trades.keys() != trades.keys():
                    change = await _trade_event(frame.trades, trades)
                    if change["data"]["opened"] or change["data"]["closed"]:
                        messages.append(change)
                trades = frame.trades
            positions = _position_pnl(trades, prices)
            if positions != pnl:
                messages.append({"type": "position_pnl", "positions": positions})
                pnl = positions

            if frame.pending is not None:
                if pending is not None:
                    for key in sorted(frame.pending.keys() - pending.keys()):
                        messages.append({"type": "approval_created", "data": frame.pending[key]})
                    resolved = sorted(pending.keys() - frame.pending.keys())
                    if resolved:
                        messages.append({"type": "approval_resolved", "data": {"ids": resolved}})
                pending = frame.pending

            for row in frame.notifications or ():
                if str(row.get("status") or "").strip().lower() not in _UNPUSHED_NOTIFICATION_STATUSES:
                    messages.append({"type": "notification", "data": _notification_event(row)})
            messages.extend(_activity_messages(frame.logs or []))
            batch = core._coalesce_ws_messages(messages)
            if batch and not await ws_manager.send(ws, core.json_safe_payload(batch)):
                break
    except WebSocketDisconnect:
        pass
    except Exception:
        core.log.exception("WebSocket loop crashed for %s", client_label)
    finally:
        # Detach before awaiting anything: cancellation can also arrive while
        # reading the initial snapshot or while draining the client receiver.
        ws_manager.disconnect(ws)
        code = None
        if receiver is not None:
            if not receiver.done():
                receiver.cancel()
            result, = await asyncio.gather(receiver, return_exceptions=True)
            if isinstance(result, int):
                code = result
        core.log.info("WebSocket disconnected: %s (code=%s)", client_label, code)


__all__ = ["ConnectionManager", "websocket_endpoint", "ws_manager"]
