"""Independent account cuts. A partial read, ambiguous identity or torn cut cannot enter."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any
from decimal import Decimal
from pydantic import StrictBool

from forven.exchange.pool_live import facts, unified
from forven.exchange.pool_live.account_stream import AccountStream
from forven.exchange.pool_live.transport import (
    Clock,
    Info,
    Json,
    integer,
    number,
    obj,
    rows,
    utc_ms,
)
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Frozen, Key, Millis, identity
from forven.portfolio.pool_models import Limits, Route


class Cut(Frozen):
    view: facts.AccountView
    recovery: StrictBool = False
    metadata_ms: Millis
    since_ms: Millis
    through_ms: Millis
    trades: tuple[facts.Trade, ...]
    funding: tuple[facts.Funding, ...]
    flows: tuple[facts.Cash, ...]
    lookups: dict[Key, facts.Lookup | None]

    @property
    def history(self) -> str:
        return identity(self.trades, self.funding, self.flows)

    def current(self, at: int, age: int) -> None:
        v = self.view
        if (
            not v.started_ms <= v.at_ms <= at
            or not 0 <= age <= 1000
            or min(
                self.through_ms,
                v.started_ms,
                v.venue_ms,
                *(m.quote.at_ms for m in v.markets.values() if m.quote),
            )
            < at - age
        ):
            raise Conflict("expired_account_cut")


def _same(a: Json, b: Json) -> bool:
    return {k: v for k, v in a.items() if k != "time"} == {
        k: v for k, v in b.items() if k != "time"
    }


class Collector:
    def __init__(
        self,
        info: Info,
        routes: tuple[Route, ...],
        limits: Limits,
        clock: Clock = utc_ms,
        *,
        stream: AccountStream | None = None,
        boundary: AccountStream | None = None,
    ) -> None:
        if stream and (
            stream.info is not info or stream.assets != tuple(r.asset for r in routes)
        ):
            raise Conflict("wrong_account_stream")
        if boundary and (
            not stream
            or boundary is stream
            or boundary.info is not info
            or boundary.assets != stream.assets
        ):
            raise Conflict("wrong_account_stream")
        self.stream = stream
        self.boundary = boundary
        self.info = info
        self.routes = routes
        self.limits = limits
        self.clock = clock
        self._reference: tuple[int, dict[str, Any]] | None = None

    def read_weight(self, *, boundary: bool) -> int:
        """Conservative growth cost excluding order lookups and variable history."""
        n = len(self.routes)
        # Native account, open orders, abstraction and per-market depth.
        base = 2 + 20 + 20 + 2 * n
        if not self.stream:
            base += 20 * n
        if self.info.target.account_mode == "unified":
            base += 2 if boundary else 4
            if not boundary:
                base += 20  # allow for a DEX registry reload on reconnect
        # Closing native read, metadata/fees/rate, then three history queries.
        return base if boundary else base + 2 + 6 * 20

    def recovery_reserve(self) -> int:
        # Four additional full reads including all books and the account mode.
        return 740 + 4 * max(0, self.read_weight(boundary=False) - 186)

    def _book(self, coin: str, urgent: bool) -> tuple[Json, int]:
        return obj(self.info.read("l2Book", coin=coin, urgent=urgent)), self.clock()

    def _status(
        self, kind: int | str, owned: dict[str, facts.Expected], urgent: bool
    ) -> facts.Lookup | None:
        raw = obj(self.info.read("orderStatus", oid=kind, urgent=urgent))
        if raw == {"status": "unknownOid"}:
            return None
        cloid = obj(obj(raw.get("order")).get("order")).get("cloid")
        expected = owned.get(cloid) if isinstance(cloid, str) else None
        if not expected or isinstance(kind, str) and cloid != kind:
            raise Conflict("foreign_venue_order")
        status = facts.lookup(expected, raw, self.clock())
        if status is None or type(kind) is int and status.oid != str(kind):
            raise Conflict("wrong_order_lookup")
        return status

    def observe(
        self,
        owned: dict[str, facts.Expected],
        pending: tuple[str, ...],
        since_ms: int,
        *,
        urgent: bool = False,
        age: int = 1000,
        recovery: bool = False,
    ) -> Cut:
        """Bookend parallel reads with independent account checks and overlap the prior cursor."""
        read = self.info.read
        target = self.info.target
        pooled = target.account_mode == "unified"
        if pooled and not self.stream:
            raise Conflict("independent_account_stream_required")
        if self.stream:
            # Drain each subscription channel before starting the observation.
            # The final channel remains idle until a decision needs a fresh check.
            self.stream.prepare(urgent)
            if self.boundary:
                self.boundary.prepare(urgent)
        start = self.clock()
        if (
            not 0 <= since_ms <= start
            or start - since_ms > 86_400_000
            or any(c != e.cloid for c, e in owned.items())
            or not set(pending) <= owned.keys()
        ):
            raise Conflict("invalid_observation_window")
        reference = self._reference
        limited = bool(recovery and reference and 0 <= start - reference[0] < 60_000)
        with ThreadPoolExecutor(
            max_workers=min(32, 10 + len(self.routes)), thread_name_prefix="pool-info"
        ) as workers:
            leading = workers.submit(read, "clearinghouseState", urgent=urgent)
            funds = (
                workers.submit(read, "spotClearinghouseState", urgent=urgent)
                if pooled
                else None
            )
            independent = (
                workers.submit(self.stream.capture, urgent, age)
                if self.stream
                else None
            )
            requests = {
                key: workers.submit(read, key, urgent=urgent)
                for key in (
                    "metaAndAssetCtxs",
                    "frontendOpenOrders",
                    "userAbstraction",
                    "userFees",
                    "userRateLimit",
                )
                if (
                    not limited
                    or key == "frontendOpenOrders"
                    or pooled
                    and key == "userAbstraction"
                )
                and not (recovery and key == "userRateLimit")
            }
            active = {
                r.asset: workers.submit(
                    read, "activeAssetData", coin=r.asset, urgent=urgent
                )
                for r in self.routes
                if not self.stream
            }
            first = obj(leading.result())
            through = integer(first.get("time"))
            if through < since_ms or not 0 <= self.clock() - through <= age:
                raise Conflict("invalid_history_cut")
            # Ask for depth after the leading state, overlapping immutable
            # history. A quote's own exchange timestamp still sets its deadline.
            books = {
                r.asset: workers.submit(self._book, r.asset, urgent)
                for r in self.routes
            }
            history = {
                kind: workers.submit(
                    self.info.history, kind, since_ms, through, urgent=urgent
                )
                for kind in (
                    "userFillsByTime",
                    "userFunding",
                    "userNonFundingLedgerUpdates",
                )
            }
            status = {
                key: workers.submit(self._status, key, owned, urgent) for key in pending
            }
            opened = rows(requests["frontendOpenOrders"].result())
            if len(opened) > len(owned) or len(opened) > 32:
                raise Conflict("unknown_open_orders")
            queries = {
                oid: workers.submit(self._status, oid, owned, urgent)
                for oid in (integer(obj(r).get("oid"), minimum=1) for r in opened)
            }
            # Wait for mutable account reads. Metadata, books and bounded
            # history do not change the wallet and can finish concurrently.
            results = {
                **(reference[1] if limited else {}),
                **{
                    k: q.result()
                    for k, q in requests.items()
                    if k != "metaAndAssetCtxs"
                },
            }
            streamed = {k: obj(q.result()) for k, q in active.items()}
            initial_cash = funds.result() if funds else None
            end_cash = (
                workers.submit(read, "spotClearinghouseState", urgent=urgent)
                if pooled
                else None
            )
            last_state = workers.submit(read, "clearinghouseState", urgent=urgent)
            snapshot = independent.result() if independent else None
            current = snapshot.active if snapshot else streamed
            lookups = {k: q.result() for k, q in status.items()}
            opened_status = {str(k): q.result() for k, q in queries.items()}
            if "metaAndAssetCtxs" in requests:
                results["metaAndAssetCtxs"] = requests["metaAndAssetCtxs"].result()
            quotes = {k: q.result() for k, q in books.items()}
            last = obj(last_state.result())
            final_cash = end_cash.result() if end_cash else None
            # History is bounded by the first venue timestamp. Waiting on its
            # immutable pages must not defer the last live account observation.
            pages = {k: q.result() for k, q in history.items()}
        now = self.clock()
        if not _same(first, last) or integer(last.get("time")) < through:
            raise Conflict("torn_account_cut")
        if results["userAbstraction"] != target.abstraction:
            raise Conflict(
                "account_mode_changed" if pooled else "standard_account_required"
            )
        scope = (
            unified.verify(
                target,
                initial_cash,
                final_cash,
                last,
                snapshot.states,
                snapshot.outside,
                now,
                age,
            )
            if pooled and snapshot
            else None
        )
        if scope and (not snapshot or unified.balance(snapshot.funds) != scope.funds):
            raise Conflict("torn_collateral_cut")
        instruments, markets, capacity = facts.markets(
            target,
            self.routes,
            self.limits,
            results["metaAndAssetCtxs"],
            current,
            quotes,
            now,
            start,
            age,
            recovery=limited,
        )
        positions, liquidation, collateral = facts.account(
            target, last, markets, self.routes, now, age, scope=scope, active=current
        )
        stops, links, working = facts.open_orders(
            target, opened, owned, opened_status, now
        )
        for value in opened_status.values():
            if not value or lookups.setdefault(value.cloid, value) != value:
                raise Conflict("order_status_drift")
        if any(
            value and (value.status == "open") != (value.oid in opened_status)
            for value in lookups.values()
        ):
            raise Conflict("order_status_drift")
        remaining = 0
        # Maintenance never publishes new-order capacity. Skip the rate query
        # even on a metadata refresh. Growth always reads all sources afresh.
        if not recovery:
            rates = obj(results["userRateLimit"])
            remaining = max(
                0,
                integer(rates.get("nRequestsCap"))
                - integer(rates.get("nRequestsUsed")),
            )
        fees = obj(results["userFees"])
        taker = number(fees.get("userCrossRate"), unsigned=True) * 10000
        view = facts.AccountView(
            account=target.account.key,
            account_mode=target.account_mode,
            collateral_id=identity(scope.funds) if scope else None,
            isolated=tuple(sorted(r.asset for r in self.routes if not r.cross)),
            at_ms=now,
            venue_ms=integer(last.get("time")),
            started_ms=start,
            instruments=instruments,
            markets=markets,
            capacity=capacity,
            positions=positions,
            leverage={k: m.coin_leverage for k, m in markets.items()},
            liquidation=liquidation,
            collateral=collateral,
            orders=stops,
            order_oids=links,
            working=working,
            taker_bps=taker,
            remaining=remaining,
        )
        cut = Cut(
            view=view,
            recovery=recovery,
            metadata_ms=reference[0] if limited else start,
            since_ms=since_ms,
            through_ms=through,
            lookups=lookups,
            trades=tuple(facts.Trade.read(x) for x in pages["userFillsByTime"]),
            funding=tuple(facts.Funding.read(x) for x in pages["userFunding"]),
            flows=tuple(
                facts.Cash.read(x) for x in pages["userNonFundingLedgerUpdates"]
            ),
        )
        known: dict[str, Any] = {}
        for event in (*cut.trades, *cut.funding, *cut.flows):
            if known.setdefault(event.key, event) != event:
                raise Conflict("conflicting_history")
        cut.current(self.clock(), age)
        if not limited:
            self._reference = (
                start,
                {k: v for k, v in results.items() if k != "frontendOpenOrders"},
            )
        return cut

    def revalidate(
        self,
        cut: Cut,
        owned: dict[str, facts.Expected],
        *,
        growth: bool,
        age: int,
        demand: dict[tuple[str, str], tuple[Decimal, Decimal]] | None = None,
    ) -> None:
        """Fresh final read. A change needs a new decision, never a larger collar or a resize."""
        view = cut.view
        if growth and cut.recovery:
            raise Conflict("growth_requires_full_observation")
        target = self.info.target
        cut.current(self.clock(), age)
        read = self.info.read
        pooled = target.account_mode == "unified"
        paths = {r.asset: r for r in self.routes}
        if (
            view.account_mode != target.account_mode
            or view.isolated
            != tuple(sorted(r.asset for r in self.routes if not r.cross))
            or pooled
            and not self.stream
        ):
            raise Conflict("account_mode_changed")
        stream = self.boundary or self.stream
        if stream:
            stream.prepare(not growth)
            cut.current(self.clock(), age)
        with ThreadPoolExecutor(
            max_workers=min(32, 10 + len(self.routes)),
            thread_name_prefix="pool-boundary",
        ) as workers:
            independent = (
                workers.submit(stream.capture, not growth, age) if stream else None
            )
            funds_before = (
                workers.submit(read, "spotClearinghouseState", urgent=not growth)
                if pooled
                else None
            )
            state = workers.submit(read, "clearinghouseState", urgent=not growth)
            orders = workers.submit(read, "frontendOpenOrders", urgent=not growth)
            mode = (
                workers.submit(read, "userAbstraction", urgent=not growth)
                if growth or pooled
                else None
            )
            active = {
                coin: workers.submit(
                    read, "activeAssetData", coin=coin, urgent=not growth
                )
                for coin in view.markets
                if growth and not self.stream
            }
            quotes = {
                coin: workers.submit(self._book, coin, not growth)
                for coin in view.markets
            }
            opened = rows(orders.result())
            if len(opened) != len(view.order_oids):
                raise Conflict("orders_changed")
            checks = {
                oid: workers.submit(self._status, oid, owned, not growth)
                for oid in (integer(obj(row).get("oid"), minimum=1) for row in opened)
            }
            statuses = {str(oid): q.result() for oid, q in checks.items()}
            raw = obj(state.result())
            if mode and mode.result() != target.abstraction:
                raise Conflict("account_mode_changed")
            snapshot = independent.result() if independent else None
            initial_cash = funds_before.result() if funds_before else None
            # Two independent, contemporaneous balance sources on the send path.
            # Both must also equal the balance underlying the approved decision.
            last_cash = snapshot.funds if pooled and snapshot else None
            current = (
                snapshot.active
                if snapshot
                else {coin: obj(q.result()) for coin, q in active.items()}
            )
            for coin, m in view.markets.items():
                record = current.get(coin, {})
                q, at = quotes[coin].result()
                new = facts.book_top(q, view.instruments[coin], at, self.clock(), age)
                cap = view.capacity[coin]
                sizes = rows(record.get("maxTradeSzs")) if growth else []
                funds = rows(record.get("availableToTrade")) if growth else []
                if (
                    (growth or pooled)
                    and (
                        str(record.get("user")).lower() != target.owner
                        or record.get("coin") != coin
                        or facts.leverage(target, paths[coin], record.get("leverage"))
                        != m.coin_leverage
                        or number(record.get("markPx"), positive=True) != m.mark
                    )
                    or not m.quote
                    or new.at_ms < m.quote.at_ms
                    or new.ask > m.upper_price
                    or any(
                        (new.ask > bound or new.ask_units < units)
                        if direction == "buy"
                        else (new.bid < bound or new.bid_units < units)
                        for (asset, direction), (units, bound) in (demand or {}).items()
                        if asset == coin
                    )
                    or growth
                    and (
                        len(sizes) != 2
                        or len(funds) != 2
                        or any(
                            number(x) < bound
                            for x, bound in zip(
                                sizes + funds,
                                (cap.buy, cap.sell, cap.long_usd, cap.short_usd),
                            )
                        )
                    )
                ):
                    raise Conflict("market_or_capacity_changed")
        now = self.clock()
        cut.current(now, age)
        scope = (
            unified.verify(
                target,
                initial_cash,
                last_cash,
                raw,
                snapshot.states,
                snapshot.outside,
                now,
                age,
            )
            if pooled and snapshot
            else None
        )
        positions, liq, collateral = facts.account(
            target,
            raw,
            view.markets,
            self.routes,
            now,
            age,
            scope=scope,
            active=current if pooled else None,
        )
        stops, links, working = facts.open_orders(target, opened, owned, statuses, now)
        if (
            view.collateral_id != (identity(scope.funds) if scope else None)
            or integer(raw.get("time")) < view.venue_ms
            or positions != view.positions
            or liq != view.liquidation
            or collateral.model_copy(update={"at_ms": view.at_ms}) != view.collateral
            or (stops, links, working) != (view.orders, view.order_oids, view.working)
        ):
            raise Conflict("venue_facts_changed")
