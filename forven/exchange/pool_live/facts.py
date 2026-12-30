"""Strict native perp inventory. Keep owner addresses, agent details and raw responses private."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from pydantic import StrictBool

from forven.exchange.pool_live import unified
from forven.exchange.pool_live.transport import (
    Json,
    Target,
    identifier,
    integer,
    number,
    obj,
    rows,
)
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import (
    Amount,
    Frozen,
    Key,
    Market,
    Millis,
    Number,
    Positive,
    Quote,
    identity,
)
from forven.portfolio.pool_models import Collateral, Limits, Route
from forven.portfolio.pool_protection import Stop
from forven.portfolio.pool_risk import price_grid
from forven.portfolio.sizing import ONE, ZERO

MICRO = Decimal("0.000001")
Side = Literal["buy", "sell"]


class Instrument(Frozen):
    asset: Key
    index: Millis
    decimals: Millis
    maximum: Positive
    tiers: tuple[tuple[Amount, Positive], ...]
    revision: Key

    def check(self, route: Route) -> None:
        leverage = min(lev for lower, lev in self.tiers if lower <= route.max_notional)
        if (
            route.revision != self.revision
            or route.asset != self.asset
            or route.size_decimals != self.decimals
            or not route.margin_supported
            or route.max_leverage > min(self.maximum, leverage)
            or route.maintenance * 2 * leverage < 1
            or not route.recovery_verified
            or not route.protection_verified
            or not route.partial_recovery
        ):
            raise Conflict("uncertified_market")


def instrument(meta: Json, asset: str) -> Instrument:
    universe = rows(meta.get("universe"))
    choices = [
        (k, obj(v)) for k, v in enumerate(universe) if obj(v).get("name") == asset
    ]
    if len(choices) != 1 or ":" in asset or "/" in asset or asset.startswith("@"):
        raise Conflict("unsupported_asset")
    index, row = choices[0]
    decimals = integer(row.get("szDecimals"))
    maximum = integer(row.get("maxLeverage"), minimum=1)
    if (
        decimals > 6
        or row.get("onlyIsolated", False) is not False
        or row.get("isDelisted", False) is not False
        or row.get("marginMode") not in (None, "normal")
        or row.get("growthMode") not in (None, "disabled")
        or meta.get("collateralToken", 0) != 0
    ):
        raise Conflict("native_cross_only")
    table = integer(row.get("marginTableId", maximum))
    options = [
        obj(t[1])
        for t in rows(meta.get("marginTables"))
        if len(rows(t)) == 2 and integer(t[0]) == table
    ]
    if not options and table == maximum and maximum < 50:
        # Native single-tier tables may be implicit, with ID = max leverage.
        tiers = ((ZERO, Decimal(maximum)),)
    elif len(options) == 1:
        tiers = tuple(
            (
                number(obj(t).get("lowerBound"), unsigned=True),
                Decimal(integer(t.get("maxLeverage"), minimum=1)),
            )
            for t in rows(options[0].get("marginTiers"))
        )
    else:
        raise Conflict("margin_table_unknown")
    if (
        not tiers
        or tiers[0][0] != 0
        or any(a >= b or c < d for (a, c), (b, d) in zip(tiers, tiers[1:]))
    ):
        raise Conflict("invalid_margin_tiers")
    return Instrument(
        asset=asset,
        index=index,
        decimals=decimals,
        maximum=maximum,
        tiers=tiers,
        revision=identity("hl-standard-perp-v1", index, row, tiers),
    )


class Capacity(Frozen):
    buy: Amount
    sell: Amount
    long_usd: Amount
    short_usd: Amount


class AccountView(Frozen):
    account: Key
    account_mode: Literal["standard", "unified"] = "standard"
    isolated: tuple[Key, ...] = ()
    collateral_id: Key | None = None
    at_ms: Millis
    started_ms: Millis
    venue_ms: Millis
    instruments: dict[Key, Instrument]
    markets: dict[Key, Market]
    capacity: dict[Key, Capacity]
    positions: dict[Key, Number]
    leverage: dict[Key, Positive]
    liquidation: dict[Key, Positive | None]
    collateral: Collateral
    orders: dict[Key, Stop]
    order_oids: dict[Key, Key]
    working: dict[Key, Key]
    taker_bps: Amount
    remaining: Millis

    @property
    def marks(self) -> dict[str, Decimal]:
        return {k: m.mark for k, m in self.markets.items()}

    @property
    def key(self) -> str:
        return identity("hl-observation-v1", self)


def cross(value: Any) -> int:
    record = obj(value)
    if record.get("type") != "cross":
        raise Conflict("cross_required")
    return integer(record.get("value"), minimum=1)


def leverage(target: Target, route: Route, value: Any) -> int:
    if not route.margin_supported:
        raise Conflict("unverified_margin_route")
    if route.cross:
        return cross(value)
    record = obj(value)
    if (
        target.account_mode != "unified"
        or record.get("type") != "isolated"
        or integer(record.get("value"), minimum=1) != 1
    ):
        raise Conflict("isolated_1x_required")
    number(record.get("rawUsd"))
    return 1


def side(value: Any) -> Side:
    if value == "A":
        return "sell"
    if value == "B":
        return "buy"
    raise Conflict("unknown_side")


def book_top(
    book: Json, market: Instrument, received: int, now: int, age: int
) -> Quote:
    at = integer(book.get("time"))
    sides = rows(book.get("levels"))
    if (
        book.get("coin") != market.asset
        or len(sides) != 2
        or not at <= received <= now
        or now - at > age
        or any(not rows(levels) for levels in sides)
    ):
        raise Conflict("invalid_book")
    top = []
    for levels in sides:
        item = obj(levels[0])
        px = number(item.get("px"), positive=True)
        sz = number(item.get("sz"), positive=True)
        if px != price_grid(px, market.decimals, up=False) or sz % ONE.scaleb(
            -market.decimals
        ):
            raise Conflict("off_grid_book")
        top.append((px, sz))
    if top[0][0] >= top[1][0]:
        raise Conflict("crossed_book")
    return Quote(
        at_ms=at,
        received_ms=received,
        bid=top[0][0],
        bid_units=top[0][1],
        ask=top[1][0],
        ask_units=top[1][1],
    )


def markets(
    target: Target,
    routes: tuple[Route, ...],
    limits: Limits,
    metadata: Any,
    active: dict[str, Json],
    books: dict[str, tuple[Json, int]],
    now: int,
    started: int,
    age: int,
    *,
    recovery: bool = False,
) -> tuple[dict[str, Instrument], dict[str, Market], dict[str, Capacity]]:
    if len(rows(metadata)) != 2 or not routes or not 0 <= now - started <= age <= 1000:
        raise Conflict("stale_account_cut")
    meta, ctx = obj(metadata[0]), rows(metadata[1])
    if len(ctx) != len(rows(meta.get("universe"))):
        raise Conflict("incomplete_contexts")
    instruments = {}
    result = {}
    capacity = {}
    for route in routes:
        coin = route.asset
        ref = instrument(meta, coin)
        ref.check(route)
        if coin in instruments or coin not in books or coin not in active:
            raise Conflict("missing_or_duplicate_market")
        quote = book_top(books[coin][0], ref, books[coin][1], now, age)
        data = obj(active[coin])
        mark = number(data.get("markPx"), positive=True)
        sz = rows(data.get("maxTradeSzs"))
        funds = rows(data.get("availableToTrade"))
        lev = leverage(target, route, data.get("leverage"))
        if (
            len(sz) != 2
            or len(funds) != 2
            or str(data.get("user")).lower() != target.owner
            or data.get("coin") != coin
            or lev > ref.maximum
            or not recovery
            and number(obj(ctx[ref.index]).get("markPx"), positive=True) != mark
        ):
            raise Conflict("inconsistent_active_asset")
        capacity[coin] = Capacity(
            buy=number(sz[0], unsigned=True),
            sell=number(sz[1], unsigned=True),
            long_usd=number(funds[0], unsigned=True),
            short_usd=number(funds[1], unsigned=True),
        )
        instruments[coin] = ref
        result[coin] = Market(
            asset=coin,
            mark=mark,
            step=ONE.scaleb(-ref.decimals),
            tick=ONE.scaleb(ref.decimals - 6),
            minimum_usd=10,
            revision=ref.revision,
            at_ms=started,
            upper_price=max(quote.ask, mark) * (1 + limits.max_ioc),
            coin_leverage=lev,
            quote=quote,
        )
    return instruments, result, capacity


def account(
    target: Target,
    raw: Json,
    markets: dict[str, Market],
    routes: tuple[Route, ...],
    now: int,
    age: int,
    *,
    scope: unified.Scope | None = None,
    active: dict[str, Json] | None = None,
) -> tuple[dict[str, Decimal], dict[str, Decimal | None], Collateral]:
    at = integer(raw.get("time"))
    if not 0 <= now - at <= age:
        raise Conflict("stale_clearinghouse")
    if (target.account_mode == "unified") != (scope is not None):
        raise Conflict("account_mode_changed")
    total = obj(raw.get("marginSummary"))
    summary = obj(raw.get("crossMarginSummary"))
    if scope is None and any(
        number(total.get(k)) != number(summary.get(k))
        for k in ("accountValue", "totalMarginUsed", "totalNtlPos", "totalRawUsd")
    ):
        raise Conflict("non_cross_balance")
    equity = (
        scope.funds.total
        if scope
        else number(summary.get("accountValue"), positive=True)
    )
    used = number(summary.get("totalMarginUsed"), unsigned=True)
    value = number(summary.get("totalNtlPos"), unsigned=True)
    maintenance = number(raw.get("crossMaintenanceMarginUsed"), unsigned=True)
    withdrawable = number(raw.get("withdrawable"), unsigned=True)
    positions = {}
    liquidations = {}
    charge = notional = locked = maximum_maintenance = isolated = ZERO
    limits = {r.asset: r for r in routes}
    if len(limits) != len(routes) or limits.keys() != markets.keys():
        raise Conflict("missing_or_duplicate_market")
    if scope and (not active or active.keys() != markets.keys()):
        raise Conflict("incomplete_unified_market")
    for asset, r in limits.items():
        if (
            active is not None
            and leverage(target, r, active[asset].get("leverage"))
            != markets[asset].coin_leverage
        ):
            raise Conflict("account_leverage_changed")
    for line in rows(raw.get("assetPositions")):
        item = obj(obj(line).get("position"))
        coin = identifier(item.get("coin"))
        if line.get("type") != "oneWay" or coin not in markets or coin in positions:
            raise Conflict("unexpected_position")
        m = markets[coin]
        signed = number(item.get("szi"))
        v = number(item.get("positionValue"), unsigned=True)
        margin = number(item.get("marginUsed"), unsigned=True)
        if (
            not signed
            or signed % m.step
            or leverage(target, limits[coin], item.get("leverage")) != m.coin_leverage
            or abs(abs(signed) * m.mark - v) > MICRO
            or limits[coin].cross
            and abs(v / m.coin_leverage - margin) > MICRO
        ):
            raise Conflict("position_not_reconciled")
        liq = (
            None
            if item.get("liquidationPx", "missing") is None
            else number(item.get("liquidationPx"), positive=True)
        )
        if liq is not None and (m.mark - liq) * signed <= 0:
            raise Conflict("unsafe_liquidation_price")
        if liq is None and signed < 0:
            raise Conflict("liquidation_unknown")
        positions[coin] = signed
        liquidations[coin] = liq
        notional += v
        charge += abs(signed) * m.mark / m.coin_leverage
        locked += margin
        if limits[coin].cross:
            maximum_maintenance += limits[coin].maintenance * v
        else:
            cash = number(obj(item.get("leverage")).get("rawUsd"))
            if (
                active is None
                or cash != number(obj(active[coin].get("leverage")).get("rawUsd"))
                or abs(cash + signed * m.mark - margin) > MICRO
                or margin <= limits[coin].maintenance * v
            ):
                raise Conflict("isolated_margin_not_reconciled")
            isolated += margin
    if scope:
        for coin, route in limits.items():
            if coin not in positions and not route.cross:
                if active is None or number(
                    obj(active[coin].get("leverage")).get("rawUsd")
                ):
                    raise Conflict("unattributed_isolated_margin")
        positions.update({k: ZERO for k in markets if k not in positions})
        return (
            positions,
            liquidations,
            unified.collateral(
                target,
                raw,
                scope,
                now,
                positions,
                charge,
                locked,
                isolated,
                maximum_maintenance,
            ),
        )
    if (
        abs(notional - value) > MICRO
        or abs(locked - used) > MICRO
        or abs(charge - used) > MICRO
        or maintenance > min(used, maximum_maintenance + MICRO)
        or value > 0
        and maintenance == 0
        or used > equity
        or withdrawable > equity
    ):
        raise Conflict("margin_not_reconciled")
    positions.update({k: ZERO for k in markets if k not in positions})
    collateral = Collateral(
        account=target.account.key,
        at_ms=now,
        equity=equity,
        available=min(withdrawable, equity - charge),
        charged=charge,
        net_of_charge=True,
        complete=True,
        positions_id=identity(positions),
        liquidation_verified=True,
    )
    return positions, liquidations, collateral


def client_id(logical_id: str) -> str:
    return "0x" + identity("hl-cloid-v1", identifier(logical_id))[:32]


class Expected(Frozen):
    """Owned objects from the independent send log, indexed by protocol cloid."""

    logical: Key
    asset: Key
    direction: Side
    units: Positive
    limit: Positive
    reduce: StrictBool
    trigger: Positive | None = None
    oid: Key | None = None

    @property
    def cloid(self) -> str:
        return client_id(self.logical)

    def order(self, raw: Json, *, lookup: bool) -> tuple[str, Decimal]:
        oid = str(integer(raw.get("oid"), minimum=1))
        left = number(raw.get("sz"), unsigned=True)
        if (
            raw.get("coin") != self.asset
            or self.oid
            and oid != self.oid
            or side(raw.get("side")) != self.direction
            or raw.get("reduceOnly") is not self.reduce
            or raw.get("isTrigger") is not (self.trigger is not None)
            or number(raw.get("limitPx"), positive=True) != self.limit
            or raw.get("isPositionTpsl") is not False
            or number(raw.get("origSz"), positive=True) != self.units
            or left > self.units
            or raw.get("children", []) != []
            or lookup
            and raw.get("cloid") != self.cloid
            or not lookup
            and raw.get("cloid") not in (None, self.cloid)
        ):
            raise Conflict("order_not_owned")
        if self.trigger is not None:
            if (
                not self.reduce
                or raw.get("orderType") != "Stop Market"
                or number(raw.get("triggerPx"), positive=True) != self.trigger
            ):
                raise Conflict("invalid_stop_readback")
        elif (
            raw.get("orderType") != "Limit"
            or lookup
            and raw.get("tif") != "Ioc"
            or number(raw.get("triggerPx")) != 0
        ):
            raise Conflict("invalid_ioc_readback")
        return oid, left


class Lookup(Frozen):
    status: Key
    at_ms: Millis
    placed_ms: Millis
    oid: Key
    left: Amount
    cloid: Key


def lookup(expected: Expected, payload: Json, now: int) -> Lookup | None:
    if payload == {"status": "unknownOid"}:
        return None
    if payload.get("status") != "order":
        raise Conflict("unknown_order_status")
    wrapped = obj(payload.get("order"))
    raw = obj(wrapped.get("order"))
    oid, left = expected.order(raw, lookup=True)
    at = integer(wrapped.get("statusTimestamp"))
    placed = integer(raw.get("timestamp"))
    if not 0 < placed <= at <= now:
        raise Conflict("invalid_order_clock")
    return Lookup(
        status=identifier(wrapped.get("status")),
        at_ms=at,
        placed_ms=placed,
        oid=oid,
        left=left,
        cloid=expected.cloid,
    )


def open_orders(
    target: Target,
    orders: list[Any],
    owned: dict[str, Expected],
    statuses: dict[str, Lookup | None],
    now: int,
) -> tuple[dict[str, Stop], dict[str, str], dict[str, str]]:
    stops = {}
    links = {}
    working = {}
    for raw in orders:
        oid = str(integer(obj(raw).get("oid"), minimum=1))
        status = statuses.get(oid)
        expected = owned.get(status.cloid) if status else None
        if (
            not status
            or not expected
            or status.status != "open"
            or status.at_ms > now
            or status.oid != oid
            or expected.logical in links
            or oid in links.values()
            or expected.order(raw, lookup=False) != (oid, status.left)
            or not status.left
        ):
            raise Conflict("unexpected_working_order")
        links[expected.logical] = oid
        if expected.trigger is not None:
            if status.left != expected.units:
                raise Conflict("changed_stop_size")
            stops[expected.logical] = Stop(
                account=target.account.key,
                asset=expected.asset,
                order_id=expected.logical,
                units=status.left,
                trigger=expected.trigger,
                side=expected.direction,
                reduce_only=True,
                source="mark",
                resting=True,
                market=True,
            )
        else:
            working[oid] = expected.asset
    return stops, links, working


class Trade(Frozen):
    asset: Key
    oid: Key
    tid: Key
    at_ms: Millis
    start: Number
    direction: Side
    units: Positive
    price: Positive
    fee: Number
    forced: StrictBool
    source: Key

    @property
    def key(self) -> str:
        return identity("hl-trade", self.at_ms, self.asset, self.tid)

    @classmethod
    def read(cls, row: Json) -> Trade:
        if (
            row.get("feeToken") != "USDC"
            or type(row.get("crossed")) is not bool
            or number(row.get("builderFee", "0"))
            or not isinstance(row.get("dir"), str)
        ):
            raise Conflict("unsupported_fill")
        return cls(
            asset=identifier(row.get("coin")),
            oid=str(integer(row.get("oid"))),
            tid=str(integer(row.get("tid"))),
            at_ms=integer(row.get("time")),
            start=number(row.get("startPosition")),
            direction=side(row.get("side")),
            units=number(row.get("sz"), positive=True),
            price=number(row.get("px"), positive=True),
            fee=number(row.get("fee")),
            forced=row.get("liquidation") is not None
            or any(x in row["dir"].lower() for x in ("liquidat", "adl", "deleverag")),
            source=identity(identifier(row.get("hash")), row),
        )


class Funding(Frozen):
    asset: Key
    at_ms: Millis
    units: Number
    rate: Number
    amount: Number
    source: Key

    @property
    def key(self) -> str:
        return identity("hl-funding", self.asset, self.at_ms)

    @classmethod
    def read(cls, row: Json) -> Funding:
        d = obj(row.get("delta"))
        if d.get("type") != "funding":
            raise Conflict("invalid_funding_type")
        return cls(
            asset=identifier(d.get("coin")),
            at_ms=integer(row.get("time")),
            units=number(d.get("szi")),
            rate=number(d.get("fundingRate")),
            amount=number(d.get("usdc")),
            source=identity(identifier(row.get("hash")), row),
        )


class Cash(Frozen):
    at_ms: Millis
    amount: Number
    key: Key
    source: Key

    @classmethod
    def read(cls, row: Json) -> Cash:
        d = obj(row.get("delta"))
        kind = d.get("type")
        if kind not in ("deposit", "withdraw"):
            raise Conflict("external_cash_review_required")
        usd = number(d.get("usdc"), positive=True)
        # Withdrawals whose debit cannot be verified by equity stay on hold.
        if kind == "withdraw":
            usd = -usd - number(d.get("fee"), unsigned=True)
        return cls(
            at_ms=integer(row.get("time")),
            amount=usd,
            key=identity("hl-cash", identifier(row.get("hash")), kind),
            source=identity(row),
        )
