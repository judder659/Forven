"""Read-only venue events. Order messages wake reconciliation, they never settle orders.

Market marks are kept in receive order, including brief crossings. A fresh
account cut following subscription is mandatory for each new connection.
"""

from __future__ import annotations

import inspect
import ssl
import threading
from collections import deque
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, TYPE_CHECKING

from websockets.sync.client import connect

from forven.exchange.pool_live import coverage, ticker
from forven.exchange.pool_live.custody import write
from forven.exchange.pool_live.transport import (
    HOSTS,
    LIMIT,
    Budget,
    Target,
    Clock,
    utc_ms,
    decode,
    integer,
    number,
    obj,
    rows,
    identifier,
)
from forven.portfolio import pool_watch, ownership
from forven.portfolio import pool_ledger as ledger
from forven.portfolio import pool_protection as protection
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import encode

if TYPE_CHECKING:
    from forven.exchange.pool_live.session import Session

USER_EVENTS = ("userFills", "userFundings", "userNonFundingLedgerUpdates")
SUBS = (*USER_EVENTS, "orderUpdates", "webData3")
MAX_BUFFER = 512


@dataclass(frozen=True)
class Tick:
    asset: str
    price: Decimal
    at: int


def _acknowledged(data: Any) -> str:
    """Match exact subscriptions, accepting only venue-expanded default fields."""
    original = obj(data)
    sub = dict(obj(original.get("subscription")))
    kind = sub.get("type")
    if kind == "userFills" and sub.get("aggregateByTime") is False:
        del sub["aggregateByTime"]
    if kind == "l2":
        for field in ("s", "m"):
            if field in sub and sub[field] is None:
                del sub[field]
    if kind == "l2Book":
        for field in ("nSigFigs", "mantissa"):
            if field in sub and sub[field] is None:
                del sub[field]
        if sub.get("fast") is False:
            del sub["fast"]
    return encode({**original, "subscription": sub})


