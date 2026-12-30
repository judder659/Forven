"""Bounded, typed information requests. No wallet key or exchange actions here."""

from __future__ import annotations

import json
from pathlib import Path
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from decimal import Decimal
from typing import Annotated, Any, Literal

import httpx
from pydantic import Field, model_validator

from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Frozen, Scope, Millis, encode, identity
from forven.portfolio.ownership import Account
from forven.portfolio.sizing import decimal

Network = Literal["mainnet", "testnet"]
Address = Annotated[str, Field(pattern=r"^0x[0-9a-f]{40}$")]
Clock = Callable[[], int]
Json = dict[str, Any]
HOSTS = {"mainnet": "api.hyperliquid.xyz", "testnet": "api.hyperliquid-testnet.xyz"}
LIMIT = 4_194_304
HISTORY = {"userFillsByTime", "userFunding", "userNonFundingLedgerUpdates"}
WEIGHTS = {
    "l2Book": 2,
    "clearinghouseState": 2,
    "orderStatus": 2,
    "userRole": 60,
    "activeAssetData": 20,
    "frontendOpenOrders": 20,
    "metaAndAssetCtxs": 20,
    "userAbstraction": 20,
    "spotClearinghouseState": 2,
    "perpDexs": 20,
    "userFees": 20,
    "userRateLimit": 20,
    **dict.fromkeys(HISTORY, 20),
}


def utc_ms() -> int:
    return time.time_ns() // 1_000_000


class Target(Frozen):
    """The public address never reaches the UI or the execution journal."""

    network: Network
    owner: Address
    agent: Address
    account_mode: Literal["standard", "unified"] = "standard"
    other_dexes: tuple[str, ...] = ()

    @model_validator(mode="after")
    def dedicated(self) -> Target:
        if self.owner == self.agent or 0 in (int(self.agent, 16), int(self.owner, 16)):
            raise ValueError("dedicated_agent_required")
        if (
            (self.account_mode == "unified") != bool(self.other_dexes)
            or tuple(sorted(set(self.other_dexes))) != self.other_dexes
            or any(
                not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", k) for k in self.other_dexes
            )
        ):
            raise ValueError("invalid_collateral_scope")
        return self

    @property
    def abstraction(self) -> str:
        return "unifiedAccount" if self.account_mode == "unified" else "disabled"

    @property
    def account(self) -> Account:
        alias = identity("hl-owner-v1", self.network, self.owner)[:32]
        return Account(network=self.network, owner=alias)

    @property
    def scope(self) -> Scope:
        return Scope(
            network=self.network, wallet=self.account.owner, book="main", profile="pool"
        )

    @property
    def signer(self) -> str:
        return identity("hl-agent-v1", self.account.key, self.agent)


def obj(value: Any) -> Json:
    if not isinstance(value, dict) or not value:
        raise Conflict("object_required")
    return value


def rows(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise Conflict("array_required")
    return value


def number(value: Any, *, positive: bool = False, unsigned: bool = False) -> Decimal:
    if not isinstance(value, str) or not re.fullmatch(
        r"-?[0-9]{1,24}(?:\.[0-9]{1,24})?", value.strip()
    ):
        raise Conflict("wire_decimal_required")
    result = decimal(value.strip())
    if positive and result <= 0 or unsigned and result < 0:
        raise Conflict("wire_decimal_invalid")
    return result


def integer(value: Any, *, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value < 2**64:
        raise Conflict("wire_integer_invalid")
    return value


def identifier(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9_:+./@-]{1,160}", value
    ):
        raise Conflict("identifier_required")
    return value


def _pairs(pairs: list[tuple[str, Any]]) -> Json:
    result: Json = {}
    for k, v in pairs:
        if k in result:
            raise Conflict("duplicate_json_key")
        result[k] = v
    return result


def _reject(value: str) -> None:
    raise Conflict("invalid_json_number")


def decode(raw: bytes) -> Any:
    if not raw or len(raw) > LIMIT:
        raise Conflict("invalid_json_size")
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_pairs,
            parse_constant=_reject,
            parse_float=Decimal,
        )
    except (ValueError, RecursionError, UnicodeError):
        raise Conflict("invalid_json") from None


