"""One independent subscription snapshot per account read.

The transport exposes no exchange action. Require all acknowledgements and an
initial snapshot for each subscription. Drain the unsubscribe barrier before
requesting another snapshot, including the final pre-dispatch read.
"""

from __future__ import annotations

import inspect
import ssl
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from websockets.sync.client import connect

from forven.exchange.pool_live import unified
from forven.exchange.pool_live.transport import (
    HOSTS,
    LIMIT,
    Info,
    Json,
    decode,
    obj,
    rows,
)
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import encode


@dataclass(frozen=True, repr=False)
class Observation:
    active: dict[str, Json]
    states: Json
    outside: dict[str, Json]
    funds: Json


class AccountStream:
    def __init__(self, info: Info, assets: tuple[str, ...]) -> None:
        self.info = info
        self.assets = assets
        t = info.target
        if not assets or len(assets) != len(set(assets)):
            raise Conflict("wrong_market_set")
        subscriptions: list[Json] = [
            {"type": "activeAssetData", "user": t.owner, "coin": coin}
            for coin in assets
        ]
        if t.account_mode == "unified":
            subscriptions.extend(
                (
                    {"type": "allDexsClearinghouseState", "user": t.owner},
                    {"type": "spotState", "user": t.owner},
                )
            )
            subscriptions.extend(
                {"type": "openOrders", "user": t.owner, "dex": dex}
                for dex in t.other_dexes
            )
        self.subs = {encode(k): k for k in subscriptions}
        self._pending: set[str] = set()
        self._lock = threading.Lock()
        self._ws: Any = None

    def __enter__(self) -> AccountStream:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        handle, self._ws = self._ws, None
        self._pending.clear()
        if handle is not None:
            handle.close()

    def _open(self, urgent: bool) -> None:
        t = self.info.target
        if (
            t.account_mode == "unified"
            and unified.other_dexes(self.info.read("perpDexs", urgent=urgent))
            != t.other_dexes
        ):
            raise Conflict("dex_universe_changed")
        options: dict[str, Any] = dict(
            ssl=ssl.create_default_context(),
            compression=None,
            open_timeout=2.5,
            close_timeout=0.35,
            max_size=LIMIT,
        )
        if "proxy" in inspect.signature(connect).parameters:
            options["proxy"] = None
        self.info.budget.reserve_stream(1, 0, urgent)
        self._ws = connect("wss://" + HOSTS[t.network] + "/ws", **options)

    def _next(self, deadline: float) -> tuple[str, Json]:
        left = deadline - time.monotonic()
        if left <= 0:
            raise Conflict("account_snapshot_timeout")
        data = self._ws.recv(timeout=left)
        wire = obj(decode(data.encode() if isinstance(data, str) else data))
        channel = wire.get("channel")
        if channel not in (
            "subscriptionResponse",
            "activeAssetData",
            "allDexsClearinghouseState",
            "openOrders",
            "spotState",
        ):
            raise Conflict("unrecognized_account_stream")
        return channel, obj(wire.get("data"))

    def _key(self, channel: str, data: Mapping[str, Any]) -> str:
        if data.get("user", "").lower() != self.info.target.owner:
            raise Conflict("stream_owner_changed")
        sub = {"type": channel, "user": self.info.target.owner}
        if channel == "activeAssetData":
            sub["coin"] = data.get("coin")
        if channel == "openOrders":
            sub["dex"] = data.get("dex")
        return encode(sub)

    def _ack(self, data: Json, method: str, left: set[str]) -> None:
        sub = dict(obj(data.get("subscription")))
        if sub.get("type") == "spotState" and sub.get("ignorePortfolioMargin") is False:
            del sub["ignorePortfolioMargin"]
        key = encode(sub)
        if (
            set(data) != {"method", "subscription"}
            or data["method"] != method
            or key not in left
        ):
            raise Conflict("unexpected_account_subscription")
        left.remove(key)

    def prepare(self, urgent: bool) -> None:
        """The TLS handshake and drain must precede the timed observation."""
        with self._lock:
            try:
                if self._ws is None:
                    self._open(urgent)
                until = time.monotonic() + 1.6
                while self._pending:
                    kind, data = self._next(until)
                    if kind == "subscriptionResponse":
                        self._ack(data, "unsubscribe", self._pending)
                    elif self._key(kind, data) not in self._pending:
                        raise Conflict("snapshot_boundary_changed")
            except Exception as e:
                self.close()
                if isinstance(e, Conflict):
                    raise
                raise Conflict("account_stream_unavailable") from None

    def capture(self, urgent: bool, age: int) -> Observation:
        with self._lock:
            if self._ws is None or self._pending:
                raise Conflict("account_stream_not_ready")
            try:
                # Pay for both subscribe and unsubscribe before the first message.
                self.info.budget.reserve_stream(0, len(self.subs) * 2, urgent)
                until = time.monotonic() + min(1000, age) / 1000
                for sub in self.subs.values():
                    self._ws.send(encode({"method": "subscribe", "subscription": sub}))
                acks = set(self.subs)
                current: dict[str, Json] = {}
                while acks or current.keys() != self.subs.keys():
                    kind, data = self._next(until)
                    if kind == "subscriptionResponse":
                        self._ack(data, "subscribe", acks)
                        continue
                    key = self._key(kind, data)
                    if key not in self.subs or key in acks:
                        raise Conflict("unexpected_account_snapshot")
                    if key in current and current[key] != data:
                        raise Conflict("account_snapshot_changed")
                    current[key] = data
                self._pending = set(self.subs)
                for sub in self.subs.values():
                    self._ws.send(
                        encode({"method": "unsubscribe", "subscription": sub})
                    )
                active = {}
                outside = {}
                states = {}
                funds = {}
                for key, row in current.items():
                    sub = self.subs[key]
                    if sub["type"] == "activeAssetData":
                        active[sub["coin"]] = row
                    elif sub["type"] == "openOrders":
                        if rows(row.get("orders")):
                            raise Conflict("foreign_venue_order")
                        outside[sub["dex"]] = row
                    elif sub["type"] == "spotState":
                        funds = obj(row.get("spotState"))
                    else:
                        states = row
                return Observation(active, states, outside, funds)
            except Exception as e:
                self.close()
                if isinstance(e, Conflict):
                    raise
                raise Conflict("account_snapshot_failed") from None