class Stream:
    def __init__(
        self,
        target: Target,
        assets: tuple[str, ...],
        age: int,
        clock: Clock = utc_ms,
        *,
        budget: Budget | None = None,
    ) -> None:
        if not assets or len(set(assets)) != len(assets) or not 0 < age <= 1000:
            raise Conflict("invalid_stream_scope")
        self.target = target
        self.budget = budget
        self.clock = clock
        self.age = age
        self.assets = assets
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.messages = tuple(
            {"method": "subscribe", "subscription": s}
            for s in [
                *({"type": kind, "user": target.owner} for kind in SUBS),
                *({"type": "l2", "c": asset} for asset in assets),
                *(
                    {"type": kind, "coin": asset}
                    for asset in assets
                    for kind in ("activeAssetCtx", "l2Book", "bbo")
                ),
            ]
        )
        self.expected = {encode(x) for x in self.messages}
        self._buffer: deque[Tick] = deque()
        self._acks: set[str] = set()
        self._books: dict[str, int] = {}
        self._best: dict[str, int] = {}
        self._depth: dict[str, ticker.Depth] = {}
        self._confirmed: dict[str, int] = {}
        self._refresh = ticker.Refresh()
        self._marks: dict[str, Tick] = {}
        self._snapshot = False
        self._server = 0
        self._last = 0
        self._revision = 0
        self._clean = -1
        self._gaps = 0
        self._live = False
        self._reason = "connecting"
        self._thread: threading.Thread | None = None

    def _dirty(self) -> None:
        self._revision += 1
        self.wake.set()

    def disconnect(self, reason: str = "stream_disconnected") -> None:
        with self.lock:
            if self._live:
                self._gaps += 1
            self._live = False
            self._reason = reason
            self._snapshot = False
            self._server = 0
            self._books.clear()
            self._best.clear()
            self._depth.clear()
            self._confirmed.clear()
            self._refresh = ticker.Refresh()
            self._marks.clear()
            self._acks.clear()
            # Pending crossings from the previous session are still actionable.
            self._dirty()

    def received(self, raw: bytes | str) -> None:
        with self.lock:
            try:
                now = self.clock()
                # Evaluate the old timestamps first. A fresh update must not hide
                # a gap that occurred while the event loop was waiting on HTTP.
                if self._live:
                    self.ready(now)
                self._parse(
                    obj(decode(raw.encode() if isinstance(raw, str) else raw)), now
                )
            except Exception:
                self.disconnect("invalid_stream_message")
                raise

    def _parse(self, m: dict[str, Any], now: int) -> None:
        if now < self._last:
            raise Conflict("clock_regression")
        self._last = now
        kind = identifier(m.get("channel"))
        data = m.get("data")
        if kind == "pong":
            return
        if kind == "fastAssetCtxs":
            prices = self._refresh.read(data, self.assets, now, self.age)
            for asset, px in prices.items():
                self._tick(asset, px, now, self._refresh.started)
            return
        if kind == "subscriptionResponse":
            if self._refresh.ack(obj(data)):
                return
            name = _acknowledged(data)
            if name not in self.expected or name in self._acks:
                raise Conflict("wrong_subscription")
            self._acks.add(name)
            self.wake.set()
            return
        if kind == "orderUpdates":
            if rows(data):
                self._dirty()
            return
        d = obj(data)
        if kind == "l2":
            ticker.depth(d, self.assets, self._depth, now)
            return
        if kind in SUBS:
            state = obj(d.get("userState")) if kind == "webData3" else d
            if str(state.get("user")).lower() != self.target.owner:
                raise Conflict("stream_owner_changed")
            if kind == "webData3":
                at = integer(state.get("serverTime"))
                if (
                    at < self._server
                    or not -250 <= now - at <= 3000
                    or state.get("isVault") is not False
                    or state.get("dexAbstractionEnabled", False) is not False
                    or state.get("abstraction", "disabled") != self.target.abstraction
                    or self.target.account_mode == "unified"
                    and len(rows(d.get("perpDexStates")))
                    != len(self.target.other_dexes) + 1
                ):
                    raise Conflict("stream_identity_changed")
                self._server = at
                return
            snap = d.get("isSnapshot", False)
            if type(snap) is not bool:
                raise Conflict("snapshot_invalid")
            if kind == "userFills":
                rows(d.get("fills"))
                if snap:
                    if self._snapshot:
                        raise Conflict("stream_restarted")
                    self._snapshot = True
                elif not self._snapshot:
                    raise Conflict("missing_fill_snapshot")
            self._dirty()
            return
        asset = identifier(d.get("coin"))
        if asset not in self.assets:
            raise Conflict("foreign_market")
        if kind == "bbo":
            at = integer(d.get("time"))
            levels = rows(d.get("bbo"))
            if (
                len(levels) != 2
                or at < self._best.get(asset, 0)
                or not -250 <= now - at <= 3000
            ):
                raise Conflict("stream_book_gap")
            bid, ask = (number(obj(x).get("px"), positive=True) for x in levels)
            if bid >= ask or any(
                not number(x.get("sz"), positive=True) for x in levels
            ):
                raise Conflict("stream_book_gap")
            self._best[asset] = at
        elif kind == "l2Book":
            at = integer(d.get("time"))
            # Validate full snapshots as strictly as the incremental book.
            # Each channel has its own timeline and snapshot baseline.
            ticker.depth({"s": d}, self.assets, {}, now)
            if at < self._books.get(asset, 0):
                raise Conflict("stream_book_gap")
            self._books[asset] = at
        elif kind == "activeAssetCtx":
            ctx = obj(d.get("ctx"))
            number(ctx.get("oraclePx"), positive=True)
            price = number(ctx.get("markPx"), positive=True)
            self._tick(asset, price, now, now)
        else:
            raise Conflict("unrecognized_subscription")

    def _tick(self, asset: str, price: Decimal, now: int, start: int) -> None:
        if len(self._buffer) >= MAX_BUFFER:
            raise Conflict("mark_buffer_overrun")
        tick = Tick(asset, price, now)
        self._buffer.append(tick)
        # Preserve every crossing. A later primary update takes precedence
        # over a refresh already in flight. Charge its full round-trip age.
        if start >= self._confirmed.get(asset, 0):
            self._marks[asset] = tick
            self._confirmed[asset] = start
        self.wake.set()

    def _supplement(self, client: Any) -> None:
        if not self.budget:
            return
        with self.lock:
            if len(self._marks) != len(self.assets) or self._acks != self.expected:
                return
            self._refresh.pump(
                client,
                self.budget,
                self.clock(),
                min(self._confirmed.values()),
                self.age,
            )

    def ready(self, now: int) -> bool:
        with self.lock:
            # A caller can take its timestamp immediately before the receive
            # thread advances the feed. Check against the locked clock before
            # recording a gap or treating the new tick as a future event.
            if now < self._last:
                now = self.clock()
            ok = bool(
                self._server
                and self._snapshot
                and self.expected == self._acks
                and self._last <= now
                and all(
                    a in self._marks
                    and 0 <= now - self._confirmed[a] <= self.age
                    and (a in self._books or a in self._best or a in self._depth)
                    and -250
                    <= now
                    - max(
                        self._books.get(a, 0),
                        self._best.get(a, 0),
                        self._depth[a].at if a in self._depth else 0,
                    )
                    <= self.age
                    for a in self.assets
                )
            )
            if self._live and not ok:
                self._gaps += 1
                self._dirty()
                self._reason = "stream_stale"
            self._live = ok
            if ok:
                self._reason = ""
            return ok

    def status(self, now: int) -> dict[str, Any]:
        with self.lock:
            live = self.ready(now)
            return {
                "current": live,
                "reconciled": live and self._clean == self._revision,
                "revision": self._revision,
                "gaps": self._gaps,
                "reason": self._reason or None,
                "last_ms": self._last,
                "mark_ms": min(self._confirmed.values(), default=None),
            }

    def reconciled(self, revision: int, now: int) -> bool:
        """Only acknowledge an event if the matching account read began after it."""
        with self.lock:
            if revision != self._revision or not self.ready(now):
                return False
            self._clean = revision
            return True

    def permit(self, s: Session) -> bool:
        """An arriving crossing or account change also vetoes the final send check."""
        now = s.clock()
        with self.lock:
            if not self.ready(now) or self._clean != self._revision:
                return False
            pending = tuple(self._buffer)
            latest = dict(self._marks)
        opening = coverage.pending_entries(s)
        for _, _, spec in opening:
            if any(
                t.asset == spec.asset and protection.triggered(spec, t.price)
                for t in (*pending, *latest.values())
            ):
                return False
        if not pending:
            return True
        book = ledger.legs(s.c, s.p.account)
        marks = {k: t.price for k, t in latest.items()}
        return not any(
            protection.virtual_triggers(book, {**marks, t.asset: t.price})
            for t in pending
        )

    def drain(self, s: Session, *, publish: bool = True) -> bool:
        """Remove the consumed prefix only after durable trigger and heartbeat writes."""
        now = s.clock()
        with self.lock:
            self.wake.clear()
            pending = tuple(self._buffer)
            if not pending:
                return False
            ok = self.ready(now)
            marks = {k: x.price for k, x in self._marks.items()}
            oldest = min(self._confirmed.values(), default=now)
        with write(s.c):
            owner = ownership.authorize(s.c, s.writer, now)
            opening = coverage.pending_entries(s)
            for t in pending:
                # Evaluate every tick even if the price has since recovered.
                coverage.observe_mark(s, t.asset, t.price, t.at, now, opening)
            last = s.c.execute(
                "SELECT at_ms,as_of_ms FROM pool_heartbeat WHERE account=?",
                (s.p.account,),
            ).fetchone()
            if publish and marks and (not last or now > last[0] and oldest >= last[1]):
                pool_watch.publish(
                    s.c,
                    s.writer,
                    pool_watch.Pulse(
                        at_ms=now, as_of_ms=oldest, prices=marks, feed_ok=ok
                    ),
                )
            due = (
                ownership.authorize(s.c, s.writer, now)["generation"]
                != owner["generation"]
            )
        with self.lock:
            for _ in pending:
                self._buffer.popleft()
        return due

    def _loop(self) -> None:
        options: dict[str, Any] = dict(
            ssl=ssl.create_default_context(),
            compression=None,
            open_timeout=3,
            close_timeout=1,
            max_size=LIMIT,
        )
        if "proxy" in inspect.signature(connect).parameters:
            options["proxy"] = None
        url = "wss://" + HOSTS[self.target.network] + "/ws"
        delay = 1
        while not self.stop.is_set():
            try:
                if self.budget:
                    self.budget.reserve_stream(1, len(self.messages), True)
                with connect(url, **options) as client:
                    for msg in self.messages:
                        client.send(encode(msg))
                    last = self.clock()
                    while not self.stop.is_set():
                        self._supplement(client)
                        try:
                            raw = client.recv(timeout=0.08 if self.budget else 0.3)
                        except TimeoutError:
                            if self.clock() - last > 4000:
                                raise Conflict("stream_silent")
                            continue
                        self.received(raw)
                        last = self.clock()
                        if self.ready(last):
                            delay = 1
            except Exception:
                self.disconnect()
                if self.stop.wait(delay):
                    break
                delay = min(15, delay * 2)

    def __enter__(self) -> Stream:
        self._thread = threading.Thread(
            target=self._loop, name="hl-monitor", daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def heartbeat(self, s: Session) -> None:
        now = s.clock()
        with self.lock:
            ok = self.ready(now)
            prices = {k: x.price for k, x in self._marks.items()}
            oldest = min(self._confirmed.values(), default=now)
        if not prices:
            return
        row = s.c.execute(
            "SELECT at_ms,as_of_ms FROM pool_heartbeat WHERE account=?", (s.p.account,)
        ).fetchone()
        if row and (row[0] >= now or row[1] >= oldest):
            return
        with write(s.c):
            pool_watch.publish(
                s.c,
                s.writer,
                pool_watch.Pulse(at_ms=now, as_of_ms=oldest, prices=prices, feed_ok=ok),
            )
