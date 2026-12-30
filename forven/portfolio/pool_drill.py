"""Reproducible synthetic four-fill rehearsal. No database or account parameters.

Run with python -m forven.portfolio.pool_drill. Evidence, operator and review
are explicitly fictional. No authority, capability or handle survives run().
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from decimal import Decimal as D
from typing import Any

from forven.exchange.pool_adapter import RecordingVenue
from forven.portfolio import ownership
from forven.portfolio import pool_commands as commands
from forven.portfolio import pool_engine as engine
from forven.portfolio import pool_exits as exits
from forven.portfolio import pool_health as health
from forven.portfolio import pool_ledger as ledger
from forven.portfolio import pool_lifecycle as life
from forven.portfolio import pool_maintenance as maintenance
from forven.portfolio import pool_orders as orders
from forven.portfolio import pool_paper as paper
from forven.portfolio import pool_protection as stops
from forven.portfolio import pool_rollout as rollout
from forven.portfolio import pool_settle as settle
from forven.portfolio import pool_watch as watch
from forven.portfolio.examples import T
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Batch, Member, Quote, identity
from forven.portfolio.pool_example import example
from forven.portfolio.pool_models import Collateral, Settings, Terms
from forven.portfolio.profiles import Contract, PositionRules
from forven.portfolio.schema import install
from forven.portfolio.sizing import ZERO, fmt
from forven.portfolio.snapshot import seal

START = D(10000)
ENTRY = D(100000)
FEE = D(".10")
ACTOR = "fictional-operator"
BUILD = "recording-drill-v1"
STRATEGIES = ("A", "B")


def _inputs() -> tuple[Batch, Settings]:
    base, settings = example(START)
    intents = []
    requests = {}
    for n, name in enumerate(STRATEGIES):
        short = n == 1
        i = base.intents[0].model_copy(
            update={
                "strategy_id": name,
                "side": "short" if short else "long",
                "sizing_mode": "fixed",
                "stop": D(115000 if short else 85000),
                "target": D(90000 if short else 110000),
                "full_units": D(".002"),
                "full_risk_usd": D(30),
                "reference_usd": D(200),
                "stage_fraction": D(".5"),
                "fees_per_unit": D(200),
                "funding_per_unit": D(200),
                "slip_per_unit": D(20),
                "worst_price": D(98500 if short else 101500),
            }
        )
        contract = Contract(
            strategy_id=name,
            result_revision=i.result_revision,
            mode="fixed",
            known_ms=T - 60 * paper.DAY,
            fixed_size=200,
            position_rules=PositionRules(
                cooldown_ms=1000,
                max_holding_ms=paper.DAY,
                exit_on_opposite=True,
                reenter_on_exit=False,
            ),
        )
        requests[i.intent_id] = Terms(
            contract=contract,
            reference=ENTRY,
            tiers=(".50", ".75"),
            stage="select",
            tested_equity=START,
        )
        intents.append(i)
    roster = seal(
        mode="rehearsal",
        run_id=BUILD,
        snapshot=base.snapshot,
        policy=base.policy,
        expected=STRATEGIES,
        members=(Member(strategy_id=n, outcome="candidates") for n in STRATEGIES),
        intents=intents,
        deadline_ms=T + 2000,
    )
    return roster, settings.model_copy(update={"requests": requests})


class _Rehearsal:
    def __init__(self) -> None:
        self.c = sqlite3.connect(":memory:")
        install(self.c)
        self.c.execute("PRAGMA foreign_keys=ON")
        self.begin()
        self.b, self.s = _inputs()
        self.policy = identity(self.b.policy, self.s.limits)
        self.w = ownership.provision(
            self.c,
            ownership.Account(network="simulation", owner=self.b.snapshot.scope.wallet),
            self.policy,
            T - 20 * paper.DAY,
            T + paper.DAY,
        )
        self.scope = self.w.account
        self.asset = "BTC"
        self.rights: dict[str, life.Access] = {}
        self.release: rollout.Proposal | None = None
        self.steps: list[dict[str, Any]] = []
        self.net = ZERO
        self.cash = ZERO
        self.flow = ZERO
        self.sequence = 0
        self.px = ENTRY
        self.venue = RecordingVenue()
        self.transport = orders.Recorder(
            self.venue,
            self.venue.bind(self.c, self.w, "lab", T - 19 * paper.DAY),
            "lab",
        )

    def close(self) -> None:
        self.c.close()

    def begin(self) -> None:
        self.c.execute("BEGIN IMMEDIATE")

    def command(
        self, action: commands.Action, subject: str, facts: Any, now: int
    ) -> commands.Command:
        preview = commands.preview(
            self.c, self.scope, ACTOR, action, subject, facts, now, now + 1000
        )
        return commands.Command(
            request_id=identity(action, preview),
            preview=preview,
            confirmation=preview.digest,
        )

    def observation(self, now: int) -> rollout.Check:
        book = ledger.legs(self.c, self.scope)
        return rollout.Check(
            account=self.scope,
            epoch=self.w.epoch,
            at_ms=now,
            through_ms=now,
            positions={"BTC": self.net},
            marks={"BTC": self.px},
            equity=START + self.cash + self.net * self.px,
            orders=(),
            protection={},
            book=stops.identity_of(book),
            cursor=identity(book),
            source="independent_recorder",
            complete=True,
            fenced=True,
            history_verified=True,
        )

    def control(self, action: rollout.Control, now: int) -> None:
        op = rollout.Operation(
            action=action,
            reason="drill",
            release=self.release.key if self.release else None,
            check=self.observation(now) if action == "resume" else None,
        )
        rollout.control(
            self.c, self.w, self.command(action, self.scope, op, now), op, ACTOR, now
        )

    def enroll(self) -> None:
        now = T - 120000
        for signal in self.b.intents:
            t = self.s.requests[signal.intent_id]
            spec = paper.Tracking(
                strategy=signal.strategy_id,
                result=signal.result_revision,
                source="synthetic",
                engine=BUILD,
                asset=self.asset,
                timeframe=signal.timeframe,
                family=signal.family,
                contract=identity(t.contract),
                pace=1,
                bound_ms=t.contract.known_ms,
                started_ms=T - 16 * paper.DAY,
                promotion_evidence=True,
                policy=paper.PaperPolicy.preset(),
            )
            binding = paper.register(self.c, self.scope, spec)
            for item in (
                paper.Sample(
                    event_id="coverage", kind="coverage", start_ms=spec.start, at_ms=now
                ),
                paper.Sample(
                    event_id="signal",
                    kind="signal",
                    at_ms=now - 200,
                    market=self.asset,
                    reference=binding,
                    cycle="mock",
                ),
                paper.Sample(
                    event_id="settle",
                    kind="settled",
                    at_ms=now - 100,
                    market=self.asset,
                    reference=binding,
                    cycle="mock",
                    net_equity_return=".01",
                    net_margin_return=".01",
                    costs_complete=True,
                    flat=True,
                    reconciled=True,
                ),
            ):
                paper.record(self.c, self.scope, binding, item, now)
            gates = paper.Prerequisites(
                blockers=(),
                fit="trial",
                backtest_coverage="2",
                matching_cost_trades=0,
                paper_coverage=None,
                min_cost_multiple=2,
                min_paper_alternative=10,
                current_policy_pass=True,
                sealed="pass",
            )
            if not paper.review(
                self.c, self.scope, binding, now, gates, commit=True
            ).qualified:
                raise Conflict("drill_qualification_failed")
            access = life.Access(
                scope=self.scope,
                binding=binding,
                policy=self.policy,
                mandate=BUILD,
                effective_ms=now,
                expires_ms=T + paper.DAY,
                gate_revision="fictional",
                blockers=(),
                entry_allowed=True,
                authorized_tiers=t.tiers,
                normal_allowed=False,
                graduation_allowed=False,
                demotion_allowed=False,
            )
            life.enroll(self.c, self.w, access, gates, D(50), now)
            self.rights[spec.strategy] = access

    def switch(self) -> None:
        """Only called on this disposable memory database with synthetic decisions."""
        now = T - 100
        proposal = rollout.Proposal(
            network="simulation",
            venue="recording_cross",
            account=self.scope,
            epoch=self.w.epoch,
            build=BUILD,
            policy=self.policy,
            mandate=BUILD,
            operator=ACTOR,
            incident_contact="fictional-monitor",
            response_plan="record-only",
            change="pilot",
            start_ms=now,
            expires_ms=T + 3600000,
            min_equity=9500,
            max_equity=10500,
            stress_fraction=".01",
            protection=identity(self.s.limits, self.b.policy.gap_fraction),
            max_loss_usd=100,
            max_cost_bps=45,
            bindings={k: v.binding for k, v in self.rights.items()},
            contracts={
                i.strategy_id: rollout.contract_key(i, self.s.requests[i.intent_id])
                for i in self.b.intents
            },
            routes={"BTC": identity(self.s.routes[0])},
            leverage={"BTC": 1},
            automatic_entry=True,
            automatic_graduation=False,
            automatic_demotion=False,
            allow_reopen=True,
            paused_exits=True,
        )
        proof = rollout.Evidence(
            proposal=proposal.key,
            reviewed_by="fictional-reviewer",
            reviewed_ms=now - 1,
            expires_ms=T + 3600000,
            inventory="simulation",
            backup="synthetic",
            restored="synthetic",
            trace="synthetic",
            study="synthetic",
            window_start=now - 7 * paper.DAY - 2,
            window_end=now - 2,
            monitored_ms=7 * paper.DAY,
            eligible_signals=tuple(f"sim-{n}" for n in range(25)),
            unexplained=0,
            unauthorized=0,
            duplicates=0,
            missed_stops=0,
            mismatches=0,
            prospective=True,
            preregistered=True,
            complete=True,
            engineering=True,
            economic=True,
            coverage=True,
            recovery=True,
            operator_ui=True,
            isolated_restore=True,
            rollback_compatible=True,
            audit=proposal.bindings,
            fit=proposal.bindings,
            controls=proposal.routes,
        )
        h = rollout.Handoff(
            first=self.observation(now - 60000),
            last=self.observation(now),
            prior_stopped=True,
            changing_owner=False,
        )
        cmd = self.command("arm", proposal.key, (proposal, proof, h), now)
        rollout.arm(self.c, self.w, cmd, proposal, proof, h, ACTOR, now)
        self.release = proposal
        self.control("resume", now + 1)

    def frame(
        self,
        now: int,
        *,
        candidate: str | None = None,
        buy: bool = True,
        closes: tuple[engine.CloseSignal, ...] = (),
    ) -> engine.Frame:
        self.sequence += 1
        check = self.observation(now)
        mark = health.Mark(
            identifier=f"m{self.sequence}",
            previous=f"m{self.sequence - 1}" if self.sequence > 1 else None,
            sequence=self.sequence,
            equity=check.equity,
            at_ms=now,
            flow=0,
            prices=check.marks,
            history_complete=True,
            account=self.scope,
            precision=".000001",
            cause="baseline" if self.sequence == 1 else "mark",
        )
        facts = engine.Observation(
            mark=mark,
            closes=closes,
            collateral=Collateral(
                account=self.scope,
                at_ms=now,
                equity=check.equity,
                available=check.equity,
                charged=abs(check.positions["BTC"]) * check.marks["BTC"],
                net_of_charge=False,
                complete=True,
                positions_id=identity(check.positions),
                liquidation_verified=True,
            ),
            epoch=self.w.epoch,
            positions=check.positions,
            leverage={"BTC": 1},
            feed_ok=True,
            reserve_for_protection=True,
            no_foreign_orders=True,
            routes_certified=True,
            authority_current=True,
            recovery_available=True,
            build=BUILD,
            release=self.release.key,
            cost_bps=42,
            grants=self.rights,
        )
        s = self.b.snapshot
        m = s.markets[0]
        q = Quote(
            at_ms=now,
            received_ms=now,
            bid=self.px - 2 if buy else self.px,
            ask=self.px if buy else self.px + 2,
            bid_units=10,
            ask_units=10,
        )
        market = m.model_copy(
            update={
                "mark": self.px,
                "at_ms": now,
                "quote": q,
                "upper_price": self.px * D("1.02"),
            }
        )
        snap = s.model_copy(
            update={
                "as_of_ms": now,
                "markets": (market,),
                "sources": tuple(
                    x.model_copy(update={"as_of_ms": now, "received_ms": now})
                    for x in s.sources
                ),
            }
        )
        b = seal(
            mode="rehearsal",
            run_id=f"drill-{now}",
            snapshot=snap,
            policy=self.b.policy,
            expected=STRATEGIES,
            members=(
                Member(
                    strategy_id=k,
                    outcome="candidates" if k == candidate else "no_signal",
                )
                for k in STRATEGIES
            ),
            intents=(i for i in self.b.intents if i.strategy_id == candidate),
            deadline_ms=now + 1000,
        )
        frame = engine.observe(self.c, self.w, b, self.s, facts, now)
        if not frame:
            raise Conflict("drill_reconciliation_failed")
        return frame

    def protect(self, now: int) -> None:
        book = ledger.legs(self.c, self.scope)
        if self.net:
            inventory = maintenance.Inventory(
                account=self.scope,
                asset=self.asset,
                as_of_ms=now,
                net=self.net,
                mark=self.px,
                cross=True,
                leverage=1,
                complete=True,
                independent=True,
                open_orders=(),
                stops=(),
                route=self.s.routes[0],
            )
            ticket = maintenance.protect(
                self.c,
                self.w,
                inventory,
                self.s.limits,
                self.b.policy.gap_fraction,
                now,
                method="initial",
            )
            self.c.commit()
            self.venue.service(
                self.c,
                self.w,
                self.transport.lease,
                self.transport.host,
                ticket,
                ticket.action,
                now,
            )
            self.begin()
            changed = inventory.model_copy(
                update={"stops": (ticket.action.stop,), "as_of_ms": now + 1}
            )
            if not maintenance.settle(
                self.c,
                self.w,
                ticket,
                changed,
                now + 1,
                limits=self.s.limits,
                gap=self.b.policy.gap_fraction,
            ):
                raise Conflict("drill_stop_failed")
        else:
            proof = stops.Readback(
                account=self.scope,
                asset=self.asset,
                net=0,
                observed_ms=now,
                complete=True,
                independent=True,
                stops=(),
                virtual_legs=tuple(sorted(book)),
                mark=self.px,
                replacement="flat",
            )
            stops.verify(
                self.c,
                self.w,
                proof,
                now,
                self.s.limits,
                self.s.routes[0],
                self.b.policy.gap_fraction,
            )
        if not stops.verified(self.c, self.scope, self.asset, now=now + 1):
            raise Conflict("drill_protection_failed")

    def execute(self, strategy: str, px: D, now: int, *, close: bool) -> None:
        self.px = px
        buy = (strategy == "A") != close
        frame = self.frame(now, candidate=None if close else strategy, buy=buy)
        if close:
            if len(frame.due) != 1 or frame.due[0].reason != "target":
                raise Conflict("drill_exit_missing")
            permit = exits.Permit(
                account=self.scope,
                asset=self.asset,
                authorization=self.release.key,
                expires_ms=now + 500,
                reason="target",
                continuing=True,
                increase=True,
            )
            r = exits.reserve_exit(
                self.c,
                self.w,
                frame.batch,
                frame.settings,
                frame.boundary,
                (frame.due[0].due,),
                permit,
                now,
            )
        else:
            r = engine.reserve(self.c, self.w, frame, now)
        if not r or len(r.wires) != 1:
            raise Conflict("drill_order_failed")
        wire = r.wires[0]
        boundary = frame.boundary.model_copy(update={"generation": r.generation})
        self.c.commit()
        self.transport.dispatch(
            self.c, self.w, r, boundary, now, batch=frame.batch, settings=frame.settings
        )
        self.begin()
        self.net += wire.delta
        self.cash -= wire.delta * px + FEE
        f = settle.Fill(
            trade_id=str(now),
            venue_id=identity("fake", wire.client_id),
            client_id=wire.client_id,
            intent=wire.intent,
            scope=self.scope,
            asset="BTC",
            side=wire.side,
            at_ms=now + 1,
            units=wire.units,
            price=px,
            fee=FEE,
            cash_step=".01",
        )
        if settle.fill(self.c, self.w, f, now + 1) != "filled_pending":
            raise Conflict("drill_fill_failed")
        t = settle.Terminal(
            venue_id=f.venue_id,
            client_id=f.client_id,
            intent=f.intent,
            scope=self.scope,
            status="filled",
            through_ms=now + 2,
            observed_ms=now + 2,
            total=f.units,
            trades=(f.trade_id,),
            net=self.net,
            independently_verified=True,
            complete_history=True,
        )
        if not settle.terminal(self.c, self.w, t, now + 2):
            raise Conflict("drill_terminal_failed")
        self.protect(now + 3)
        # One net funding debit, while only A is open. The second interval
        # is an equal and opposite attribution with zero exchange cash.
        if not close:
            amount = -FEE if strategy == "A" else ZERO
            if not ledger.funding(
                self.c,
                self.w,
                self.asset,
                f"fund-{now}",
                now + 5,
                now + 5,
                px,
                D(".001"),
                amount,
            ):
                raise Conflict("drill_funding_failed")
            self.cash += amount
        current = self.frame(now + 6, buy=buy)
        inventory = ledger.legs(self.c, self.scope, closed=True)
        strategy_legs = {x.spec.strategy: x for x in inventory.values()}
        report = ledger.inspect(self.c, self.scope, {"BTC": px})
        if (
            not report["matched"]
            or report["net"] != self.cash + self.net * px
            or ledger.signed(inventory, "BTC") != self.net
        ):
            raise Conflict("drill_balance_failed")
        if close:
            settle.complete_cycle(
                self.c,
                self.w,
                strategy_legs[strategy].spec.key,
                now + 7,
                funding_complete=True,
                wallet_match=True,
                exit_verified=True,
            )
        status = watch.inspect(self.c, self.scope, now + 8)
        if status["issues"]:
            raise Conflict("drill_surveillance_failed")
        protection = stops.current(self.c, self.scope, "BTC")
        self.steps.append(
            {
                "event": ("close_" if close else "open_") + strategy,
                "price": fmt(px),
                "side": wire.side,
                "size": fmt(wire.units),
                "net": fmt(self.net),
                "long": fmt(strategy_legs["A"].units),
                "short": fmt(
                    strategy_legs["B"].units if "B" in strategy_legs else ZERO
                ),
                "notional": fmt(self.net * px),
                "reduce_only": wire.reduce_only,
                "intent": wire.intent,
                "receipt": wire.evidence,
                "fee": fmt(FEE),
                "gross": fmt(report["gross"]),
                "net_pnl": fmt(report["net"]),
                "equity": fmt(START + report["net"]),
                "funding": fmt(sum((v.funding for v in inventory.values()), ZERO)),
                "margin": fmt(current.risk.get("margin")),
                "stress": fmt(current.risk.get("pool_stress")),
                "stop": fmt(protection.stop.trigger)
                if protection and protection.stop
                else None,
                "watched": status["open_legs"],
                "matched": True,
                "posture": status["posture"],
            }
        )


def run(*, long_first: bool = False) -> dict[str, Any]:
    """A sealed, fictional scenario. Neither account selection nor arbitrary orders are accepted."""
    with closing(_Rehearsal()) as d:
        d.enroll()
        d.switch()
        d.execute("A", ENTRY, T, close=False)
        d.execute("B", ENTRY, T + 20, close=False)
        d.control("pause", T + 30)
        for n, k in enumerate(("A", "B") if long_first else ("B", "A")):
            d.execute(k, D(110000 if k == "A" else 90000), T + 40 + n * 20, close=True)
        d.control("disarm", T + 80)
        cycles = rollout.cycles(d.c, d.release, T + 80)
        clean = ownership.clean(d.c, d.scope)
        if (
            not clean
            or rollout.active(d.c, d.scope)
            or cycles != 2
            or d.cash != D("19.50")
        ):
            raise Conflict("drill_not_settled")
        d.c.commit()
        return {
            "version": 1,
            "network": "simulation",
            "synthetic": True,
            "activation_allowed": False,
            "order_count": len(d.transport.sent),
            "protection_count": len(d.venue.maintenance),
            "settled_cycles": cycles,
            "disarmed": True,
            "clean": clean,
            "steps": d.steps,
            "fees": fmt(FEE * len(d.transport.sent)),
            "net_pnl": fmt(d.cash),
            "exit_first": "A" if long_first else "B",
        }


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))
