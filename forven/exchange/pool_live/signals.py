"""Observer-signed paper and scanner facts. The signer reconstructs the intent and size."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Literal

from pydantic import Field, StrictBool

from forven.exchange.pool_live.authority import Candidate, Digest, Seal
from forven.exchange.pool_live.custody import write
from forven.exchange.pool_live.facts import AccountView
from forven.exchange.pool_live.session import Session
from forven.portfolio import pool_eligibility as eligibility
from forven.portfolio import pool_engine as engine
from forven.portfolio import pool_ledger as ledger
from forven.portfolio import pool_lifecycle as life
from forven.portfolio import pool_paper as paper
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import (
    EntryIntent,
    Frozen,
    Key,
    Member,
    Market,
    Millis,
    Positive,
    Side,
    encode,
    identity,
)
from forven.portfolio.pool_models import Terms
from forven.portfolio.sizing import ONE


class Review(Frozen):
    basis: eligibility.Basis
    version: Key
    held_result: Key
    checked_ms: Millis
    dsr_required: StrictBool

    def evidence(self) -> None:
        b = self.basis
        required = {
            "execution_verified",
            "engine_fresh",
            "backtest_trades",
            "stage",
            "edge_covers_costs",
            "live_admission",
            "paper_confirmation",
            "paper_breakeven",
            "held_back",
            "execution_owner",
        }
        if b.robustness_required:
            required.add("robustness")
        if self.dsr_required:
            required.add("deflated_sharpe")
        if (
            not b.binding_verified
            or not required <= b.checks.keys()
            or b.checks.get("execution_owner") != "hold"
            or b.reasons.get("execution_owner") != "pool_owner_required"
            or any(v != "pass" for k, v in b.checks.items() if k != "execution_owner")
        ):
            raise Conflict("current_promotion_evidence_required")

    def check(self, c: Candidate, now: int, age: int, *, initial: bool = False) -> None:
        self.evidence()
        continued = c.access.gate_revision.startswith("prior-v1.")
        if (
            continued != self.version.startswith("continued-v1.")
            or continued != ("prior_research" in self.basis.checks)
            or (continued and self.version != c.report_version)
            or not self.basis.matches(c.tracking)
            or not 0 <= now - self.checked_ms <= age
            or self.held_result != c.holdout
            or initial
            and self.version != c.report_version
        ):
            raise Conflict("current_promotion_evidence_required")


class Paper(Frozen):
    packet: Digest
    session: Digest
    binding: Digest
    review: Review
    samples: tuple[paper.Sample, ...]
    fit: Literal["trial", "normal_only"]
    observed_ms: Millis

    @property
    def key(self) -> str:
        return identity("hl-paper-v1", self)


class Enrollment(Frozen):
    paper: Paper
    seal: Seal


def enroll(s: Session, signed: Enrollment) -> paper.Review:
    receipt = signed.paper
    now = s.clock()
    signed.seal.check(s.trust, "gate", receipt.key, now)
    candidate = next((c for c in s.m.cohort if c.tracking.key == receipt.binding), None)
    at = receipt.observed_ms
    if (
        not candidate
        or receipt.session != s.id
        or receipt.packet != s.key
        or not at <= signed.seal.issued_ms <= now <= at + s.m.max_scan_age_ms
        or not receipt.samples
    ):
        raise Conflict("wrong_enrollment")
    receipt.review.check(candidate, now, s.m.max_scan_age_ms, initial=True)
    b = receipt.review.basis
    gate = paper.Prerequisites(
        blockers=(),
        fit=receipt.fit,
        backtest_coverage=b.coverage,
        matching_cost_trades=b.paper_trades,
        paper_coverage=b.paper_coverage,
        min_cost_multiple=b.multiple,
        min_paper_alternative=b.alternative,
        current_policy_pass=True,
        sealed="pass",
    )
    scope = s.p.account
    with write(s.c):
        s._check(now)
        if life.get(s.c, scope, b.strategy):
            raise Conflict("already_enrolled")
        key = paper.register(s.c, scope, candidate.tracking)
        for sample in receipt.samples:
            paper.record(s.c, scope, key, sample, at)
        result = paper.review(s.c, scope, key, at, gate, commit=True)
        if result.qualified:
            life.enroll(
                s.c,
                s.writer,
                candidate.access,
                gate,
                candidate.drawdown_usd,
                now,
                reviewed_ms=at,
            )
        s.c.execute(
            "INSERT INTO hl_receipts VALUES(?,?,?)",
            (receipt.key, now, identity(signed)),
        )
    return result


class Indication(Frozen):
    """No client order fields, size, leverage, stop, selected tier or capacity flag."""

    strategy: Key
    result: Key
    asset: Key
    binding: Digest
    evaluation: Key
    bar_ms: Millis
    known_ms: Millis
    cutoff_ms: Millis
    entry: Side | None
    exit: StrictBool
    exits: dict[Side, Millis] = Field(default_factory=dict)
    reference: Positive
    atr: Positive | None = None
    review: Review | None = None
    blocked: Key | None = None


class Scan(Frozen):
    packet: Digest
    session: Digest
    account: Digest
    controls: Digest
    observed_ms: Millis
    reports: tuple[Indication, ...]
    failed: tuple[Key, ...] = ()

    @property
    def key(self) -> str:
        return identity("hl-scanner-v1", self)


class Source(Frozen):
    scan: Scan
    seal: Seal

    def validate_for(self, s: Session, now: int, *, entry: bool) -> None:
        scan = self.scan
        self.seal.check(s.trust, "signal", scan.key, now)
        if (
            scan.packet != s.key
            or scan.session != s.id
            or scan.account != s.p.account
            or not scan.observed_ms
            <= self.seal.issued_ms
            <= now
            <= scan.observed_ms + s.m.max_scan_age_ms
            or len(scan.reports) + len(scan.failed) != len(s.m.cohort)
            or ({r.strategy for r in scan.reports} | set(scan.failed))
            != set(s.p.bindings)
            or entry
            and scan.failed
        ):
            raise Conflict("scanner_roster_unverified")
        if entry and s.controls(now).generation != scan.controls:
            raise Conflict("scanner_controls_changed")
        by_id = {c.tracking.strategy: c for c in s.m.cohort}
        for r in scan.reports:
            c = by_id[r.strategy]
            if (
                r.binding != c.tracking.key
                or r.asset != c.tracking.asset
                or r.result != c.tracking.result
                or not r.bar_ms <= r.cutoff_ms <= r.known_ms <= scan.observed_ms
                or scan.observed_ms - r.known_ms > s.m.max_scan_age_ms
                or any(t > r.cutoff_ms for t in r.exits.values())
                or (
                    r.entry
                    and not r.blocked
                    and r.known_ms - r.cutoff_ms > s.m.max_scan_age_ms
                )
            ):
                raise Conflict("strategy_signal_scope_changed")
            if r.entry and entry and not r.blocked:
                if not r.review:
                    raise Conflict("scanner_gate_missing")
                r.review.check(c, now, s.m.max_scan_age_ms)


def price_terms(c: Candidate, r: Indication) -> tuple[Terms, Decimal, Decimal | None]:
    if not r.entry:
        raise Conflict("unapproved_direction")
    return relative_terms(c, r.entry, r.reference, r.atr)


def relative_terms(
    c: Candidate, side: Side, ref: Decimal, atr: Decimal | None
) -> tuple[Terms, Decimal, Decimal | None]:
    i, t = c.template, c.terms
    if side not in (c.directions or (i.side,)):
        raise Conflict("unapproved_direction")
    sign = 1 if side == "long" else -1
    if t.contract.mode == "atr":
        if atr and t.contract.atr_stop_multiplier:
            distance = atr * t.contract.atr_stop_multiplier
        elif not atr and t.atr_fallback:
            distance = ref * t.atr_fallback
        else:
            raise Conflict("atr_missing")
    else:
        distance = ref * (abs(i.stop - t.reference) / t.reference)
    target = (
        ref * (ONE + sign * abs(i.target - t.reference) / t.reference)
        if i.target
        else None
    )
    return t.model_copy(update={"reference": ref}), ref - sign * distance, target


def reconstruct(
    c: Candidate, r: Indication, v: AccountView, expires: int
) -> tuple[EntryIntent, Terms]:
    if not r.entry:
        raise Conflict("unapproved_direction")
    return order_at(
        c, v, r.entry, r.reference, r.atr, r.bar_ms, r.cutoff_ms, r.known_ms, expires
    )


def order_at(
    c: Candidate,
    v: AccountView,
    side: Side,
    ref: Decimal,
    atr: Decimal | None,
    bar: int,
    cutoff: int,
    known: int,
    expires: int,
) -> tuple[EntryIntent, Terms]:
    """Shared contract projection. Only a validated source can supply a live signal."""
    return project_order(
        c,
        v.markets[c.template.asset],
        v.taker_bps,
        v.at_ms,
        side,
        ref,
        atr,
        bar,
        cutoff,
        known,
        expires,
    )


def project_order(
    c: Candidate,
    market: Market,
    taker_bps: Decimal,
    at_ms: int,
    side: Side,
    ref: Decimal,
    atr: Decimal | None,
    bar: int,
    cutoff: int,
    known: int,
    expires: int,
) -> tuple[EntryIntent, Terms]:
    """Apply exactly the same variable size, depth and cost terms in forward and live."""
    i = c.template
    t, stop, target = relative_terms(c, side, ref, atr)
    quote = market.quote
    if (
        market.asset != i.asset
        or taker_bps < 0
        or not quote
        or not quote.actionable
        or known > at_ms
    ):
        raise Conflict("signal_quote_missing")
    scale = ref / c.terms.reference
    # Cost assumptions may worsen with price. Never credit a favorable fee estimate.
    fees = max(i.fees_per_unit * scale, market.upper_price * taker_bps * 2 / 10000)
    intent = EntryIntent.model_validate(
        {
            **i.model_dump(),
            "gate": None,
            "bar_ms": bar,
            "known_ms": known,
            "cutoff_ms": cutoff,
            "expires_ms": expires,
            "side": side,
            "ordinal": 0,
            "stop": stop,
            "target": target,
            "atr": atr,
            "atr_ms": cutoff if atr else None,
            "first_quote": quote,
            "fees_per_unit": fees,
            "funding_per_unit": i.funding_per_unit * scale,
            "slip_per_unit": i.slip_per_unit * scale,
            "worst_price": market.upper_price,
            "liquidity_units": quote.ask_units if side == "long" else quote.bid_units,
        }
    )
    return intent, t


class Inputs(Frozen):
    members: tuple[Member, ...]
    intents: tuple[EntryIntent, ...]
    requests: dict[Key, Terms]
    grants: dict[Key, life.Access]
    closes: tuple[engine.CloseSignal, ...]


def exit_at(c: Candidate, r: Indication, leg: ledger.Leg) -> int | None:
    opened = leg.opened_ms
    if (
        opened is None
        or r.bar_ms < opened
        or leg.spec.binding != r.binding
        or c.tracking.key != r.binding
    ):
        return None
    if r.exit:
        return r.bar_ms
    cutoff = r.exits.get(leg.spec.side)
    if cutoff is not None and cutoff >= opened:
        return cutoff
    rules = c.terms.contract.position_rules
    if rules and rules.exit_on_opposite and r.entry and leg.spec.side != r.entry:
        return r.bar_ms
    return None


def has_exit(s: Session, source: Source, book: dict[str, ledger.Leg]) -> bool:
    by_id = {c.tracking.strategy: c for c in s.m.cohort}
    return any(
        exit_at(by_id[r.strategy], r, leg) is not None
        for r in source.scan.reports
        for leg in book.values()
    )


def read(s: Session, v: AccountView, source: Source | None) -> Inputs:
    """A consumed bar is never re-queued by a later scan, even if capacity later improves."""
    if not s.c.in_transaction:
        raise Conflict("signal_transaction_required")
    if source is None:
        return Inputs(members=(), intents=(), requests={}, grants={}, closes=())
    now = v.at_ms
    source.validate_for(s, now, entry=False)
    by_id = {c.tracking.strategy: c for c in s.m.cohort}
    signals = []
    members = [
        Member(strategy_id=sid, outcome="failed", reason="kernel_unavailable")
        for sid in source.scan.failed
    ]
    requests = {}
    grants = {}
    closes = []
    book = ledger.legs(s.c, s.p.account)
    try:
        eligible = (
            not source.scan.failed
            and s.controls(now).generation == source.scan.controls
        )
    except (Conflict, OSError, ValueError):
        eligible = False
    for r in sorted(source.scan.reports, key=lambda x: x.strategy):
        c = by_id[r.strategy]
        spec = c.tracking
        sid = r.strategy
        owned = [leg for leg in book.values() if leg.spec.binding == spec.key]
        for leg in owned:
            trigger = exit_at(c, r, leg)
            if trigger is not None:
                prior = s.c.execute(
                    "SELECT 1 FROM pool_exits WHERE account=? AND leg_id=?",
                    (s.p.account, leg.spec.key),
                ).fetchone()
                if not prior:
                    closes.append(
                        engine.CloseSignal(
                            account=s.p.account,
                            leg=leg.spec.key,
                            binding=spec.key,
                            asset=r.asset,
                            bar_ms=trigger,
                            known_ms=r.known_ms,
                            strategy=sid,
                        )
                    )
        if not r.entry:
            members.append(Member(strategy_id=sid, outcome="no_signal"))
            continue
        key = identity(
            "observed-entry", s.p.account, sid, r.asset, spec.timeframe, r.bar_ms
        )
        row = s.c.execute(
            "SELECT digest FROM hl_receipts WHERE id=?", (key,)
        ).fetchone()
        signature = identity(r.result, r.entry, r.reference, r.atr, r.cutoff_ms)
        if row:
            if row[0] != signature:
                raise Conflict("signal_revision_conflict")
            members.append(
                Member(
                    strategy_id=sid,
                    outcome="ineligible",
                    reason="signal_already_reviewed",
                )
            )
            continue
        s.c.execute("INSERT INTO hl_receipts VALUES(?,?,?)", (key, now, signature))
        try:
            s.entry_funding()
            if not eligible or r.blocked or not r.review or owned or r.exit:
                raise Conflict(
                    r.blocked or ("position_open" if owned else "entry_not_authorized")
                )
            r.review.check(c, now, s.m.max_scan_age_ms)
            expires = min(
                source.seal.expires_ms,
                r.known_ms + s.m.max_scan_age_ms,
                r.cutoff_ms + s.m.max_scan_age_ms,
                r.review.checked_ms + s.m.max_scan_age_ms,
            )
            if expires <= now:
                raise Conflict("entry_signal_expired")
            i, t = reconstruct(c, r, v, expires)
            requests[i.intent_id] = t
            signals.append(i)
            grants[sid] = c.access
            members.append(Member(strategy_id=sid, outcome="candidates"))
        except Conflict as exc:
            members.append(
                Member(strategy_id=sid, outcome="ineligible", reason=str(exc))
            )
    return Inputs(
        members=tuple(members),
        intents=tuple(signals),
        requests=requests,
        grants=grants,
        closes=tuple(closes),
    )


def remember(c: sqlite3.Connection, frame: engine.Frame, source: Source) -> None:
    if not c.in_transaction:
        raise Conflict("signal_transaction_required")
    c.execute(
        "INSERT INTO hl_decisions VALUES(?,?,?,?)",
        (
            identity(frame),
            frame.batch.snapshot.as_of_ms,
            encode((frame.holds, frame.decisions)),
            encode(source),
        ),
    )


def confirm_frame(s: Session, frame: engine.Frame, now: int) -> None:
    s.entry_funding()
    row = s.c.execute(
        "SELECT content FROM hl_decisions WHERE id=?", (identity(frame),)
    ).fetchone()
    if not row:
        raise Conflict("decision_source_missing")
    source = Source.model_validate_json(row[0])
    source.validate_for(s, now, entry=True)
    issued = {r.strategy: r for r in source.scan.reports}
    for d in frame.decisions:
        if d.status != "accepted":
            continue
        report = issued[d.strategy]
        candidate = next(c for c in s.m.cohort if c.tracking.strategy == d.strategy)
        if (
            report.blocked
            or not report.review
            or report.exit
            or report.entry != d.side
            or frame.boundary.decisions.get(d.strategy) != candidate.access
        ):
            raise Conflict("entry_grant_changed")
        report.review.check(candidate, now, s.m.max_scan_age_ms)
