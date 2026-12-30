"""Exercise the running endpoint, including failed reads and cancellation during startup."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from typing import Any

import pytest
from starlette.datastructures import URL

from forven import api_core, db
from forven.api_domains import live_ws

TRADE = {"id": "T1", "asset": "BTC", "direction": "long", "status": "OPEN", "entry_price": 100.0}


class Stream:
    headers = {"host": "127.0.0.1", "origin": "http://127.0.0.1"}
    scope = {"subprotocols": []}
    url = URL("ws://127.0.0.1/api/ws/live")

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.pings = 0
        self.stop = asyncio.Event()
        self.receiving = asyncio.Event()
        self.closed: int | None = None

    async def accept(self) -> None:
        pass

    async def close(self, code: int = 1000) -> None:
        self.closed = code
        self.stop.set()

    async def receive(self) -> dict:
        self.receiving.set()
        await self.stop.wait()
        return {"type": "websocket.disconnect", "code": 1000}

    async def send_json(self, payload: dict) -> None:
        for item in payload.get("messages", [payload]):
            self.sent.append(item)
            if item["type"] == "ping":
                self.pings += 1
                if self.pings >= 7:
                    self.stop.set()

    def messages(self, name: str) -> list[dict]:
        return [data for data in self.sent if data["type"] == name]


@pytest.fixture
def stream(monkeypatch: pytest.MonkeyPatch, forven_db: object) -> Stream:
    monkeypatch.setattr(live_ws, "WS_TICK_SECONDS", 0)
    monkeypatch.setattr(live_ws, "WS_PING_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(live_ws, "ws_manager", live_ws.ConnectionManager())
    return Stream()


@pytest.mark.asyncio
async def test_live_events_detect_fills_at_a_stationary_price_and_clear_finished_pnl(
    stream: Stream, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = iter([[], [TRADE], [TRADE], []])
    states = {"daemon_state": {"last_prices": {"BTC": 120.0}, "last_tick_ts": time.time()}}
    monkeypatch.setattr(api_core, "kv_get", states.get)
    monkeypatch.setattr(live_ws, "get_open_trades", lambda: next(rows, []))
    await asyncio.wait_for(live_ws.websocket_endpoint(stream), 5)
    events = [event["data"] for event in stream.messages("trade")]
    assert len(events) == 2
    assert events[0]["opened"][0]["id"] == "T1" and not events[0]["closed"]
    assert events[1]["closed"][0]["id"] == "T1" and not events[1]["opened"]
    pnl = stream.messages("position_pnl")
    assert pnl[0]["positions"][0]["pnl_pct"] == pytest.approx(0.2)
    assert pnl[-1]["positions"] == []
    assert stream not in live_ws.ws_manager.active


@pytest.mark.asyncio
async def test_interrupted_reads_never_report_fake_closes_or_lift_an_active_halt(
    stream: Stream, monkeypatch: pytest.MonkeyPatch,
) -> None:
    risk_reads = trade_reads = 0

    def read(key: str, default: Any = None) -> object:
        nonlocal risk_reads
        if key == "daemon_state":
            return {"last_prices": {"BTC": 110 + risk_reads}, "last_tick_ts": time.time()}
        if key == "risk_state":
            risk_reads += 1
            if risk_reads == 2:
                raise TimeoutError("busy")
            if risk_reads == 3:
                return {}
            if risk_reads == 4:
                return {"kill_switch_active": None, "daily_loss_halt": "false"}
            return {"kill_switch_active": True, "daily_loss_halt": True}
        return default

    def positions() -> list[dict]:
        nonlocal trade_reads
        trade_reads += 1
        if trade_reads == 2:
            raise TimeoutError("busy")
        return [TRADE]

    monkeypatch.setattr(api_core, "kv_get", read)
    monkeypatch.setattr(live_ws, "get_open_trades", positions)
    await asyncio.wait_for(live_ws.websocket_endpoint(stream), 5)
    assert trade_reads >= 4 and risk_reads >= 5
    assert not stream.messages("kill_switch_cleared")
    assert not stream.messages("risk_alert")
    assert not stream.messages("trade")


@pytest.mark.asyncio
async def test_invalid_ticks_are_omitted_without_losing_recovery_events(
    stream: Stream, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tick = 0

    def read(key: str, default: Any = None) -> object:
        nonlocal tick
        if key == "daemon_state":
            tick += 1
            if tick == 1:
                return {"last_prices": {"BTC": 74}, "last_tick_ts": time.time() - 600}
            if tick == 2:
                return {"last_prices": {"BTC": "bad", "SOL": -4, "ETH": float("inf")}, "last_tick_ts": time.time()}
            if tick == 3:
                return ["unreadable"]
            return {"last_prices": {"BTC": 118.0}, "last_tick_ts": time.time()}
        if key == "risk_state":
            return {"kill_switch_active": tick < 4, "daily_loss_halt": tick < 4}
        return default

    monkeypatch.setattr(api_core, "kv_get", read)
    monkeypatch.setattr(live_ws, "get_open_trades", lambda: [TRADE])
    await asyncio.wait_for(live_ws.websocket_endpoint(stream), 5)
    assert not stream.messages("init")[0]["data"].get("last_prices")
    assert stream.messages("prices")[-1]["prices"] == {"BTC": 118.0}
    assert len(stream.messages("kill_switch_cleared")) == 1
    assert [item["data"]["kind"] for item in stream.messages("risk_alert")] == ["kill_switch", "daily_loss_halt"]
    assert stream.pings == 7
    json.dumps(stream.sent, allow_nan=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("after_accept", [True, False])
async def test_endpoint_cancellation_always_detaches_socket_and_its_receiver(
    stream: Stream, monkeypatch: pytest.MonkeyPatch, after_accept: bool,
) -> None:
    blocked = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def read(key: str, default: Any = None) -> dict:
        if after_accept and key == "daemon_state":
            loop.call_soon_threadsafe(blocked.set)
            release.wait(5)
        return {}

    monkeypatch.setattr(api_core, "kv_get", read)
    existing = asyncio.all_tasks()
    task = asyncio.create_task(live_ws.websocket_endpoint(stream))
    try:
        await asyncio.wait_for((blocked if after_accept else stream.receiving).wait(), 2)
        assert stream in live_ws.ws_manager.active
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert stream not in live_ws.ws_manager.active
    assert not [child for child in asyncio.all_tasks() - existing if child.get_name() == "ws-client-receiver"]


@pytest.mark.asyncio
async def test_single_slow_send_delivers_init_before_ping_without_replaying_it(
    stream: Stream, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = stream.send_json
    attempts = 0

    async def stall_once(payload: dict) -> None:
        nonlocal attempts
        if payload["type"] == "init":
            attempts += 1
            await asyncio.sleep(0.15)
        await original(payload)

    monkeypatch.setattr(stream, "send_json", stall_once)
    monkeypatch.setattr(live_ws, "WS_SEND_TIMEOUT_SECONDS", 0.1)
    await asyncio.wait_for(live_ws.websocket_endpoint(stream), 5)
    assert stream.sent[0]["type"] == "init" and attempts == 1
    assert len(stream.messages("init")) == 1 and stream.pings == 7


@pytest.mark.asyncio
async def test_blocked_send_releases_client_even_when_receive_never_returns(
    stream: Stream, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def block_forever(payload: dict) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(stream, "send_json", block_forever)
    monkeypatch.setattr(live_ws, "WS_SEND_TIMEOUT_SECONDS", 0.02)
    await asyncio.wait_for(live_ws.websocket_endpoint(stream), 2)
    assert stream not in live_ws.ws_manager.active
    assert stream.closed == 1013


def test_live_snapshot_reuses_readers_and_never_closes_the_outer_scope(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db.kv_set("daemon_state", {"source": "outer"})
    with db.kv_read_scope() as outer:
        inner = sqlite3.connect(":memory:")
        try:
            inner.row_factory = sqlite3.Row
            inner.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT)")
            inner.execute("INSERT INTO kv VALUES (?,?)", ("daemon_state", '{"source":"inner"}'))
            with db.kv_read_scope(connection=inner):
                assert db.kv_get("daemon_state") == {"source": "inner"}
            assert inner.execute("SELECT count(*) FROM kv").fetchone()[0] == 1
            assert inner.in_transaction
            assert db.kv_get("daemon_state") == {"source": "outer"}
            assert outer.execute("SELECT 1").fetchone()[0] == 1
        finally:
            inner.close()
    connections = 0
    connect = db._connect_db

    def count(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        nonlocal connections
        connections += 1
        return connect(*args, **kwargs)

    monkeypatch.setattr(db, "_connect_db", count)
    frame = live_ws._snapshot(0, 0)
    assert frame.daemon == {"source": "outer"}
    assert frame.pending == {} and frame.trades == {}
    assert frame.notifications == []
    assert 1 <= connections <= 2


@pytest.mark.asyncio
async def test_busy_subscriber_cannot_delay_a_healthy_broadcast(
    stream: Stream, monkeypatch: pytest.MonkeyPatch,
) -> None:
    healthy = Stream()
    delivered = asyncio.Event()

    async def blocked(payload: dict) -> None:
        await delivered.wait()
        await asyncio.sleep(0)
        assert healthy.sent == [payload]

    async def receive(payload: dict) -> None:
        healthy.sent.append(payload)
        delivered.set()

    monkeypatch.setattr(stream, "send_json", blocked)
    monkeypatch.setattr(healthy, "send_json", receive)
    manager = live_ws.ws_manager
    await manager.connect(stream)
    await manager.connect(healthy)
    event = {"type": "certification_change"}
    await asyncio.wait_for(manager.broadcast(event), 2)
    assert healthy.sent == [event] and manager.active == [stream, healthy]
    manager.disconnect(healthy)
    manager.disconnect(stream)
    assert not manager.active and not manager._writers


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["FAILED", "filled", "CLOSED", "unavailable", "adjusted"])
async def test_live_reservations_never_imitate_venue_fills(
    stream: Stream, monkeypatch: pytest.MonkeyPatch, result: str,
) -> None:
    pending = dict(TRADE, execution_type="live", signal_data='{"entry_finalization_state":"order_pending"}')
    fill = dict(pending, signal_data='{"entry_finalization_state":"finalized_direct","pending_entry":true}',
                fill_entry_price=100.0)
    snapshots = iter([[], [pending], [] if result == "FAILED" else [fill], []])
    monkeypatch.setattr(live_ws, "get_open_trades", lambda: next(snapshots, []))

    def resolve(ids: list[str]) -> list[dict]:
        if result == "unavailable":
            raise sqlite3.OperationalError("busy")
        return [dict(fill, status="CLOSED" if result in {"adjusted","CLOSED"} else "FAILED",
                     fill_exit_price=103, signal_data=json.dumps({"emergency_ledger_adjustment": result=="adjusted"}))]

    monkeypatch.setattr(live_ws, "_read_closed_trades", resolve)
    await asyncio.wait_for(live_ws.websocket_endpoint(stream), 5)
    events = [event["data"] for event in stream.messages("trade")]
    assert sum(len(event["opened"]) for event in events) == int(result != "FAILED")
    assert sum(len(event["closed"]) for event in events) == int(result == "CLOSED")
