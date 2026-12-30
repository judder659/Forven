"""One serialized event loop. Reconcile, protect, service exits, then consider a fresh scan."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from forven.exchange.pool_live import coverage, journal, reconcile, signals
from forven.exchange.pool_live.collect import Collector, Cut
from forven.exchange.pool_live.custody import write
from forven.exchange.pool_live.gateway import Dispatch, Gateway, Outcome
from forven.exchange.pool_live.session import Session
from forven.portfolio import ownership
from forven.portfolio import pool_engine as engine, pool_exits, pool_ledger as ledger
from forven.portfolio import (
    pool_orders,
    pool_protection as stops,
    pool_rollout,
    pool_settle,
)
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import PortfolioSnapshot, Source, identity
from forven.portfolio.pool_models import Settings
from forven.portfolio.snapshot import REQUIRED_SOURCES, seal


@dataclass(frozen=True)
class Step:
    cut: Cut
    frame: engine.Frame | None
    repairs: tuple[str, ...]
    outcome: Outcome | None = None


def _frame(
    s: Session,
    cut: Cut,
    source: signals.Source | None,
    inputs: signals.Inputs,
    flow: Decimal | None,
) -> engine.Frame | None:
    w, c = s.writer, s.c
    v = cut.view
    now = v.at_ms
    row = ownership.authorize(c, w, now)
    try:
        s.authority(now, growth=True)
        authorized = v.taker_bps <= s.m.max_fee_bps
    except (Conflict, ValueError, OSError):
        authorized = False
    mark = reconcile.mark(s, cut, flow)
    src = tuple(
        Source(
            name=k,
            as_of_ms=min(v.started_ms, cut.through_ms),
            received_ms=now,
            revision=identity(k, v.key, s.key, source.scan.key if source else None),
        )
        for k in sorted(REQUIRED_SOURCES)
    )
    snap = PortfolioSnapshot(
        scope=s.m.policy.scope,
        as_of_ms=now,
        generation=row["generation"],
        equity_usd=mark.equity,
        start_usd=mark.equity,
        high_water_usd=mark.equity,
        daily_floor_usd=0,
        drawdown_floor_usd=0,
        halted=row["state"] == "halted",
        reconciled=True,
        exits_verified=True,
        sources=src,
        markets=tuple(v.markets[k] for k in sorted(v.markets)),
        positions=(),
        exposures=(),
        correlation_known=False,
    )
    batch = seal(
        mode="mandated",
        run_id=identity("hl-batch", w.account, s.id, now, v.key),
        snapshot=snap,
        policy=s.m.policy,
        expected=s.p.bindings if source else (),
        members=inputs.members,
        intents=inputs.intents,
        deadline_ms=v.started_ms + s.m.max_mark_age_ms,
    )
    settings = Settings(limits=s.m.limits, routes=s.m.routes, requests=inputs.requests)
    facts = engine.Observation(
        mark=mark,
        epoch=w.epoch,
        positions=v.positions,
        leverage=v.leverage,
        feed_ok=True,
        reserve_for_protection=v.remaining
        >= s.m.protective_budget + len(inputs.intents),
        no_foreign_orders=True,
        routes_certified=s.packet.certification.expires_ms > now,
        authority_current=authorized,
        recovery_available=s.m.protect_until_ms > now,
        build=s.build,
        release=s.release,
        cost_bps=v.taker_bps * 2,
        grants=inputs.grants,
        collateral=v.collateral,
        closes=inputs.closes,
    )
    frame = engine.observe(c, w, batch, settings, facts, now)
    if frame and source:
        signals.remember(c, frame, source)
    return frame


def _cycles(s: Session, cut: Cut) -> None:
    c, w = s.c, s.writer
    if ownership.pending(c, w.account):
        return
    closed = c.execute(
        """SELECT l.leg_id,l.asset FROM pool_legs l WHERE l.account=? AND l.closed_ms IS NOT NULL
        AND l.closed_ms<=? AND NOT EXISTS(SELECT 1 FROM pool_cycles t WHERE
            t.scope=l.account AND t.cycle_id=l.leg_id) ORDER BY l.closed_ms,l.leg_id""",
        (w.account, cut.through_ms),
    ).fetchall()
    for leg, asset in closed:
        if stops.verified(c, w.account, asset):
            pool_settle.complete_cycle(
                c,
                w,
                leg,
                cut.view.at_ms,
                funding_complete=reconcile.funding_complete(s, leg, asset),
                wallet_match=True,
                exit_verified=True,
            )


def _exit(
    s: Session, frame: engine.Frame, now: int, *, reduce_asset: str | None = None
) -> pool_orders.Reservation | None:
    c, w = s.c, s.writer
    owner = ownership.authorize(c, w, now)
    book = ledger.legs(c, w.account)
    if owner["state"] == "halted" or not book or ownership.pending(c, w.account):
        return None
    if owner["state"] == "flatten":
        for asset in sorted(s.p.routes):
            net = ledger.signed(book, asset)
            if not net:
                continue
            remaining = abs(net)
            reductions = []
            for k, x in sorted(book.items()):
                if x.spec.asset == asset and remaining and x.signed * net > 0:
                    owed = c.execute(
                        "SELECT due_ms,units FROM pool_exits WHERE account=? AND leg_id=?",
                        (w.account, k),
                    ).fetchone()
                    qty = min(remaining, x.units)
                    if owed and qty > Decimal(owed[1]):
                        raise Conflict("flatten_ownership_conflict")
                    reductions.append(
                        pool_orders.Due(
                            leg=k,
                            due_ms=owed[0] if owed else now,
                            units=Decimal(owed[1]) if owed else qty,
                        )
                    )
                    remaining -= qty
            due = tuple(reductions)
            reason = "flatten"
            break
        else:
            return None
    elif reduce_asset:
        # When an emergency trigger is already through the mark, an ordinary
        # replacement cannot protect us. Match only obligations already due
        # on the exposed side. Never create a discretionary exit or reversal.
        asset = reduce_asset
        net = ledger.signed(book, asset)
        matching = tuple(
            e
            for e in frame.due
            if e.asset == asset and book[e.due.leg].signed * net > 0
        )
        due = tuple(e.due for e in matching)
        qty = sum((x.units for x in due), Decimal(0))
        if not net or qty < abs(net) or qty > abs(net) and not s.p.allow_reopen:
            return None
        reason = matching[0].reason
    elif frame.due:
        priority = frame.due[0]
        asset = priority.asset
        sign = book[priority.due.leg].spec.sign
        due = tuple(
            e.due
            for e in frame.due
            if e.asset == asset and book[e.due.leg].spec.sign == sign
        )
        reason = priority.reason
    else:
        return None
    deadline = min(frame.batch.deadline_ms, s.m.protect_until_ms)
    permit = pool_exits.Permit(
        account=w.account,
        asset=asset,
        authorization=identity(s.release, s.id, due, reason),
        expires_ms=deadline,
        reason=reason,
        continuing=s.p.paused_exits,
        increase=s.p.allow_reopen and reduce_asset is None,
    )
    return pool_exits.reserve_exit(
        c, w, frame.batch, frame.settings, frame.boundary, due, permit, now
    )


class Coordinator:
    def __init__(
        self, session: Session, collector: Collector, gateway: Gateway
    ) -> None:
        if gateway.s is not session or gateway.collector is not collector:
            raise Conflict("mismatched_service")
        self.s = session
        self.collector = collector
        self.gateway = gateway

    def inspect(self, *, urgent: bool = False, recovery: bool = False) -> Cut:
        s = self.s
        s._check(s.clock())
        owned = journal.owned(s.c)
        return self.collector.observe(
            owned,
            tuple(owned),
            reconcile.since(s),
            urgent=urgent,
            recovery=recovery,
            age=s.m.max_mark_age_ms,
        )

    def evaluate(self, cut: Cut, source: signals.Source | None = None) -> Step:
        s = self.s
        with write(s.c):
            flow = reconcile.accept(s, cut)
            repairs = coverage.refresh(s, cut)
            # A revised or invalid optional scan must never roll back venue fills,
            # protective readback or cash reconciliation. Discard *all* consumed
            # signals from this batch together. Ledger failures still propagate.
            if source:
                s.c.execute("SAVEPOINT scanner_inputs")
                try:
                    inputs = signals.read(s, cut.view, source)
                except (ValueError, ArithmeticError):
                    s.c.execute("ROLLBACK TO scanner_inputs")
                    ownership.advance(
                        s.c,
                        s.writer,
                        cut.view.at_ms,
                        incident="scanner_receipt_invalid",
                    )
                    source = None
                finally:
                    s.c.execute("RELEASE scanner_inputs")
            if not source:
                inputs = signals.read(s, cut.view, None)
            frame = _frame(s, cut, source, inputs, flow)
            if frame and frame.boundary.runtime and not repairs:
                _cycles(s, cut)
            journal.audit(
                s.c,
                cut.view.at_ms,
                "account_observed",
                {
                    "view": cut.view.key,
                    "through": cut.through_ms,
                    "repairs": repairs,
                    "holds": frame.holds if frame else ("account_not_reconciled",),
                },
            )
        return Step(cut, frame, repairs)

    def next_job(self, step: Step) -> Dispatch | None:
        s = self.s
        cut, frame = step.cut, step.frame
        now = s.clock()
        cut.current(now, s.m.max_mark_age_ms)
        with write(s.c):
            owner = ownership.authorize(s.c, s.writer, now)
            if owner["state"] == "halted":
                return None
            if step.repairs:
                asset = step.repairs[0]
                if coverage.unreachable(s, cut, asset):
                    if (
                        not frame
                        or not owner["incident"]
                        or owner["generation"] != frame.boundary.generation
                    ):
                        return None
                    req = _exit(s, frame, now, reduce_asset=asset)
                    if not req:
                        return None
                    if (
                        len(req.wires) != 1
                        or not req.wires[0].reduce_only
                        or req.wires[0].asset != asset
                        or req.wires[0].delta != -cut.view.positions[asset]
                    ):
                        raise Conflict("unverified_gap_reduction")
                    journal.audit(
                        s.c,
                        now,
                        "gap_reduction",
                        {
                            "asset": asset,
                            "intent": req.wires[0].intent,
                            "cut": cut.view.key,
                        },
                    )
                    return Dispatch(cut, frame, req)
                return Dispatch(cut, service=coverage.plan(s, cut, asset))
            if not frame or owner["generation"] != frame.boundary.generation:
                return None
            if frame.due or owner["state"] == "flatten":
                req = _exit(s, frame, now)
                return Dispatch(cut, frame, req) if req else None
            if (
                owner["state"] != "running"
                or owner["incident"]
                or frame.holds
                or not any(d.status == "accepted" for d in frame.decisions)
            ):
                return None
            signals.confirm_frame(s, frame, now)
            return Dispatch(cut, frame, engine.reserve(s.c, s.writer, frame, now))

    def act(self, job: Dispatch) -> Outcome:
        s = self.s
        try:
            return self.gateway.dispatch(job)
        except (Conflict, ValueError, OSError):
            # Only an uncommitted-to-send reservation is eligible for release.
            with write(s.c):
                if job.request:
                    for item in job.request.wires:
                        row = pool_orders.order(s.c, s.p.account, item.intent)
                        if row["state"] == "reserved" and row["sent_ms"] is None:
                            pool_orders.unsent(
                                s.c, s.writer, item.intent, s.clock(), "pre_sign_change"
                            )
                if (
                    job.service
                    and not s.c.execute(
                        "SELECT 1 FROM hl_attempts WHERE ticket=?", (job.service.key,)
                    ).fetchone()
                ):
                    # No submission may be inferred from an expired preflight ticket.
                    if not s.anchor.execute(
                        "SELECT 1 FROM claims WHERE effect=?", (job.service.key,)
                    ).fetchone():
                        s.c.execute(
                            "UPDATE pool_effects SET settled_ms=?,outcome='withheld' WHERE effect_id=?",
                            (s.clock(), job.service.key),
                        )
                        ownership.advance(
                            s.c, s.writer, s.clock(), incident="maintenance_not_sent"
                        )
            raise

    def needs_reopen_check(self) -> bool:
        """Require all reference data for a possible net increase, even on an exit."""
        s = self.s
        row = s.c.execute(
            "SELECT state FROM pool_owners WHERE account=?", (s.p.account,)
        ).fetchone()
        if not row or row[0] not in ("paused", "running") or not s.p.allow_reopen:
            return False
        book = ledger.legs(s.c, s.p.account)
        if not (
            {x.spec.asset for x in book.values() if x.signed > 0}
            & {x.spec.asset for x in book.values() if x.signed < 0}
        ):
            return False
        # First settle outstanding IOC orders and prove protection. Even if
        # the venue removes the old stop at flat, a limited read will not
        # authorize reopening. The next loop must obtain a full cut.
        return not s.c.execute(
            "SELECT 1 FROM pool_orders WHERE account=? AND terminal_ms IS NULL LIMIT 1",
            (s.p.account,),
        ).fetchone()

    def once(
        self, source: signals.Source | None = None, *, urgent: bool = False
    ) -> Step:
        # The fresh account and full order/fill history are always required.
        # Only risk-increasing actions need new fees, rate and instrument discovery.
        wants_entry = bool(source and any(x.entry for x in source.scan.reports))
        offset = self.needs_reopen_check()
        # Handoff requires a full observation even without a strategy signal.
        # Once armed, recovery cuts stay available for urgent maintenance.
        handoff = not urgent and not pool_rollout.active(self.s.c, self.s.p.account)
        step = self.evaluate(
            self.inspect(
                urgent=urgent, recovery=not (handoff or wants_entry or offset)
            ),
            source,
        )
        job = self.next_job(step)
        return Step(step.cut, step.frame, step.repairs, self.act(job)) if job else step