class Window(Frozen):
    last_ms: Millis = 0
    until_ms: Millis = 0
    used: tuple[tuple[Millis, Millis], ...] = ()
    snapshots: tuple[tuple[Millis, Millis, Millis], ...] = ()

    @model_validator(mode="after")
    def valid(self) -> Window:
        if (
            any(
                not 0 < cost <= 1175 or not start <= at <= self.last_ms
                for start, (at, cost) in zip((0, *(t for t, _ in self.used)), self.used)
            )
            or any(
                not 0 <= start <= at <= self.last_ms
                or not 0 <= opens <= 1
                or not 0 <= count <= 1800
                or not opens + count
                for start, (at, opens, count) in zip(
                    (0, *(t for t, _, _ in self.snapshots)), self.snapshots
                )
            )
            or self.until_ms > self.last_ms + 60000
        ):
            raise Conflict("invalid_budget_history")
        return self


class Budget:
    """Sliding weighted minute. Retain room for orders and protection. One dedicated IP."""

    def __init__(
        self,
        clock: Clock = utc_ms,
        *,
        history: Window | None = None,
        persist: Callable[[Window], None] | None = None,
    ) -> None:
        self.clock = clock
        state = history or Window()
        self._items: deque[tuple[int, int]] = deque(state.used)
        self._sockets: deque[tuple[int, int, int]] = deque(state.snapshots)
        self._lock = threading.Lock()
        self._last = state.last_ms
        self._until = state.until_ms
        self._persist = persist

    @classmethod
    def reopen(cls, anchor: Path, clock: Clock = utc_ms) -> Budget:
        # The signer already holds an exclusive directory lease. Keep the
        # rolling charges with the non-restored fence, including after a crash.
        from forven.exchange.pool_live import custody

        custody.directory(anchor)
        path = anchor / "requests.json"
        raw = custody.read_file(path, secret=True)
        state = Window.model_validate(decode(raw))
        if encode(state).encode() != raw and (
            state.snapshots
            or encode(state.model_dump(exclude={"snapshots"})).encode() != raw
        ):
            raise Conflict("invalid_budget_history")
        return cls(
            clock, history=state, persist=lambda value: custody.publish(path, value)
        )

    def _save(self) -> None:
        if self._persist:
            self._persist(
                Window(
                    last_ms=self._last,
                    until_ms=self._until,
                    used=tuple(self._items),
                    snapshots=tuple(self._sockets),
                )
            )

    def reserve_stream(self, opens: int, messages: int, urgent: bool) -> None:
        """Persist charges before the account stream is opened or written."""
        if (
            type(opens) is not int
            or opens not in (0, 1)
            or type(messages) is not int
            or messages < 0
            or not opens + messages
        ):
            raise Conflict("invalid_stream_cost")
        with self._lock:
            at = self.clock()
            if at < max(self._last, self._until):
                raise Conflict("venue_budget_exhausted")
            while self._sockets and self._sockets[0][0] <= at - 60000:
                self._sockets.popleft()
            if sum(o for _, o, _ in self._sockets) + opens > (
                24 if urgent else 16
            ) or sum(n for _, _, n in self._sockets) + messages > (
                1800 if urgent else 1100
            ):
                raise Conflict("stream_budget_exhausted")
            self._last = at
            self._sockets.append((at, opens, messages))
            self._save()

    def backoff(self) -> None:
        with self._lock:
            self._last = max(self._last, self.clock())
            self._until = max(self._until, self._last + 60_000)
            self._save()

    def room(self) -> int:
        with self._lock:
            at = self.clock()
            if at < max(self._last, self._until):
                return 0
            return max(0, 1175 - sum(w for t, w in self._items if t > at - 60_000))

    def take(
        self, weight: int, urgent: bool = False, *, incurred: bool = False
    ) -> None:
        if type(weight) is not int or not 0 < weight <= 1175:
            raise Conflict("invalid_request_weight")
        with self._lock:
            at = self.clock()
            if at < self._last:
                raise Conflict("clock_regression")
            self._last = at
            while self._items and self._items[0][0] <= at - 60_000:
                self._items.popleft()
            if at < self._until or sum(c for _, c in self._items) + weight > (
                1175 if urgent else 800
            ):
                # History queries have a variable response charge that has
                # already been incurred when the row count becomes known.
                if incurred:
                    self._items.append((at, weight))
                    self._save()
                raise Conflict("venue_budget_exhausted")
            self._items.append((at, weight))
            self._save()


