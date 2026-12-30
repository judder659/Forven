"""Pure, deterministic allocation of a sealed cohort across intersecting pools.

Progressive filling uses exact rational arithmetic until the final lot floor.
All constraints are non-negative charges, so the post-rounding audit covers
every subset of fills, including an absent hedge. No venue or persistence I/O.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction as F

from forven.portfolio import snapshot
from forven.portfolio.models import AllocationDecision, Batch, EntryIntent, Market
from forven.portfolio.policy import capital_reference, ranked
from forven.portfolio.scenarios import charges, measure
from forven.portfolio.sizing import ONE, ZERO, floor_lots, minimum_units


@dataclass(frozen=True)
class Candidate:
    intent: EntryIntent
    market: Market
    rounded_stop: Decimal
    loss: Decimal
    minimum: Decimal
    max_lots: int
    per_lot: dict[str, Decimal]
    ceilings: dict[str, Decimal]

    @property
    def risk_lot(self) -> Decimal:
        return self.loss * self.market.step


def _ineligible(intent: EntryIntent, batch: Batch, market: Market | None) -> str | None:
    p, s = batch.policy, batch.snapshot
    if intent.gate:
        return intent.gate
    if not intent.bar_ms <= intent.known_ms <= s.as_of_ms < intent.expires_ms:
        return (
            "intent_expired"
            if s.as_of_ms >= intent.expires_ms
            else "signal_unavailable"
        )
    if intent.cutoff_ms > s.as_of_ms or (
        intent.evidence_ms is not None and intent.evidence_ms > s.as_of_ms
    ):
        return "future_evidence"
    if intent.first_quote and intent.first_quote.received_ms > s.as_of_ms:
        return "future_quote"
    if intent.stage == "probation" and intent.stage_fraction >= ONE:
        return "stage_unverified"
    if intent.stage not in {"probation", "graduated", "live_graduated"}:
        return "stage_unverified"
    if intent.reference_usd > capital_reference(p, s.equity_usd):
        return "capital_reference"
    if p.ranking == "evidence" and (
        not intent.verified_costs
        or intent.evidence_score is None
        or intent.uncertainty is None
        or intent.diversification is None
    ):
        return "evidence_missing"
    if market is None:
        return "precision_unknown"
    if (
        intent.metadata_revision != market.revision
        or intent.cost_revision != p.cost_revision
    ):
        return "contract_changed"
    if intent.worst_price % market.tick or intent.worst_price > market.upper_price:
        return "invalid_limit"
    if intent.side == "long" and intent.worst_price < market.mark:
        return "invalid_limit"
    if intent.side == "short" and intent.worst_price > market.mark:
        return "invalid_limit"
    if (
        intent.target
        and (intent.target - market.mark) * (1 if intent.side == "long" else -1) <= 0
    ):
        return "invalid_target"
    return None


def _candidate(
    intent: EntryIntent, market: Market, batch: Batch, headroom: dict[str, Decimal]
) -> Candidate:
    stop = floor_lots(intent.stop, market.tick)
    sign = 1 if intent.side == "long" else -1
    if sign < 0 and stop != intent.stop:
        stop += market.tick
    if (
        not stop
        or min((market.mark - stop) * sign, (intent.worst_price - stop) * sign) <= 0
    ):
        raise ValueError("invalid_stop")
    lev = max(market.coin_leverage, intent.leverage)
    move = abs(intent.worst_price - stop)
    if move * (2 * lev + ONE) >= intent.worst_price:
        raise ValueError("liquidation_geometry")
    loss = move + intent.fees_per_unit + intent.slip_per_unit + intent.funding_per_unit
    minimum = minimum_units(market.minimum_usd, intent.worst_price, market.step)
    costs = charges(
        intent,
        market,
        batch.policy,
        entry_risk=loss,
        forward=loss,
        notional=market.upper_price,
        margin=market.upper_price / lev,
        qty=ONE,
    )
    per_lot = {key: cost * market.step for key, cost in costs.items() if cost > ZERO}
    # Store the constraints in original units. Only the decision, never the minimum, is floored.
    ceilings = {
        "stage_units": intent.stage_fraction * intent.full_units,
        "stage_risk": intent.stage_fraction * intent.full_risk_usd / loss,
        "per_order": batch.policy.per_order_usd / loss,
        "liquidity": intent.liquidity_units,
    }
    for key, room in headroom.items():
        if key in per_lot:
            ceilings[key] = room / costs[key]
    lots = [
        F(intent.stage_fraction * intent.full_units) / F(market.step),
        F(intent.stage_fraction * intent.full_risk_usd) / F(per_lot["total"]),
        F(batch.policy.per_order_usd) / F(per_lot["total"]),
        F(intent.liquidity_units) / F(market.step),
        *(
            F(room) / F(per_lot[key])
            for key, room in headroom.items()
            if key in per_lot
        ),
    ]
    return Candidate(
        intent, market, stop, loss, minimum, int(min(lots)), per_lot, ceilings
    )


class _ProgressiveFill:
    """Exact equal-risk levels for successive cohorts within one sealed batch.

    Dropping a candidate below the venue minimum changes membership, not the
    cost of a lot. Keep the rates for the previous cohort, but always start
    each allocation from the original available budget. No result is shared
    between snapshots, threads or independent simulation paths.
    """

    def __init__(
        self, candidates: dict[str, Candidate], room: dict[str, Decimal]
    ) -> None:
        self.room = {p: F(value) for p, value in room.items()}
        self.lots = {k: F(c.risk_lot) for k, c in candidates.items()}
        self.caps = {k: self.lots[k] * c.max_lots for k, c in candidates.items()}
        self.costs = {
            k: {p: F(value) / self.lots[k] for p, value in c.per_lot.items()}
            for k, c in candidates.items()
        }
        self.previous: set[str] = set()
        self.rates: dict[str, F] = {}

    def _adjust(self, rates: dict[str, F], keys: set[str], *, add: bool) -> None:
        for key in keys:
            for pool, rate in self.costs[key].items():
                if add:
                    rates[pool] = rates[pool] + rate if pool in rates else rate
                elif rates[pool] == rate:
                    del rates[pool]
                else:
                    rates[pool] -= rate

    def split(
        self, cohort: dict[str, Candidate]
    ) -> tuple[dict[str, int], dict[str, tuple[str, ...]]]:
        active = set(cohort)
        self._adjust(self.rates, self.previous - active, add=False)
        self._adjust(self.rates, active - self.previous, add=True)
        self.previous = active.copy()
        room = self.room.copy()
        rates = self.rates.copy()
        lots: dict[str, int] = {}
        binding: dict[str, tuple[str, ...]] = {}
        while active:
            # All still-active members share the same absolute risk level.
            # A frozen member has already consumed its share of every pool.
            ceilings = {p: room[p] / rate for p, rate in rates.items()}
            level = min(min(self.caps[k] for k in active), min(ceilings.values()))
            saturated = {p for p, limit in ceilings.items() if limit == level}
            frozen = set()
            for k in active:
                constraints = tuple(sorted(saturated.intersection(self.costs[k])))
                if constraints or self.caps[k] == level:
                    binding[k] = constraints or (
                        min(cohort[k].ceilings, key=cohort[k].ceilings.get),
                    )
                    lots[k] = int(level / self.lots[k])
                    frozen.add(k)
            active.difference_update(frozen)
            if active:
                self._adjust(rates, frozen, add=False)
                for k in frozen:
                    for pool, rate in self.costs[k].items():
                        if pool in rates:
                            room[pool] -= level * rate
        return lots, binding


def _benchmark(
    candidates: dict[str, Candidate],
    room: dict[str, Decimal],
    free_slots: Decimal | None,
    *,
    equal: bool,
) -> tuple[dict[str, int], dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """Strict sequential admission and an equal share with no redistribution.

    Both respect all hard constraints. Sharing constraints are supplied by the
    selected comparison policy. Neither arm receives credit for a rejected leg.
    """
    remaining = room.copy()
    share = F(room["total"]) / len(candidates) if candidates and equal else None
    awards, excluded, limits = {}, {}, {}
    for key, c in candidates.items():
        if free_slots is not None and free_slots < c.intent.stage_fraction:
            excluded[key] = ("slot_full",)
            continue
        cap = c.max_lots
        if share is not None:
            cap = min(cap, int(share / F(c.risk_lot)))
        binding = [k for k, amount in c.per_lot.items() if amount * cap > remaining[k]]
        if binding or c.market.step * cap < c.minimum:
            excluded[key] = (
                ("capacity_full", *sorted(binding))
                if binding
                else ("equal_share_below_minimum",)
            )
            continue
        if c.intent.source == "manual" and cap * c.market.step != c.intent.full_units:
            excluded[key] = ("manual_terms_changed",)
            continue
        for pool, amount in c.per_lot.items():
            remaining[pool] -= amount * cap
        if free_slots is not None:
            free_slots -= c.intent.stage_fraction
        awards[key] = cap
        limits[key] = ("equal" if equal else "sequential",)
    _check({k: candidates[k] for k in awards}, awards, room)
    return awards, excluded, limits


def _check(
    cohort: dict[str, Candidate],
    lots: dict[str, int],
    room: dict[str, Decimal],
) -> None:
    used: dict[str, Decimal] = defaultdict(Decimal)
    for k, n in lots.items():
        c = cohort[k]
        units = n * c.market.step
        if (
            not c.minimum <= units <= c.intent.full_units * c.intent.stage_fraction
            or n > c.max_lots
        ):
            raise ValueError("lot_audit_failed")
        for pool, amount in c.per_lot.items():
            used[pool] += amount * n
    if any(amount > room[key] for key, amount in used.items()):
        raise ValueError("pool_audit_failed")


def allocate(batch: Batch) -> tuple[AllocationDecision, ...]:
    """Evaluate without spending capacity. A proposal is never permission to submit."""
    with localcontext() as context:
        context.prec = 48
        return _allocate(batch)


def _allocate(batch: Batch) -> tuple[AllocationDecision, ...]:
    s, policy = batch.snapshot, batch.policy
    global_holds = snapshot.issues(batch)
    market = {m.asset: m for m in s.markets}
    ranked_intents = ranked(batch.intents, policy)
    ids = [intent.intent_id for intent in ranked_intents]
    rank = {k: n for n, k in enumerate(ids, 1)}
    holds: dict[str, tuple[str, ...]] = {}
    skips: dict[str, tuple[str, ...]] = {}
    candidates: dict[str, Candidate] = {}
    rounded: dict[str, Decimal] = {}
    competitors: dict[str, tuple[str, ...]] = {}
    book = None
    if not global_holds:
        book = measure(s, policy)
        for intent in ranked_intents:
            name = f"strategy_notional:{intent.strategy_id}"
            book.limits[name] = min(
                book.limits.get(name, intent.strategy_cap_usd), intent.strategy_cap_usd
            )
        if book.overages():
            global_holds = ("book_over_limit", *book.overages())
    room = book.headroom() if book else {}
    for intent in ranked_intents:
        key = intent.intent_id
        if global_holds:
            holds[key] = global_holds
            continue
        m = market.get(intent.asset)
        reason = _ineligible(intent, batch, m)
        if reason:
            holds[key] = (reason,)
            continue
        try:
            c = _candidate(intent, m, batch, room)
        except ValueError as exc:
            holds[key] = (str(exc),)
            continue
        candidates[key] = c
        rounded[key] = c.max_lots * m.step
        if rounded[key] < c.minimum:
            binding = min(c.ceilings, key=c.ceilings.get)
            skips[key] = (
                "below_minimum" if c.max_lots else "zero_after_rounding",
                binding,
            )
        elif intent.source == "manual" and rounded[key] != intent.full_units:
            holds[key] = ("manual_terms_changed",)
    remaining = {
        k: c for k, c in candidates.items() if k not in skips and k not in holds
    }
    awarded: dict[str, int] = {}
    bindings: dict[str, tuple[str, ...]] = {}
    if remaining and policy.allocation != "constrained":
        awarded, excluded, bindings = _benchmark(
            remaining,
            room,
            s.free_slots if policy.require_slots else None,
            equal=policy.allocation == "equal",
        )
        skips.update(excluded)
        rounded.update({k: n * candidates[k].market.step for k, n in awarded.items()})
        remaining.clear()
    solver = _ProgressiveFill(remaining, room)
    while remaining:
        active: dict[str, Candidate] = {}
        slots = s.free_slots
        for k, c in remaining.items():
            if policy.require_slots:
                if c.intent.stage_fraction > slots:
                    continue
                slots -= c.intent.stage_fraction
            active[k] = c
        lots, binding = solver.split(active)
        too_small = []
        for k, n in lots.items():
            c = active[k]
            rounded[k] = n * c.market.step
            if rounded[k] < c.minimum or (
                c.intent.source == "manual" and rounded[k] != c.intent.full_units
            ):
                too_small.append(k)
        if not too_small:
            try:
                _check(active, lots, room)
            except ValueError as exc:
                holds.update({k: (str(exc),) for k in remaining})
                break
            awarded, bindings = lots, binding
            for k in remaining.keys() - active.keys():
                skips[k] = ("slot_full",)
                competitors[k] = tuple(active)
            break
        # Resolve simultaneous conflicts by pool, then drop the lowest-priority infeasible member.
        pool = min(p for k in too_small for p in binding[k])
        key = max((k for k in too_small if pool in binding[k]), key=rank.get)
        competitors[key] = tuple(
            k for k in active if k != key and pool in active[k].per_lot
        )
        if remaining[key].intent.source == "manual":
            holds[key] = ("manual_terms_changed",)
        else:
            skips[key] = ("ranked_out", pool)
        del remaining[key]

    batch_id, snapshot_id = batch.batch_id, s.snapshot_id
    decisions = []
    for intent in ranked_intents:
        key = intent.intent_id
        c = candidates.get(key)
        units = awarded.get(key, 0) * c.market.step if c else ZERO
        decisions.append(
            AllocationDecision(
                batch_id=batch_id,
                snapshot_id=snapshot_id,
                intent_id=key,
                mode=batch.mode,
                policy_revision=policy.revision,
                strategy_id=intent.strategy_id,
                asset=intent.asset,
                side=intent.side,
                stage=intent.stage,
                family=intent.family,
                source=intent.source,
                outcome="held"
                if key in holds
                else ("skipped" if key in skips else "proposed"),
                reasons=holds.get(key) or skips.get(key) or bindings.get(key, ()),
                rank=rank[key],
                competitor_ids=tuple(
                    k for k in competitors.get(key, ()) if k in awarded
                ),
                full_units=intent.full_units,
                stage_units=intent.full_units * intent.stage_fraction,
                stage_risk_usd=intent.full_risk_usd * intent.stage_fraction,
                worst_price=intent.worst_price,
                rounded_stop=c.rounded_stop if c else None,
                cost_per_unit=intent.fees_per_unit
                + intent.slip_per_unit
                + intent.funding_per_unit,
                loss_per_unit=c.loss if c else None,
                minimum_units=c.minimum if c else None,
                minimum_risk_usd=c.minimum * c.loss if c else None,
                rounded_units=rounded.get(key),
                approved_units=units,
                risk_usd=units * c.loss if c else ZERO,
                margin_usd=awarded.get(key, 0) * c.per_lot["margin"] if c else ZERO,
                signed_delta=units if intent.side == "long" else -units,
                expires_ms=min(
                    batch.deadline_ms,
                    policy.expires_ms,
                    intent.expires_ms,
                    *(source.as_of_ms + policy.max_age_ms for source in s.sources),
                ),
                constraints=tuple(sorted(c.ceilings.items())) if c else (),
            )
        )
    return tuple(decisions)
