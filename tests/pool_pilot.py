"""Full pilot double. Derives the exchange-side book only from actual signed HTTP payloads."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx

from forven.exchange.pool_live import controls, signals
from forven.exchange.pool_live.coordinator import Coordinator, Step
from forven.exchange.pool_live.facts import Expected
from forven.exchange.pool_live.gateway import Gateway
from forven.exchange.pool_live.transport import Json
from forven.portfolio import pool_eligibility as eligibility
from forven.portfolio import pool_paper as paper
from forven.portfolio.models import identity
from forven.portfolio.sizing import fmt
from tests.pool_private import Lab
from tests.pool_venue import Venue

D = Decimal


class MockExchange(Venue):
    lose_reply = False
    partial: Decimal | None = None
    stop_disappears = False
    fail = False

    def trade(
        self, oid: int, price: Decimal, qty: Decimal, *, fee: Decimal = D(".001")
    ) -> None:
        order = self.orders[oid]["order"]
        delta = qty if order["side"] == "B" else -qty
        self.fills.append(
            {
                "hash": identity(oid, len(self.fills)),
                "tid": len(self.fills) + 1,
                "oid": oid,
                "coin": order["coin"],
                "side": order["side"],
                "px": fmt(price),
                "sz": fmt(qty),
                "dir": "Open Long",
                "crossed": True,
                "feeToken": "USDC",
                "fee": fmt(fee),
                "time": self.now + 10,
                "startPosition": fmt(self.net),
            }
        )
        self.net += delta
        self.equity += delta * (self.mark - price) - fee

    def move(self, price: Decimal) -> None:
        self.equity += self.net * (price - self.mark)
        self.mark = price

    def submit(self, body: Json) -> Any:
        a = body["action"]
        assert body["vaultAddress"] is None and body["nonce"] <= body["expiresAfter"]
        assert self.now < body["expiresAfter"] <= self.now + 1000
        assert set(body["signature"]) == {"r", "s", "v"}
        if self.fail:
            return {"status": "err", "response": "test error"}
        if a["type"] == "cancel":
            oid = a["cancels"][0]["o"]
            self.orders[oid].update(status="canceled", statusTimestamp=self.now + 5)
            return {
                "status": "ok",
                "response": {"type": "cancel", "data": {"statuses": ["success"]}},
            }
        if a["type"] == "updateLeverage":
            self.level = a["leverage"]
            return {"status": "ok", "response": {"type": "default"}}
        rows = a.get("orders")
        if a["type"] == "batchModify":
            rows = []
            for update in a["modifies"]:
                self.orders[update["oid"]].update(
                    status="canceled", statusTimestamp=self.now + 1
                )
                rows.append(update["order"])
        reply = []
        for raw in rows:
            oid = len(self.orders) + 101
            t = raw["t"].get("trigger")
            q = D(raw["s"])
            assert raw["a"] == 0
            expected = Expected(
                logical="ignored",
                asset="BTC",
                direction="buy" if raw["b"] else "sell",
                units=q,
                limit=raw["p"],
                reduce=raw["r"],
                trigger=t["triggerPx"] if t else None,
            )
            self.record(expected, oid)
            self.orders[oid]["order"].update(cloid=raw["c"], timestamp=self.now + 1)
            self.orders[oid]["statusTimestamp"] = self.now + 10
            if t:
                assert t["isMarket"] and t["tpsl"] == "sl" and raw["r"]
                assert q == abs(self.net)
                reply.append({"resting": {"oid": oid}})
                continue
            assert raw["t"] == {"limit": {"tif": "Ioc"}}
            if raw["r"]:
                assert q <= abs(self.net) and raw["b"] == (self.net < 0)
            filled = q if self.partial is None else self.partial
            if filled:
                self.trade(oid, self.mark, filled)
            self.orders[oid].update(status="filled" if filled == q else "canceled")
            self.orders[oid]["order"]["sz"] = fmt(q - filled)
            reply.append(
                {
                    "filled": {
                        "oid": oid,
                        "totalSz": fmt(filled),
                        "avgPx": fmt(self.mark),
                    }
                }
            )
            if self.stop_disappears and not self.net:
                for old in self.orders.values():
                    if old["status"] == "open":
                        old.update(
                            status="reduceOnlyCanceled", statusTimestamp=self.now + 11
                        )
        if self.lose_reply:
            raise httpx.ReadTimeout("after placement")
        return {
            "status": "ok",
            "response": {"type": "order", "data": {"statuses": reply}},
        }


class Pilot(Lab):
    v: MockExchange

    def __init__(self) -> None:
        super().__init__(venue=MockExchange)
        self.start()
        self.runner = Coordinator(
            self.session,
            self.v.collector,
            Gateway(self.session, self.v.collector, self.account),
        )

    def tick(self, ms: int = 150) -> None:
        self.v.now += ms
        if self.session.lease.seal.expires_ms - self.now < 3000:
            self.renew()

    def review(self) -> signals.Review:
        c = self.m.cohort[0]
        t = c.tracking
        checks = dict.fromkeys(
            (
                "execution_verified",
                "engine_fresh",
                "backtest_trades",
                "stage",
                "edge_covers_costs",
                "live_admission",
                "paper_confirmation",
                "paper_breakeven",
                "held_back",
                "robustness",
                "deflated_sharpe",
            ),
            "pass",
        )
        checks["execution_owner"] = "hold"
        b = eligibility.Basis(
            strategy=t.strategy,
            result=t.result,
            asset=t.asset,
            timeframe=t.timeframe,
            engine=t.engine,
            source=t.source,
            binding_verified=True,
            accepted_pace=t.pace,
            coverage=3,
            paper_coverage=2,
            paper_trades=1,
            multiple=2,
            alternative=10,
            checks=checks,
            reasons={"execution_owner": "pool_owner_required"},
            robustness_required=True,
            digest=identity("gates"),
        )
        return signals.Review(
            basis=b,
            checked_ms=self.now,
            version=c.report_version,
            held_result=c.holdout,
            dsr_required=True,
        )

    def paper(self) -> signals.Enrollment:
        spec = self.m.cohort[0].tracking
        events = (
            paper.Sample(
                event_id="covered", kind="coverage", start_ms=spec.start, at_ms=self.now
            ),
            paper.Sample(
                event_id="a",
                kind="signal",
                cycle="a",
                reference=spec.key,
                market=spec.asset,
                at_ms=self.now - 3000,
            ),
            paper.Sample(
                event_id="b",
                kind="settled",
                cycle="a",
                reference=spec.key,
                market=spec.asset,
                at_ms=self.now - 2000,
                flat=True,
                reconciled=True,
                costs_complete=True,
                net_equity_return=".01",
                net_margin_return=".02",
            ),
        )
        packet = signals.Paper(
            packet=self.session.key,
            session=self.session.id,
            binding=spec.key,
            review=self.review(),
            samples=events,
            fit="trial",
            observed_ms=self.now,
        )
        return signals.Enrollment(paper=packet, seal=self.seal("gate", packet.key))

    def command(self, action: controls.Control, **changes: Any) -> controls.Signed:
        s = self.session
        i = controls.Instruction(
            **{
                **controls.state(self.c, s.p.account),
                "packet": s.key,
                "session": s.id,
                "subject": s.release if action == "arm" else s.p.account,
                "action": action,
                "reason": "operator",
                "confirmation": "GO LIVE" if action == "arm" else None,
                "request": identity(action, self.now),
                **changes,
            }
        )
        return controls.Signed(
            instruction=i, seal=self.seal("command", i.key, end=self.now + 10000)
        )

    def resume(self) -> Step:
        assert signals.enroll(self.session, self.paper()).qualified
        check = self.runner.once()
        controls.checkpoint(self.session, check.cut)
        self.tick(61_000)
        second = self.runner.once()
        controls.execute(self.session, self.command("arm"), second.cut)
        self.tick()
        third = self.runner.once()
        controls.execute(self.session, self.command("resume"), third.cut)
        # Advance to a fresh, independently funded minute before admitting risk.
        self.tick(61_000)
        return third

    def scan(self, *, close: bool = False, **changes: Any) -> signals.Source:
        s = self.session
        c = self.m.cohort[0]
        spec = c.tracking
        r = signals.Indication(
            **{
                "strategy": spec.strategy,
                "asset": spec.asset,
                "result": spec.result,
                "binding": spec.key,
                "bar_ms": self.now - 100,
                "known_ms": self.now - 50,
                "cutoff_ms": self.now - 80,
                "entry": None if close else "long",
                "exit": close,
                "reference": self.v.mark,
                "review": self.review(),
                "evaluation": identity("scan", self.now),
                **changes,
            }
        )
        scan = signals.Scan(
            packet=s.key,
            session=s.id,
            account=s.p.account,
            controls=self.pulse().pulse.generation,
            observed_ms=self.now,
            reports=(r,),
        )
        return signals.Source(
            scan=scan, seal=self.seal("signal", scan.key, end=self.now + 2000)
        )