def tls_client() -> httpx.Client:
    return httpx.Client(
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(1.6, connect=1.1),
        limits=httpx.Limits(
            max_connections=24, max_keepalive_connections=24, keepalive_expiry=25
        ),
        headers={"Accept-Encoding": "identity"},
    )


def response(reply: httpx.Response, budget: Budget) -> Any:
    if reply.status_code == 429:
        budget.backoff()
    if (
        reply.status_code != 200
        or reply.headers.get("content-type", "").split(";")[0].lower()
        != "application/json"
    ):
        raise Conflict("unverified_hl_response")
    buf = bytearray()
    for chunk in reply.iter_bytes():
        if len(buf) + len(chunk) > LIMIT:
            raise Conflict("hl_response_limit")
        buf.extend(chunk)
    return decode(bytes(buf))


class Info:
    def __init__(self, target: Target, client: httpx.Client, budget: Budget) -> None:
        self.target = target
        self.client = client
        self.budget = budget

    def read(self, kind: str, *, urgent: bool = False, **fields: Any) -> Any:
        if (
            kind not in WEIGHTS
            or "type" in fields
            or "user" in fields
            and kind != "userRole"
        ):
            raise Conflict("unsupported_info_query")
        body = {"type": kind, **fields}
        if kind not in ("metaAndAssetCtxs", "l2Book", "perpDexs"):
            body.setdefault("user", self.target.owner)
            if body["user"] not in (self.target.owner, self.target.agent):
                raise Conflict("foreign_query")
        self.budget.take(WEIGHTS[kind], urgent)
        try:
            with self.client.stream(
                "POST", "https://" + HOSTS[self.target.network] + "/info", json=body
            ) as reply:
                value = response(reply, self.budget)
        except (httpx.HTTPError, OSError):
            raise Conflict("venue_read_unavailable") from None
        if kind in HISTORY and rows(value):
            self.budget.take((len(value) + 19) // 20, urgent, incurred=True)
        return value

    def roles(self) -> None:
        owner = obj(self.read("userRole"))
        agent = obj(self.read("userRole", user=self.target.agent))
        if (
            owner.get("role") != "user"
            or agent.get("role") != "agent"
            or str(obj(agent.get("data")).get("user")).lower() != self.target.owner
        ):
            raise Conflict("wrong_agent_or_owner")

    def history(
        self, kind: str, start: int, end: int, *, urgent: bool = False
    ) -> list[Json]:
        """Bisect saturated windows including equal timestamps. Never skip the final millisecond."""
        if kind not in HISTORY or not 0 <= start <= end:
            raise Conflict("invalid_history_range")
        pending = [(start, end)]
        result: list[Json] = []
        count = 0
        while pending:
            count += 1
            if count > 32:
                raise Conflict("history_too_dense")
            left, right = pending.pop()
            fields: Json = {"startTime": left, "endTime": right}
            if kind == "userFillsByTime":
                fields["aggregateByTime"] = False
            page = rows(self.read(kind, urgent=urgent, **fields))
            if any(not left <= integer(obj(row).get("time")) <= right for row in page):
                raise Conflict("history_out_of_range")
            if len(page) >= 500:
                if left == right:
                    raise Conflict("history_truncated")
                mid = (left + right) // 2
                pending.extend(((mid + 1, right), (left, mid)))
                continue
            result.extend(page)
        if len(result) >= 10_000:
            raise Conflict("history_truncated")
        return sorted(result, key=lambda row: row["time"])
