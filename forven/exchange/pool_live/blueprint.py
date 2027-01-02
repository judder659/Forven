"""Offline compiler for an *unsigned* pilot and a prospective comparison.

Inputs contain explicit operating decisions and versioned research observations.
Only dependent identifiers, duplicated fields and bar times are derived here.
This module neither reads a trading profile nor chooses policy values.
"""

from __future__ import annotations

from typing import Literal
from pydantic import StrictBool

from forven.exchange.pool_live import authority as auth, forward, signals
from forven.portfolio import pool_rollout as rollout, pool_study as study, trials
from forven.portfolio.history import Standards, DAY
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import (
    Amount,
    EntryIntent,
    Frozen,
    Fraction,
    Key,
    Millis,
    PolicySnapshot,
    Positive,
    Scope,
    Side,
    identity,
)
from forven.portfolio.pool_campaign import Registration
from forven.portfolio.pool_lifecycle import Access
from forven.portfolio.pool_models import Limits, Route, Terms
from forven.portfolio.pool_paper import PaperPolicy, Tracking
from forven.portfolio.sizing import ONE


class Application(Frozen):
    review: signals.Review
    template: EntryIntent
    terms: Terms
    directions: tuple[Side, ...]
    paper: PaperPolicy
    bound_ms: Millis
    started_ms: Millis
    drawdown_usd: Positive
    gate_revision: Key
    entry_allowed: StrictBool
    authorized_tiers: tuple[Fraction, ...]
    normal_allowed: StrictBool
    graduation_allowed: StrictBool
    demotion_allowed: StrictBool
    trial_review: auth.TrialReview | None = None


class Window(Frozen):
    mandate: Key
    incident_contact: Key
    response_plan: Key
    epoch: Millis
    change: Literal["pilot", "renew", "market", "cohort"]
    previous: auth.Digest | None
    start_ms: Millis
    expires_ms: Millis
    protect_until_ms: Millis
    min_equity: Positive
    max_equity: Positive
    max_cost_bps: Positive
    max_fee_bps: Positive
    max_loss_usd: Positive
    stress_fraction: Fraction
    automatic_entry: StrictBool
    automatic_graduation: StrictBool
    automatic_demotion: StrictBool
    allow_reopen: StrictBool
    paused_exits: StrictBool
    web_emergency_flatten: StrictBool
    atomic_replace: StrictBool
    protective_budget: Millis
    max_mark_age_ms: Millis
    max_scan_age_ms: Millis
    provision: auth.Digest


class StudyInputs(Frozen):
    revision: Key
    standards: Standards
    equity: Positive
    scan_offset_ms: Millis
    fee_bps: Amount
    adverse_fee_bps: Amount
    exit_slippage_bps: Amount
    late_ms: Millis
    min_families: Millis
    protection_ms: Millis
    cash_comparison: StrictBool
    review: Key
    sources: dict[Key, auth.Digest]
    manifest: auth.Digest
    capture_lag_ms: Millis


class MarketTerms(Frozen):
    route: Route
    leverage: Positive


class Blueprint(Frozen):
    trust: auth.Digest
    build: auth.Digest
    window: Window
    policy: PolicySnapshot
    limits: Limits
    route: Route
    leverage: Positive
    applications: tuple[Application, ...]
    study: StudyInputs
    additional_routes: tuple[MarketTerms, ...] = ()


def _candidate(
    a: Application, b: Blueprint, trust: auth.Trust, now: int
) -> auth.Candidate:
    s = b.study.standards
    w = b.window
    r = a.review
    basis = r.basis
    t = a.terms
    if (
        not a.directions
        or len(set(a.directions)) != len(a.directions)
        or a.bound_ms > s.declared_ms
        or a.started_ms > now
        or a.authorized_tiers != t.tiers
        or not t.tiers
        or not t.contract.known_ms <= a.bound_ms
        or not a.template.verified_costs
        or a.template.gate
    ):
        raise Conflict("invalid_strategy_application")
    tracking = Tracking(
        strategy=basis.strategy,
        result=basis.result,
        source=basis.source,
        engine=basis.engine,
        asset=basis.asset,
        timeframe=basis.timeframe,
        contract=identity(t.contract),
        family=a.template.family,
        pace=basis.accepted_pace,
        bound_ms=a.bound_ms,
        started_ms=a.started_ms,
        promotion_evidence=basis.binding_verified,
        policy=a.paper,
    )
    access = Access(
        scope=trust.target.account.key,
        binding=tracking.key,
        policy=identity(b.policy, b.limits),
        mandate=w.mandate,
        effective_ms=b.policy.effective_ms,
        expires_ms=b.policy.expires_ms,
        gate_revision=a.gate_revision,
        blockers=(),
        entry_allowed=a.entry_allowed,
        authorized_tiers=a.authorized_tiers,
        normal_allowed=a.normal_allowed,
        graduation_allowed=a.graduation_allowed,
        demotion_allowed=a.demotion_allowed,
    )
    c = auth.Candidate(
        tracking=tracking,
        access=access,
        template=a.template,
        terms=t,
        drawdown_usd=a.drawdown_usd,
        report_version=r.version,
        holdout=r.held_result,
        directions=a.directions,
        trial_review=a.trial_review,
    )
    # This is a review of recorded research, not an enrollment. Only the
    # observer can provide the independent current report at enrollment.
    if r.checked_ms > now or r.checked_ms < a.bound_ms:
        raise Conflict("unexpected_research_time")
    r.check(c, r.checked_ms, w.max_scan_age_ms, initial=True)
    return c


