"""Round-trip helpers using the recording boundary and enrolled sandbox book."""

import sqlite3
from dataclasses import dataclass
from decimal import Decimal as D
from pathlib import Path
from typing import Any

from forven.exchange.pool_adapter import RecordingVenue
from forven.live_pool import admit
from forven.portfolio import pool_protection as guard
from forven.portfolio.examples import T
from forven.portfolio.models import Batch, identity
from forven.portfolio.ownership import Writer, authorize
from forven.portfolio.pool_ledger import legs, signed
from forven.portfolio.pool_lifecycle import Access
from forven.portfolio.pool_models import Collateral, Settings
from forven.portfolio.pool_orders import (
    Boundary,
    Recorder,
    Reservation,
    Wire,
    order,
    reserve,
)
from forven.portfolio.pool_settle import Fill, Terminal
from tests.pool_book import book
from tests.pool_fixtures import make_batch
from tests.pool_release import activate, runtime


@dataclass
class Session:
    c: sqlite3.Connection
    w: Writer
    b: Batch
    s: Settings
    access: dict[str, Access]
    venue: Recorder
    reservation: Reservation | None = None

    def boundary(self, now: int = T) -> Boundary:
        c = self.c
        owner = authorize(c, self.w, now)
        inventory = legs(c, self.w.account)
        s = self.b.snapshot
        positions = {m.asset: signed(inventory, m.asset) for m in s.markets}
        used = sum(
            (abs(positions[m.asset]) * m.mark / m.coin_leverage for m in s.markets),
            D(0),
        )
        return Boundary(
            collateral=Collateral(
                account=self.w.account,
                at_ms=s.as_of_ms,
                equity=s.equity_usd,
                available=s.equity_usd,
                charged=used,
                net_of_charge=False,
                complete=True,
                positions_id=identity(positions),
                liquidation_verified=True,
            ),
            account=self.w.account,
            epoch=self.w.epoch,
            generation=owner["generation"],
            observed_ms=now,
            nonce_ms=now,
            heartbeat_ms=now,
            feed_ok=True,
            signer=identity("recording", self.w.account, self.w.epoch),
            no_foreign_orders=True,
            no_gaps=True,
            reserve_for_protection=True,
            positions=positions,
            quotes={m.asset: m.quote for m in self.b.snapshot.markets},
            cross_leverage={m.asset: m.coin_leverage for m in self.b.snapshot.markets},
            decisions=self.access,
            runtime=runtime(self.c, self.w, self.b),
        )

    def reserve(self) -> Reservation:
        self.reservation = reserve(
            self.c,
            self.w,
            self.b,
            self.s,
            self.boundary(),
            T,
            expected=admit(self.b, self.s),
        )
        return self.reservation

    def send(self, now: int = T, **opts: Any) -> Wire:
        if not self.reservation:
            self.reserve()
        boundary = self.boundary(now)
        self.c.commit()
        self.venue.dispatch(
            self.c,
            self.w,
            self.reservation,
            boundary,
            now,
            batch=self.b,
            settings=self.s,
            **opts,
        )
        self.c.execute("BEGIN IMMEDIATE")
        return self.venue.sent[0]

    def receipt(self, wire: Wire, at: int = T + 1, **overrides: Any) -> Fill:
        return Fill(
            **{
                "trade_id": f"trade-{at}",
                "venue_id": identity("fake", wire.client_id),
                "client_id": wire.client_id,
                "intent": wire.intent,
                "scope": self.w.account,
                "asset": wire.asset,
                "side": wire.side,
                "at_ms": at,
                "units": wire.units,
                "price": 100000,
                "fee": ".01",
                "cash_step": ".01",
                **overrides,
            }
        )

    def terminal(self, wire: Wire, *fills: Fill, at: int = T + 3) -> Terminal:
        row = order(self.c, self.w.account, wire.intent)
        total = sum((f.units for f in fills), D(0))
        return Terminal(
            venue_id=row["venue_id"] or identity("fake", wire.client_id),
            client_id=wire.client_id,
            scope=self.w.account,
            intent=wire.intent,
            status="filled" if total == wire.units else "cancelled",
            total=total,
            through_ms=at,
            observed_ms=at,
            net=signed(legs(self.c, self.w.account), wire.asset),
            trades=tuple(f.trade_id for f in fills),
            independently_verified=True,
            complete_history=True,
        )

    def proof(
        self, now: int, asset: str = "BTC", *, identifier: str = "stop-1", **opts: Any
    ) -> guard.Readback:
        inventory = legs(self.c, self.w.account, asset=asset)
        net = signed(inventory, asset)
        route = next(r for r in self.s.routes if r.asset == asset)
        trigger = guard.expected(
            inventory, asset, self.s.limits, route, self.b.policy.gap_fraction
        )
        stop = (
            guard.Stop(
                account=self.w.account,
                asset=asset,
                order_id=identifier,
                units=abs(net),
                trigger=trigger,
                side="sell" if net > 0 else "buy",
                reduce_only=True,
                market=True,
                resting=True,
                source="mark",
            )
            if net
            else None
        )
        return guard.Readback(
            **{
                "account": self.w.account,
                "asset": asset,
                "net": net,
                "observed_ms": now,
                "complete": True,
                "independent": True,
                "stops": (stop,) if stop else (),
                "mark": 100000,
                "virtual_legs": tuple(inventory),
                "replacement": "atomic" if net else "flat",
                **opts,
            }
        )

    def verify(self, proof: guard.Readback) -> guard.Coverage:
        route = next(r for r in self.s.routes if r.asset == proof.asset)
        return guard.verify(
            self.c,
            self.w,
            proof,
            proof.observed_ms,
            self.s.limits,
            route,
            self.b.policy.gap_fraction,
        )


def session(*, path: Path | str = ":memory:", **opts: Any) -> Session:
    b, s = make_batch(**{"stage": "select", "equity": "4000", "cap": ".01", **opts})
    c, w, access = book(b, s, path)
    generation = activate(c, w, b, s, access)
    b = b.model_copy(
        update={
            "mode": "rehearsal",
            "snapshot": b.snapshot.model_copy(update={"generation": generation}),
        }
    )
    venue = RecordingVenue()
    lease = venue.bind(c, w, "host-a", T - 1)
    return Session(c, w, b, s, access, Recorder(venue, lease, "host-a"))
