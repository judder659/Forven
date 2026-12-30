"""Independent fresh mark snapshots between slower native context updates."""

from __future__ import annotations

import base64
import zlib
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from forven.exchange.pool_live.transport import (
    Budget,
    LIMIT,
    decode,
    number,
    obj,
    integer,
    identifier,
    rows,
    Json,
)
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import encode

TOPIC = {"type": "fastAssetCtxs"}


def _unpack(payload: Any) -> Json:
    """Bound both the wire data and decoded JSON, including trailing bytes."""
    if not isinstance(payload, str) or not 0 < len(payload) <= LIMIT:
        raise Conflict("invalid_mark_snapshot")
    try:
        packed = base64.b64decode(payload, validate=True)
        stream = zlib.decompressobj(-15)
        text = stream.decompress(packed, LIMIT + 1)
    except (ValueError, zlib.error):
        raise Conflict("invalid_mark_snapshot") from None
    if (
        len(text) > LIMIT
        or not stream.eof
        or stream.unconsumed_tail
        or stream.unused_data
    ):
        raise Conflict("invalid_mark_snapshot")
    return obj(decode(text))


def marks(payload: Any, assets: tuple[str, ...]) -> dict[str, Decimal]:
    """Accept only a complete first snapshot."""
    data = _unpack(payload)
    return {k: number(obj(data.get(k)).get("markPx"), positive=True) for k in assets}


@dataclass
class Refresh:
    """One request at a time. Both acknowledgements delimit a unique snapshot."""

    state: str = "idle"
    started: int = 0

    def pump(
        self, client: Any, budget: Budget, now: int, oldest: int, age: int
    ) -> None:
        if self.state != "idle" and not 0 <= now - self.started <= 2 * age:
            raise Conflict("mark_boundary_timed_out")
        if self.state == "received":
            self.state = "closing"
            client.send(encode({"method": "unsubscribe", "subscription": TOPIC}))
        elif (
            self.state == "idle"
            and now - oldest >= age * 2 // 5
            and now - self.started >= max(300, age * 2 // 5)
        ):
            budget.reserve_stream(0, 2, True)
            self.state = "opening"
            self.started = now
            client.send(encode({"method": "subscribe", "subscription": TOPIC}))

    def ack(self, value: dict[str, Any]) -> bool:
        if value.get("subscription") != TOPIC:
            return False
        if set(value) != {"subscription", "method"}:
            raise Conflict("invalid_mark_boundary")
        if self.state == "opening" and value["method"] == "subscribe":
            self.state = "snapshot"
        elif self.state == "closing" and value["method"] == "unsubscribe":
            self.state = "idle"
        else:
            raise Conflict("invalid_mark_boundary")
        return True

    def read(
        self, payload: Any, assets: tuple[str, ...], now: int, age: int
    ) -> dict[str, Decimal]:
        if self.started and self.state in ("closing", "received", "idle", "opening"):
            # The venue can queue a last diff past the unsubscribe ACK, even
            # while our next request is in flight. It has no authority to
            # advance a clock or price. Only accept a new post-ACK snapshot.
            return {}
        if self.state != "snapshot" or not 0 <= now - self.started <= age:
            raise Conflict("invalid_mark_boundary")
        value = marks(payload, assets)
        self.state = "received"
        return value


Levels = tuple[tuple[Decimal, Decimal], ...]


@dataclass(frozen=True)
class Depth:
    """Public two-sided book for feed health. Send decisions still require direct reads."""

    at: int
    bids: Levels
    asks: Levels


def _levels(
    old: Levels, updates: Any, removed: Any, *, bid: bool, first: bool
) -> Levels:
    indices = [integer(n) for n in rows(removed)]
    if len(set(indices)) != len(indices) or any(n >= len(old) for n in indices):
        raise Conflict("depth_removal_unknown")
    levels = {px: sz for idx, (px, sz) in enumerate(old) if idx not in indices}
    added = {}
    for value in rows(updates):
        item = obj(value)
        price = number(item.get("px" if first else "p"), positive=True)
        amount = number(item.get("sz" if first else "s"), positive=True)
        if price in added:
            raise Conflict("duplicate_depth_price")
        added[price] = amount
    levels.update(added)
    result = tuple(sorted(levels.items(), reverse=bid))
    if not 0 < len(result) <= 20 or first and tuple(added.items()) != result:
        raise Conflict("invalid_depth_order")
    return result


def depth(
    payload: Json, assets: tuple[str, ...], books: dict[str, Depth], now: int
) -> None:
    """Apply a complete top-20 snapshot or atomic index removals and price updates."""
    if len(payload) != 1 or not set(payload) <= {"s", "u", "c"}:
        raise Conflict("unknown_depth_event")
    key = next(iter(payload))
    value = _unpack(payload[key]) if key == "c" else obj(payload[key])
    first = key == "s"
    coin = identifier(value.get("coin" if first else "c"))
    stamp = integer(value.get("time" if first else "t"))
    prev = books.get(coin)
    if (
        coin not in assets
        or first != (prev is None)
        or not -250 <= now - stamp <= 3000
        or prev
        and stamp < prev.at
    ):
        raise Conflict("depth_sequence_missing")
    updates = rows(value.get("levels" if first else "l"))
    removed = [[], []] if first else rows(value.get("r"))
    if len(updates) != 2 or len(removed) != 2:
        raise Conflict("invalid_depth_change")
    bids = _levels(
        prev.bids if prev else (), updates[0], removed[0], bid=True, first=first
    )
    asks = _levels(
        prev.asks if prev else (), updates[1], removed[1], bid=False, first=first
    )
    if bids[0][0] >= asks[0][0]:
        raise Conflict("crossed_book")
    books[coin] = Depth(stamp, bids, asks)