def calendar(m: auth.Mandate, s: Standards, offset: int) -> tuple[int, ...]:
    """Include even silent UTC days. Merge simultaneous bar closes deterministically."""
    if not 0 < offset < m.max_scan_age_ms:
        raise Conflict("invalid_scan_delay")
    start, end = s.evaluation_ms, s.end_ms
    times = set(range(start, end, DAY))
    for tf in sorted({c.tracking.timeframe for c in m.cohort}):
        width = forward.width(tf)
        if offset >= width:
            raise Conflict("invalid_scan_delay")
        at = forward.cutoff(start, tf)
        if at < start:
            at += width
        for bar in range(at, end, width):
            if (
                bar + offset >= end
                or len(times) >= study.MAX_SCANS
                and bar not in times
            ):
                raise Conflict("study_schedule_exceeds_bounds")
            times.add(bar)
    return tuple(t + offset for t in sorted(times))


def compile_design(
    b: Blueprint, trust: auth.Trust, build: str, now: int
) -> forward.Design:
    if b.trust != trust.key or b.build != build or b.policy.scope != trust.target.scope:
        raise Conflict("blueprint_target_changed")
    w, q = b.window, b.study
    s = q.standards
    if not s.declared_ms <= now < w.expires_ms:
        raise Conflict("blueprint_window_invalid")
    candidates = tuple(_candidate(a, b, trust, now) for a in b.applications)
    paths = (MarketTerms(route=b.route, leverage=b.leverage), *b.additional_routes)
    if len({r.route.asset for r in paths}) != len(paths):
        raise Conflict("duplicate_market")
    p = rollout.Proposal(
        network=trust.target.network,
        venue="hyperliquid_unified"
        if trust.target.account_mode == "unified"
        else "hyperliquid_cross",
        account=trust.target.account.key,
        operator=trust.operator.name,
        build=build,
        policy=identity(b.policy, b.limits),
        protection=identity(b.limits, b.policy.gap_fraction),
        bindings={c.tracking.strategy: c.tracking.key for c in candidates},
        contracts={
            c.tracking.strategy: rollout.contract_key(c.template, c.terms)
            for c in candidates
        },
        routes={r.route.asset: identity(r.route) for r in paths},
        leverage={r.route.asset: r.leverage for r in paths},
        **w.model_dump(include=set(rollout.Proposal.model_fields)),
    )
    m = auth.Mandate(
        proposal=p,
        policy=b.policy,
        limits=b.limits,
        routes=tuple(r.route for r in paths),
        cohort=candidates,
        deployment=trust.deployment,
        agent=trust.target.signer,
        **w.model_dump(include=set(auth.Mandate.model_fields)),
    )
    m.check(trust, build)
    scope = Scope(
        network="simulation",
        wallet=trust.target.account.owner,
        book="main",
        profile="pool",
    )
    template_fields = set(study.Template.model_fields) & set(Terms.model_fields)
    templates = tuple(
        study.Template(
            strategy=c.tracking.strategy,
            result=c.tracking.result,
            asset=c.tracking.asset,
            fingerprint=c.tracking.key,
            known_ms=c.tracking.bound_ms,
            **c.terms.model_dump(include=template_fields),
        )
        for c in candidates
    )
    pool = study.Study(
        revision=q.revision,
        limits=m.limits,
        routes=m.routes,
        templates=templates,
        min_families=q.min_families,
        protection_ms=q.protection_ms,
        cash_comparison=q.cash_comparison,
        minimum_balance=p.min_equity,
        maximum_balance=p.max_equity,
        cohort=m.design,
        source_manifest=q.manifest,
    )
    plan = trials.Plan(
        mode="shadow",
        standards=s,
        policy=m.policy.model_copy(update={"scope": scope}),
        initial=trials.Basis(
            equity_usd=q.equity,
            start_usd=q.equity,
            high_water_usd=q.equity,
            daily_floor_usd=q.equity * (ONE - m.limits.day_loss),
            drawdown_floor_usd=q.equity * (ONE - m.limits.drawdown),
        ),
        profiles=tuple(c.terms.contract for c in candidates),
        expected_scans=calendar(m, s, q.scan_offset_ms),
        pool=pool,
        fee_bps=q.fee_bps,
        adverse_fee_bps=q.adverse_fee_bps,
        exit_slippage_bps=q.exit_slippage_bps,
        late_ms=q.late_ms,
    )
    inputs = Registration(
        review=q.review,
        manifest=q.manifest,
        sources=q.sources,
        recorder=trust.observer.name,
        scope=scope.key,
        capture_lag_ms=q.capture_lag_ms,
    )
    d = forward.Design(mandate=m, comparison=plan, sources=inputs)
    d.check(trust, build)
    trials.prepare(plan)
    return d
