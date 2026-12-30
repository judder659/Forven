"""Seal the roster, freeze as-of information and reject inconsistent books."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal

from forven.portfolio.models import (
    Batch,
    EntryIntent,
    Member,
    Mode,
    PolicySnapshot,
    PortfolioSnapshot,
)
from forven.portfolio.sizing import ZERO

REQUIRED_SOURCES = frozenset(
    {"account", "positions", "orders", "protection", "roster", "limits", "metadata"}
)


def seal(
    *,
    mode: Mode,
    run_id: str,
    snapshot: PortfolioSnapshot,
    policy: PolicySnapshot,
    expected: Iterable[str],
    members: Iterable[Member],
    intents: Iterable[EntryIntent],
    deadline_ms: int,
) -> Batch:
    """Drop exact duplicates but reject changed terms for the same business event."""
    unique: dict[str, EntryIntent] = {}
    for candidate in intents:
        old = unique.setdefault(candidate.intent_id, candidate)
        if old != candidate:
            raise ValueError("conflicting_intent")
    reports: dict[str, Member] = {}
    for member in members:
        if reports.setdefault(member.strategy_id, member) != member:
            raise ValueError("conflicting_member")
    return Batch(
        mode=mode,
        run_id=run_id,
        snapshot=snapshot,
        policy=policy,
        expected=tuple(sorted(set(expected))),
        members=tuple(reports[key] for key in sorted(reports)),
        intents=tuple(unique[key] for key in sorted(unique)),
        deadline_ms=deadline_ms,
    )


def issues(batch: Batch) -> tuple[str, ...]:
    """Any unknown wallet-level input is a global hold. Never substitute a zero balance."""
    s, policy = batch.snapshot, batch.policy
    reasons = set(s.issues)
    if s.scope != policy.scope or any(i.scope != s.scope for i in batch.intents):
        reasons.add("scope_changed")
    if s.scope.network == "unknown" or s.scope.wallet == "unknown":
        reasons.add("account_unknown")
    if s.as_of_ms >= batch.deadline_ms:
        reasons.add("batch_expired")
    if not policy.effective_ms <= s.as_of_ms < policy.expires_ms:
        reasons.add("policy_changed")
    if not policy.approval or not policy.reference_fraction or not policy.reference_usd:
        reasons.add("policy_missing")
    if s.halted:
        reasons.add("trading_halted")
    if not s.reconciled:
        reasons.add("reconciliation_pending")
    if not s.exits_verified:
        reasons.add("protection_unknown")
    if not s.correlation_known and not policy.gross_fallback:
        reasons.add("correlation_unknown")
    if policy.require_slots and s.free_slots is None:
        reasons.add("slot_status_unknown")
    names = {source.name for source in s.sources}
    if not REQUIRED_SOURCES <= names or len(s.sources) != len(names):
        reasons.add("book_unavailable")
    for source in s.sources:
        if not source.as_of_ms <= source.received_ms <= s.as_of_ms:
            reasons.add("clock_inconsistent")
        if s.as_of_ms - source.as_of_ms > policy.max_age_ms:
            reasons.add("stale_" + source.name)
    reported = {m.strategy_id for m in batch.members}
    candidates = {m.strategy_id for m in batch.members if m.outcome == "candidates"}
    if (
        reported != set(batch.expected)
        or len(reported) != len(batch.members)
        or any(
            m.outcome == "failed" or (m.outcome == "ineligible" and not m.reason)
            for m in batch.members
        )
        or candidates != {i.strategy_id for i in batch.intents}
    ):
        reasons.add("batch_incomplete")
    sources = {m.strategy_id: m.source for m in batch.members}
    if any(sources.get(i.strategy_id) != i.source for i in batch.intents):
        reasons.add("entry_source_mismatch")
    if len({i.intent_id for i in batch.intents}) != len(batch.intents):
        reasons.add("conflicting_intent")
    markets = {m.asset: m for m in s.markets}
    venue = {v.asset: v.signed_units for v in s.positions}
    if len(markets) != len(s.markets) or len(venue) != len(s.positions):
        reasons.add("book_inconsistent")
    for market in s.markets:
        if not 0 <= s.as_of_ms - market.at_ms <= policy.max_age_ms:
            reasons.add("stale_mark")
        if market.upper_price < market.mark:
            reasons.add("invalid_valuation")
        quote = market.quote
        if quote and (
            quote.received_ms > s.as_of_ms
            or s.as_of_ms - quote.at_ms > policy.max_age_ms
        ):
            reasons.add("stale_quote")
    if len({e.key for e in s.exposures}) != len(s.exposures):
        reasons.add("duplicate_exposure")
    expected: dict[str, Decimal] = defaultdict(Decimal)
    pending, open_trades = set(), set()
    for leg in s.exposures:
        market = markets.get(leg.asset)
        if market is None:
            reasons.add("precision_unknown")
            continue
        sign = 1 if leg.side == "long" else -1
        if leg.kind == "pending":
            if (
                not leg.reservation_id
                or leg.reserved_risk_usd is None
                or leg.reserved_risk_usd <= 0
            ):
                reasons.add("submission_unknown")
            if leg.reservation_id in pending:
                reasons.add("duplicate_exposure")
            pending.add(leg.reservation_id)
        else:
            expected[leg.asset] += sign * leg.units
            if leg.trade_id and leg.trade_id in open_trades:
                reasons.add("duplicate_exposure")
            open_trades.add(leg.trade_id)
            if sign * (market.mark - leg.stop) <= 0:
                reasons.add("stop_crossed")
            if not leg.protected:
                reasons.add("protection_unknown")
    for asset in set(expected) | set(venue):
        if asset not in markets or asset not in venue:
            reasons.add("book_incomplete")
        elif abs(expected.get(asset, ZERO) - venue[asset]) >= markets[asset].step:
            reasons.add("position_mismatch")
    return tuple(sorted(reasons))
