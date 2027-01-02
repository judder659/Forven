"""Detached approvals for one venue, deployment, implementation and evidence packet.

No private approval keys, role creation, key rotation or generic signing endpoint.
Reviewers sign the UTF-8 canonical message outside this process.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import sys
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import Field, StrictBool, model_validator

from forven.exchange.pool_live.transport import Target
from forven.portfolio import pool_rollout as roll
from forven.portfolio.history import Standards
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import (
    Amount,
    EntryIntent,
    Frozen,
    Key,
    Millis,
    Number,
    PolicySnapshot,
    Positive,
    encode,
    identity,
)
from forven.portfolio.pool_lifecycle import Access
from forven.portfolio.pool_models import Limits, Route, Terms
from forven.portfolio.pool_paper import DAY, Tracking
from forven.portfolio.pool_trial import TrialReview, respects_trial
from forven.portfolio.scorecard import paired_lower_bound
from forven.portfolio.sizing import ZERO

PILOT_MARKETS = 1
MIN_FORWARD_DAYS = 7
MIN_FORWARD_SIGNALS = 25

Digest = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
Signature = Annotated[str, Field(pattern="^[a-f0-9]{128}$")]
Purpose = Literal[
    "register",
    "watch",
    "settlement",
    "observations",
    "capture",
    "review",
    "mandate",
    "command",
    "signal",
    "lease",
    "display",
    "paper",
    "gate",
    "pulse",
]
Role = Literal["operator", "reviewer", "observer", "guardian", "watchdog"]
ROLE: dict[str, Role] = {
    "register": "reviewer",
    "watch": "watchdog",
    "settlement": "observer",
    "observations": "observer",
    "capture": "observer",
    "review": "reviewer",
    "mandate": "operator",
    "command": "operator",
    "signal": "observer",
    "lease": "guardian",
    "display": "observer",
    "paper": "reviewer",
    "gate": "observer",
    "pulse": "observer",
}


def build_id() -> str:
    """Bind the installed backend, interpreter and execution dependency versions."""
    root = Path(__file__).resolve().parents[2]
    files = []
    for path in sorted(root.rglob("*.py")):
        name = path.relative_to(root).as_posix()
        if name.startswith("strategies/custom/"):
            continue
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise Conflict("untrusted_build_layout")
        files.append((name, hashlib.sha256(path.read_bytes()).hexdigest()))
    versions = {
        name: importlib.metadata.version(name)
        for name in (
            "hyperliquid-python-sdk",
            "eth-account",
            "cryptography",
            "pydantic",
            "httpx",
            "websockets",
            "msgpack",
        )
    }
    return identity("forven-hl-build-v1", sys.version, files, versions)


class Principal(Frozen):
    name: Key
    public: Digest


class Trust(Frozen):
    """Provisioned out of band on the signer host, never selected by an approval."""

    target: Target
    deployment: Digest
    operator: Principal
    reviewer: Principal
    observer: Principal
    guardian: Principal
    watchdog: Principal

    @model_validator(mode="after")
    def separate(self) -> Trust:
        people = (
            self.operator,
            self.reviewer,
            self.observer,
            self.guardian,
            self.watchdog,
        )
        if len({v.name for v in people}) != len(people) or len(
            {v.public for v in people}
        ) != len(people):
            raise ValueError("separate_principals_required")
        return self

    @property
    def key(self) -> str:
        return identity("forven-hl-trust-v1", self)


def message(
    trust: Trust, purpose: Purpose, subject: str, issued: int, expires: int
) -> bytes:
    return encode(
        ["forven-hl-approval-v1", trust.key, purpose, subject, issued, expires]
    ).encode()


class Seal(Frozen):
    issued_ms: Millis
    expires_ms: Millis
    signature: Signature

    def check(self, trust: Trust, purpose: Purpose, subject: str, at: int) -> None:
        if not self.issued_ms <= at < self.expires_ms:
            raise Conflict("approval_not_current")
        key = Ed25519PublicKey.from_public_bytes(
            bytes.fromhex(getattr(trust, ROLE[purpose]).public)
        )
        try:
            key.verify(
                bytes.fromhex(self.signature),
                message(trust, purpose, subject, self.issued_ms, self.expires_ms),
            )
        except (InvalidSignature, ValueError):
            raise Conflict("approval_signature_invalid") from None


class Candidate(Frozen):
    """Static reviewed inputs. The scanner supplies only time-specific market and signal facts."""

    tracking: Tracking
    access: Access
    template: EntryIntent
    terms: Terms
    drawdown_usd: Positive
    report_version: Key
    holdout: Key
    directions: tuple[Literal["long", "short"], ...] = ()
    trial_review: TrialReview | None = None

    def check(self, p: roll.Proposal, policy: PolicySnapshot) -> None:
        spec, i, t, a = self.tracking, self.template, self.terms, self.access
        continued = a.gate_revision.startswith("prior-v1.")
        if (
            continued != self.report_version.startswith("continued-v1.")
            or self.trial_review is not None
            and not continued
            or continued
            and (
                not a.authorized_tiers
                or not respects_trial(self, a.authorized_tiers[0], allowed=True)
            )
            or t.partial_exits
            or not t.tiers
            or not i.verified_costs
            or i.gate
            or i.sizing_mode != t.contract.mode
            or t.contract.key != (i.strategy_id, i.result_revision)
            or len(set(self.directions)) != len(self.directions)
            or p.leverage.get(i.asset) not in (t.compatible_leverages or (i.leverage,))
            or i.strategy_cap_usd * 100 % 1 != 0
            or (t.contract.position_rules and t.contract.position_rules.max_holding_ms)
            or self.directions
            and i.side not in self.directions
            or not spec.promotion_evidence
            or spec.key != a.binding
            or spec.key != p.bindings.get(spec.strategy)
            or not i.source == "scanner"
            or i.scope != policy.scope
            or (spec.strategy, spec.asset, spec.result, spec.timeframe, spec.family)
            != (i.strategy_id, i.asset, i.result_revision, i.timeframe, i.family)
            or i.asset not in p.routes
            or i.cost_revision != policy.cost_revision
            or spec.contract != identity(t.contract)
            or not t.contract.position_rules
            or roll.contract_key(i, t) != p.contracts.get(spec.strategy)
            or t.stage != "select"
            or t.consent_id
            or t.pinned
            or t.closes
            or a.migrated_normal
            or (a.scope, a.mandate, a.policy) != (p.account, p.mandate, p.policy)
            or not a.entry_allowed
            or a.blockers
            or not a.effective_ms <= p.start_ms < p.expires_ms <= a.expires_ms
            or a.authorized_tiers != t.tiers
            or a.graduation_allowed
            and not p.automatic_graduation
            or a.demotion_allowed
            and not p.automatic_demotion
        ):
            raise Conflict("cohort_outside_mandate")


class Mandate(Frozen):
    proposal: roll.Proposal
    policy: PolicySnapshot
    limits: Limits
    routes: tuple[Route, ...]
    cohort: tuple[Candidate, ...]
    max_fee_bps: Positive
    max_mark_age_ms: Millis
    max_scan_age_ms: Millis
    # The signer refuses to accept a different deployment, backup or exit procedure.
    deployment: Digest
    agent: Digest
    provision: Digest
    protect_until_ms: Millis
    # A finite authority for existing reduce-only work survives entry expiry.
    protective_budget: Millis
    atomic_replace: StrictBool
    web_emergency_flatten: StrictBool = False

    @property
    def design(self) -> str:
        p = self.proposal
        return identity(
            "hl-study-scope-v3",
            p.venue,
            self.agent,
            self.deployment,
            self.atomic_replace,
            self.protective_budget,
            p.operator,
            p.network,
            p.account,
            p.build,
            p.policy,
            p.contracts,
            [
                (
                    c.directions,
                    c.trial_review,
                    c.template,
                    c.terms,
                )
                for c in self.cohort
            ],
            p.routes,
            p.leverage,
            p.bindings,
            p.protection,
            p.min_equity,
            p.max_equity,
            p.max_loss_usd,
            p.stress_fraction,
            p.max_cost_bps,
            p.allow_reopen,
            p.paused_exits,
            self.web_emergency_flatten,
            p.automatic_entry,
            p.automatic_graduation,
            p.automatic_demotion,
            p.reservation,
            self.max_fee_bps,
            self.max_mark_age_ms,
            self.max_scan_age_ms,
            [
                (
                    c.tracking,
                    c.access.authorized_tiers,
                    c.access.normal_allowed,
                    c.access.graduation_allowed,
                    c.access.demotion_allowed,
                    c.access.gate_revision,
                    c.holdout,
                    c.drawdown_usd,
                )
                for c in self.cohort
            ],
        )

    def carries(self, old: roll.Proposal, design: str) -> bool:
        """Renew exactly or reconstruct the registered incumbent scope before expansion."""
        if self.proposal.change == "renew":
            return self.design == design
        if not roll.additive_scope(
            old,
            self.proposal,
            {c.tracking.strategy: c.tracking.asset for c in self.cohort},
        ):
            return False
        prior = self.model_copy(
            update={
                "proposal": old,
                "routes": tuple(r for r in self.routes if r.asset in old.routes),
                "cohort": tuple(
                    c for c in self.cohort if c.tracking.strategy in old.bindings
                ),
            }
        )
        return prior.design == design

    def check(self, trust: Trust, build: str) -> None:
        p, t, s, limits = self.proposal, trust.target, self.policy, self.limits
        if (
            p.network != t.network
            or p.venue
            != (
                "hyperliquid_unified"
                if t.account_mode == "unified"
                else "hyperliquid_cross"
            )
            or p.account != t.account.key
            or self.agent != t.signer
            or p.operator != trust.operator.name
            or trust.deployment != self.deployment
            or p.build != build
            or p.epoch < 2
            or not p.automatic_entry
            or s.scope != t.scope
            or not s.approval
            or not s.effective_ms <= p.start_ms < p.expires_ms <= s.expires_ms
            or not p.expires_ms < self.protect_until_ms
            or not 0 < self.max_mark_age_ms <= min(1000, s.max_age_ms)
            or not 0 < self.max_scan_age_ms <= 60_000
            or self.protective_budget < 3
            or not self.atomic_replace
            or s.require_slots
            or not s.gross_fallback
            or p.protection != identity(limits, s.gap_fraction)
            or p.policy != identity(s, limits)
            or limits.total > p.stress_fraction
            or p.network == "mainnet"
            and (limits.initial > Decimal(".01") or limits.total > Decimal(".01"))
            or limits.day_loss > Decimal(".03")
            or limits.drawdown > Decimal(".05")
            or p.routes != {r.asset: identity(r) for r in self.routes}
            or len(p.routes) != len(self.routes)
            or p.change not in ("pilot", "renew", "market", "cohort")
            or p.change == "pilot"
            and len(self.routes) != PILOT_MARKETS
            or p.change == "market"
            and len(self.routes) <= PILOT_MARKETS
            or {c.tracking.asset for c in self.cohort} != set(p.routes)
            or any(p.leverage.get(r.asset) is None for r in self.routes)
            or p.stress_fraction > Decimal(".01")
            or p.reservation is not None
            or len(p.bindings) != len(self.cohort)
            or set(p.bindings) != {c.tracking.strategy for c in self.cohort}
            or any(
                not (
                    r.margin_supported
                    and (
                        r.cross
                        or (t.account_mode == "unified" and p.leverage[r.asset] == 1)
                    )
                    and r.protection_verified
                    and r.recovery_verified
                    and r.partial_recovery
                )
                or p.leverage[r.asset] > min(r.max_leverage, limits.leverage)
                or p.allow_reopen
                and not r.can_reopen
                for r in self.routes
            )
        ):
            raise Conflict("invalid_venue_mandate")
        for candidate in self.cohort:
            candidate.check(p, s)
            i = candidate.template
            if not any(
                i.asset == r.asset and i.metadata_revision == r.revision
                for r in self.routes
            ):
                raise Conflict("cohort_metadata_changed")


class Protocol(Frozen):
    design: Digest
    standards: Standards
    schedule: Digest
    expected_by_day: tuple[Millis, ...]
    campaign: Digest
    source: Digest
    min_families: Millis
    cash_benchmark: StrictBool

    @property
    def key(self) -> str:
        return identity("hl-prospective-v1", self)


class SessionDay(Frozen):
    day: Millis
    # USD after actual transaction costs. Recurring operating costs enter below.
    candidate: Number
    incumbent: Number
    adverse_candidate: Number
    adverse_incumbent: Number
    cash: Number
    expected: Millis
    observed: Millis
    regime: Key
    source: Digest


class Results(Frozen):
    protocol: Digest
    source: Literal["prospective_hl"]
    archive: Digest
    trace: Digest
    signals: tuple[Digest, ...]
    days: tuple[SessionDay, ...]
    peak_holding_ms: Millis
    families: dict[Key, Number]
    fills: Millis
    benchmark_fills: Millis
    adverse_benchmark_fills: Millis
    adverse_fills: Millis
    settled: Millis
    participation: Amount
    worst_drawdown: Amount
    tail_loss_usd: Amount
    p95_latency_ms: Millis
    shortfall_bps: Number
    max_stop_ms: Millis
    faults: tuple[Key, ...]

    @property
    def key(self) -> str:
        return identity("hl-forward-result-v1", self)

    def check(self, declaration: Protocol, e: roll.Evidence) -> None:
        s = declaration.standards
        if (
            e.study != self.key
            or self.trace != e.trace
            or e.eligible_signals != self.signals
            or (s.evaluation_ms, s.end_ms) != (e.window_start, e.window_end)
            or e.monitored_ms != s.end_ms - s.evaluation_ms
        ):
            raise Conflict("prospective_evidence_incomplete")
        self.assess(declaration)

    def assess(self, declaration: Protocol) -> None:
        s = declaration.standards
        days = self.days
        if (
            self.protocol != declaration.key
            or len(set(self.signals)) != len(self.signals)
            or s.primary != "pool"
            or s.benchmark != "strict"
            or s.evaluation_ms % DAY
            or s.end_ms % DAY
            or tuple(d.day for d in days)
            != tuple(range(s.evaluation_ms // DAY, s.end_ms // DAY))
            or len(days) < max(MIN_FORWARD_DAYS, s.block_days * s.min_blocks)
            or tuple(d.expected for d in days) != declaration.expected_by_day
            or s.benchmark_tolerance_ms is None
            or declaration.cash_benchmark
            and s.comparisons < 2
            or len(self.signals) < MIN_FORWARD_SIGNALS
            or self.settled > self.fills
            or self.fills > len(self.signals)
            or self.adverse_fills > len(self.signals)
            or any(d.regime == "unknown" for d in days)
            or self.peak_holding_ms > s.block_days * DAY
            or len({d.regime for d in days}) < s.min_regimes
            or len({d.source for d in days}) != len(days)
            or any(not d.expected or d.observed != d.expected for d in days)
            or len(self.families) < declaration.min_families
            or not declaration.min_families
            or not min(self.fills, self.adverse_fills, self.settled)
            or not min(self.benchmark_fills, self.adverse_benchmark_fills)
            and (
                not declaration.cash_benchmark
                or self.benchmark_fills != self.adverse_benchmark_fills
                or any(d.incumbent or d.adverse_incumbent for d in days)
            )
            or self.faults
            or not s.min_participation <= self.participation <= 1
            or self.worst_drawdown > s.max_drawdown
            or self.tail_loss_usd > s.max_tail_loss_usd
            or self.p95_latency_ms > s.max_p95_latency_ms
            or self.shortfall_bps > s.max_shortfall_bps
            or self.max_stop_ms > 10_000
        ):
            raise Conflict("prospective_evidence_incomplete")
        cash = not self.benchmark_fills and declaration.cash_benchmark
        cost = s.operating_cost_usd_per_day
        diff = tuple(
            d.candidate - cost - (d.cash if cash else d.incumbent) for d in days
        )
        stress = tuple(
            d.adverse_candidate - cost - (d.cash if cash else d.adverse_incumbent)
            for d in days
        )
        lower = paired_lower_bound(diff, s.block_days, comparisons=s.comparisons)
        if (
            lower is None
            or lower <= s.min_daily_gain_usd
            or sum(diff, ZERO) - max(diff) <= s.min_daily_gain_usd * (len(days) - 1)
            or sum(stress, ZERO) <= s.min_daily_gain_usd * len(days)
            or min(
                sum((d.candidate - cost - d.cash for d in days), ZERO),
                sum((d.adverse_candidate - cost - d.cash for d in days), ZERO),
            )
            <= ZERO
        ):
            raise Conflict("economic_threshold_not_met")


class Certification(Frozen):
    """References to independently retained test, recovery and cutover records."""

    network: Literal["mainnet", "testnet"]
    deployment: Digest
    owner: Digest
    build: Digest
    inventory: Digest
    remote_backup: Digest
    restore: Digest
    compatibility: Digest
    prior_revocation: Digest
    sole_custody: Digest
    response_drill: Digest
    scope: Digest
    routes: dict[Key, dict[Key, Digest]]
    unresolved: tuple[Key, ...]
    checked_ms: Millis
    expires_ms: Millis

    def check(self, m: Mandate, e: roll.Evidence, now: int) -> None:
        p = m.proposal
        required = {
            "ioc_buy",
            "ioc_sell",
            "partial",
            "stop_long",
            "stop_short",
            "atomic_modify",
            "stop_trigger",
            "flat_cancel",
            "minimum_recovery",
            "gap_reduction",
            "timeout",
            "restart",
            "funding",
        }
        if p.venue == "hyperliquid_unified":
            required.update(
                (
                    "unified_collateral",
                    "other_dexes",
                    "mode_change",
                    "unified_settlement",
                )
            )
        per_market = {}
        for route in m.routes:
            checks = set(required)
            checks.add("cross_margin" if route.cross else "isolated_margin")
            if not route.cross and (
                not route.isolated_proof
                or self.routes.get(route.asset, {}).get("isolated_margin")
                != route.isolated_proof
            ):
                raise Conflict("venue_certification_missing")
            per_market[route.asset] = checks
            # Both sides must prove that the exact residual can be protected,
            # then completely closed using a reduce-only IOC at this lot count.
            for lots in route.residual_lots:
                checks.update(
                    f"residual_{action}_{side}_{lots}"
                    for side in ("buy", "sell")
                    for action in ("stop", "ioc")
                )
        if p.allow_reopen:
            required.update(
                ("net_flat", "reopen_long", "reopen_short", "staged_reversal")
            )
        if (
            self.network != p.network
            or self.deployment != m.deployment
            or self.owner != p.account
            or self.build != p.build
            or self.scope != m.design
            or self.unresolved
            or self.inventory != e.inventory
            or self.remote_backup != e.backup
            or self.restore != e.restored
            or not self.checked_ms <= e.reviewed_ms <= now < self.expires_ms
            or set(self.routes) != set(p.routes)
            or any(
                not (required | per_market[asset]) <= set(q)
                for asset, q in self.routes.items()
            )
        ):
            raise Conflict("venue_certification_missing")


class Packet(Frozen):
    mandate: Mandate
    declaration: Protocol
    registration: Seal
    study: Results
    observed: Seal
    certification: Certification
    evidence: roll.Evidence

    @property
    def key(self) -> str:
        return identity("hl-cutover-packet-v1", self)

    def validate_evidence(self, trust: Trust, build: str, now: int) -> None:
        a = self
        m, e = a.mandate, a.evidence
        p = m.proposal
        s = a.declaration.standards
        m.check(trust, build)
        e.check(p, now)
        a.registration.check(trust, "register", a.declaration.key, s.evaluation_ms)
        a.observed.check(trust, "observations", a.study.key, e.reviewed_ms)
        if (
            a.declaration.design != m.design
            or e.reviewed_by != trust.reviewer.name
            or not s.declared_ms <= a.registration.issued_ms < s.evaluation_ms
            or not e.window_end <= a.observed.issued_ms <= e.reviewed_ms <= now
            or e.window_end > p.start_ms
            or now >= m.protect_until_ms
            or min(a.certification.expires_ms, e.expires_ms) < p.expires_ms
        ):
            raise Conflict("unverified_release_chain")
        a.study.check(a.declaration, e)
        a.certification.check(m, e, now)


class Reviewed(Frozen):
    packet: Packet
    review: Seal

    def check(self, trust: Trust, build: str, now: int) -> None:
        self.review.check(trust, "review", self.packet.key, now)
        self.packet.validate_evidence(trust, build, now)
        if (
            self.review.issued_ms < self.packet.evidence.reviewed_ms
            or self.review.expires_ms < self.packet.mandate.protect_until_ms
        ):
            raise Conflict("unverified_release_review")


class Approved(Reviewed):
    operator: Seal

    def check(self, trust: Trust, build: str, now: int) -> None:
        super().check(trust, build, now)
        self.operator.check(
            trust, "mandate", identity(self.packet.key, self.review), now
        )
        if (
            self.operator.issued_ms < self.review.issued_ms
            or self.operator.expires_ms < self.packet.mandate.protect_until_ms
        ):
            raise Conflict("unverified_release_chain")
