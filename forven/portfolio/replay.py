"""Independent paper and shadow books for causal, quote-driven research.

No imports of broker, daemon, strategy storage or production order functions.
A single account and position path is built per arm. A supplied signal is a
candidate, never proof of a fill, an exit price or permission to trade.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from typing import Any

from forven.portfolio import ledger, profiles, retired, scorecard, pool_path
from forven.portfolio.execution import (
    Execution,
    Fill,
    percentile,
    price_hold,
    shortfall,
)
from forven.portfolio.history import ARMS, DAY, Arm, Arrival, Frame, Replay
from forven.portfolio.models import (
    Batch,
    EntryIntent,
    Exposure,
    Market,
    PolicySnapshot,
    PortfolioSnapshot,
    Quote,
    VenuePosition,
    identity,
)
from forven.portfolio import pool_risk, pool_study
from forven.portfolio.pool_models import Preference, unsized_return
from forven.portfolio.policy import drawdown_scale
from forven.portfolio.scenarios import measure
from forven.portfolio.sizing import ONE, ZERO, decimal, floor_lots, fmt
from forven.portfolio.snapshot import seal


@dataclass
class Position:
    intent: EntryIntent
    decision_id: str
    price: Decimal
    units: Decimal
    stop: Decimal
    opened: int
    pending_exit: bool = False
    closed_gross: Decimal = ZERO
    closed_units: Decimal = ZERO
    net_cost: Decimal = ZERO

    @property
    def sign(self) -> int:
        return 1 if self.intent.side == "long" else -1

    def exposure(self, market: Market) -> Exposure:
        i = self.intent
        return Exposure(
            key=i.intent_id,
            strategy_id=i.strategy_id,
            trade_id=self.decision_id,
            asset=i.asset,
            side=i.side,
            family=i.family,
            cluster=i.cluster,
            stage=i.stage,
            units=self.units,
            entry=self.price,
            stop=self.stop,
            protected=not self.pending_exit,
            margin_usd=self.units * max(self.price, market.upper_price) / i.leverage,
            remaining_cost_usd=(i.slip_per_unit + i.funding_per_unit + i.fees_per_unit)
            * self.units,
        )


@dataclass
class Path:
    arm: Arm
    batches: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    report: dict[str, Any] = field(default_factory=dict)


@dataclass
class Experiment:
    run_id: str
    paths: list[Path]
    stressed: list[Path]
    summary: dict


def _dollars(value: Decimal | None) -> str | None:
    return fmt(value) if value is not None else None


def _directional_quote(quote: Quote, buy: bool) -> tuple[Decimal, Decimal]:
    return (quote.ask, quote.ask_units) if buy else (quote.bid, quote.bid_units)


class Simulator:
    """One independent book. Paired executions use the same arrival depth only once per path."""

    def __init__(self, tape: Replay, arm: Arm, *, adverse: bool = False, reservation: Preference | None = None) -> None:
        self.tape = tape
        self.research_hold: Callable[[EntryIntent], str | None] | None = None
        self.reservation = reservation
        self.released_ms: int | None = None
        self.release_signal: str | None = None
        self.arm = arm
        self.path = Path(arm)
        self.rate = (tape.adverse_fee_bps if adverse else tape.fee_bps) / 10000
        first = tape.frames[0].batch.snapshot
        self.cash = self.previous = self.start = first.equity_usd
        self.day_start, self.peak = first.start_usd, first.high_water_usd
        self.daily_fraction = first.daily_floor_usd / first.start_usd
        self.dd_fraction = first.drawdown_floor_usd / first.high_water_usd
        self.scale = ONE
        self.positions: list[Position] = []
        self.profiles = {p.key: p for p in tape.profiles}
        self.closed = {key: profile.seed() for key, profile in self.profiles.items()}
        self.history_at = {
            key: [c.available_ms for c in sorted(p.warmup, key=lambda c: (c.closed_ms, c.trade_id))]
            for key, p in self.profiles.items()
        }
        self.history_gaps: set[tuple[str, str]] = set()
        self.closed_at: dict[tuple[str, str], int] = {}
        self.suppressed: Counter[str] = Counter()
        self.trigger_holds: dict[str, dict[str, Any]] = {}
        self.pinned: dict[tuple[str, str], Decimal] = {}
        self.facts: dict[str, pool_study.SignalFact] = {}
        self.family_pnl: dict[str, Decimal] = defaultdict(Decimal)
        self.exit_reasons: Counter[str] = Counter()
        self.seen: set[str] = set()
        self.at = first.as_of_ms
        self.current_day = self.at // DAY
        self.daily: dict[int, Decimal] = defaultdict(Decimal)
        self.gaps: Counter[str] = Counter()
        self.incidents: Counter[str] = Counter()
        self.counts: Counter[str] = Counter()
        self.reasons: Counter[str] = Counter()
        self.family: dict[str, Counter] = defaultdict(Counter)
        self.by_asset: dict[str, Decimal] = defaultdict(Decimal)
        self.latency: list[Decimal] = []
        self.awards: list[Decimal] = []
        self.decision_notional = self.shortfall = self.tight = self.markout = ZERO
        self.peak_gross = self.peak_signed = self.max_drawdown = ZERO
        self.peak_margin = self.peak_stress = ZERO
        self.signal_age: list[Decimal] = []
        self.exit_depth: dict[tuple[str,bool], Decimal] = {}
        self.fees = self.funding = self.flows = self.turnover = ZERO
        self.longest = self.invested = 0
        self.previous_ms = self.at
        self.last_equity = self.start
        self.history = identity(
            "simulation",
            arm,
            tape.mode,
            self.rate,
            tape.exit_slippage_bps,
            tape.late_ms,
            sorted((p.key, p.position_rules) for p in tape.profiles),
        )

    def event(
        self, decision: str, kind: str, at: int, received: int, **data: Any
    ) -> None:
        self.path.events.append(
            {
                "event_id": identity(decision, kind, at, len(self.path.events)),
                "kind": kind,
                "subject": decision,
                "occurred_ms": at,
                "received_ms": received,
                "data": data,
            }
        )

    def quote(self, m: Market, max_age: int) -> Quote | None:
        if (
            m.quote
            and m.quote.actionable
            and m.quote.received_ms <= self.at
            and 0 <= self.at - m.quote.at_ms <= max_age
        ):
            return m.quote
        return None

    def settle(self, frame: Frame, markets: dict[str, Market], *, between: pool_path.Span | None = None) -> None:
        """Settle holding costs and due exits before considering additions, even in a halt."""
        funding = dict(frame.funding)
        if self.positions and (
            frame.funding_complete is False
            or (
                self.tape.provenance == "prospective"
                and frame.funding_complete is not True
            )
        ):
            self.gaps["funding_history_unknown"] += 1
            self.history_gaps.update((p.intent.strategy_id, p.intent.result_revision) for p in self.positions)
        self.exit_depth.clear()
        depth = self.exit_depth
        legs = set(frame.exit_legs) if not between else set()
        sides = set(frame.exit_sides) if not between else set()
        triggers = {
            (i.strategy_id, i.asset): i.side
            for i in frame.batch.intents
            if not between and i.source == "scanner"
            and i.intent_id not in self.seen
            and i.known_ms <= self.at < i.expires_ms
        }
        for p in list(self.positions):
            m = markets[p.intent.asset]
            if between:
                f = between.funding
                due = p.sign * p.units * f.oracle * f.rate if f else ZERO
            else:
                due = p.sign * p.units * m.mark * funding.get(m.asset, ZERO)
            self.cash -= due
            p.net_cost += due
            self.funding += due
            self.by_asset[m.asset] -= due
            self.family_pnl[p.intent.family] -= due
            if due:
                self.event(
                    p.decision_id, "funding", self.at, self.at, cost_usd=fmt(due)
                )
            stop_hit = (m.mark - p.stop) * p.sign <= 0
            target_hit = p.intent.target and (m.mark - p.intent.target) * p.sign >= 0
            leg = p.intent.strategy_id, p.intent.asset
            # Exits belong to the strategy revision that opened the leg. A
            # demotion or change in the current roster cannot strand it.
            contract = self.profiles.get(
                (p.intent.strategy_id, p.intent.result_revision)
            )
            rules = contract.position_rules if contract else None
            if p.pending_exit:
                reason = "pending"
            elif stop_hit:
                reason = "stop"
            elif target_hit:
                reason = "target"
            elif (
                (*leg, p.intent.side) in sides
                or leg in legs
                or not between and p.intent.strategy_id in frame.exit_strategies
            ):
                reason = "signal"
            elif (
                rules
                and rules.max_holding_ms
                and self.at - p.opened >= rules.max_holding_ms
            ):
                reason = "holding_period"
            elif (
                rules
                and rules.exit_on_opposite
                and leg in triggers
                and triggers[leg] != p.intent.side
            ):
                reason = "opposite_signal"
            else:
                continue
            if not p.pending_exit:
                self.exit_reasons[reason] += 1
            p.pending_exit = True
            self.event(
                p.decision_id,
                "exit_trigger",
                self.at,
                self.at,
                stop=bool(stop_hit),
                reason=reason,
                held_ms=self.at - p.opened,
            )
            book = self.quote(m, frame.batch.policy.max_age_ms)
            if not book or frame.watcher_down:
                self.incidents["protection_delayed"] += 1
                continue
            buy = p.sign < 0
            price, available = _directional_quote(book, buy)
            capacity = depth.setdefault((m.asset, buy), available)
            if self.arm == "pool":
                design = self.tape.pool
                route = next((r for r in design.routes if r.asset == m.asset), None)
                if not route or route.revision != m.revision or not route.recovery_verified or not route.protection_verified:
                    self.incidents["exit_route_missing"] += 1
                    continue
                net = sum((x.units * x.sign for x in self.positions if x.intent.asset == m.asset), ZERO)
                remaining = net - p.sign * p.units
                if (net * remaining < 0 or (abs(remaining) > abs(net) and not route.can_reopen)):
                    self.incidents["reopening_unverified"] += 1
                    continue
                limit = pool_risk.price_grid(m.mark * (ONE - p.sign * design.limits.max_ioc),
                                            route.size_decimals, up=not buy)
                after_slip = price * (ONE - p.sign * self.tape.exit_slippage_bps / 10000)
                if (after_slip > limit if buy else after_slip < limit):
                    self.incidents["exit_outside_collar"] += 1
                    continue
                if (min(limit, m.mark, book.bid) * p.units < max(m.minimum_usd, design.limits.exit_min)
                        and not (not remaining and route.allows_residual(p.units))):
                    self.incidents["exit_below_minimum"] += 1
                    continue
            qty = floor_lots(min(p.units, capacity), m.step)
            if not qty:
                self.incidents["exit_depth"] += 1
                continue
            depth[m.asset, buy] -= qty
            price *= ONE - p.sign * self.tape.exit_slippage_bps / 10000
            turnover = price * qty
            fee = self.rate * turnover
            realized = p.sign * qty * (price - p.price) - fee
            self.turnover += turnover
            self.cash += realized
            self.fees += fee
            self.by_asset[m.asset] += realized
            self.family_pnl[p.intent.family] += realized
            p.net_cost += fee
            p.closed_units += qty
            p.closed_gross += p.sign * qty * (price - p.price)
            p.units -= qty
            self.longest = max(self.longest, self.at - p.opened)
            self.event(
                p.decision_id,
                "exit_fill",
                self.at,
                self.at,
                units=fmt(qty),
                price=fmt(price),
                fee_usd=fmt(fee),
                net_usd=fmt(realized),
                residual_units=fmt(p.units),
            )
            if p.units == 0:
                # A partial exit is not a completed Kelly observation. Consume
                # one unsized, price-weighted gross return per completed leg.
                key = p.intent.strategy_id, p.intent.result_revision
                if key in self.closed:
                    value = p.closed_units * p.price
                    if self.arm == "pool":
                        self.closed[key].append(unsized_return(p.closed_gross - p.net_cost, value, p.intent.leverage))
                        self.history_at[key].append(max(self.at, book.received_ms))
                    else:
                        self.closed[key].append(p.closed_gross / value)
                self.counts["closes"] += 1
                self.closed_at[leg] = self.at
                self.positions.remove(p)
            else:
                self.incidents["partial_exit"] += 1

    def marked(self, markets: dict[str, Market]) -> Decimal:
        return self.cash + sum(
            (
                p.sign * p.units * (markets[p.intent.asset].mark - p.price)
                for p in self.positions
            ),
            ZERO,
        )

    def policy(self, base: PolicySnapshot, equity: Decimal) -> PolicySnapshot:
        if self.arm == "drawdown":
            self.scale = drawdown_scale(
                self.scale,
                max(ZERO, ONE - equity / self.peak),
                reduce_at=Decimal(".025"),
                recover_below=Decimal(".01"),
                floor=Decimal(".5"),
                recovery_step=Decimal(".1"),
                halted=False,
            )
        changes = {
            "allocation": "sequential"
            if self.arm in {"strict", "reference"}
            else "equal"
            if self.arm == "equal"
            else "constrained",
            "ranking": "evidence" if self.arm in {"ranked", "drawdown"} else "time",
            "drawdown_scale": base.drawdown_scale * self.scale,
        }
        if self.arm == "pool":
            changes.update(require_slots=False, approval=base.approval)
            changes["revision"] = identity(base, self.tape.pool)
        return PolicySnapshot.model_validate(
            {
                **base.model_dump(),
                **changes,
                "revision": identity(self.arm, base, changes),
            }
        )

    def prepare(
        self, frame: Frame, equity: Decimal, markets: dict[str, Market]
    ) -> Batch:
        original = frame.batch
        s = original.snapshot
        policy = self.policy(original.policy, equity)
        if self.arm == "strict" and policy.reference_usd and policy.reference_fraction:
            # The incumbent's recorded reference is independent of a
            # challenger's tier. It is still bounded by marked equity.
            references = [
                i.legacy_reference_usd
                for i in original.intents
                if i.legacy_reference_usd
            ]
            if references:
                policy = policy.model_copy(
                    update={
                        "reference_usd": max(references),
                        "reference_fraction": ONE,
                        "revision": identity(
                            policy.revision, "recorded", max(references)
                        ),
                    }
                )
        positions: dict[str, Decimal] = defaultdict(Decimal)
        slots = s.free_slots
        active = set()
        for p in self.positions:
            positions[p.intent.asset] += p.units * p.sign
            active.add((p.intent.strategy_id, p.intent.asset))
            if slots is not None:
                slots -= p.intent.stage_fraction
        daily_floor = self.day_start * self.daily_fraction
        dd_floor = self.peak * self.dd_fraction
        halted = s.halted or equity <= max(daily_floor, dd_floor)
        if halted:
            self.counts["halts"] += 1
        issues = list(s.issues)
        if frame.watcher_down or any(p.pending_exit for p in self.positions):
            issues.append("protection_unknown")
        if equity <= ZERO:
            self.incidents["insolvent"] += 1
            issues.append("insolvent")
        owned = PortfolioSnapshot.model_validate(
            {
                **s.model_dump(),
                "equity_usd": max(Decimal("1e-18"), equity),
                "start_usd": self.day_start,
                "high_water_usd": self.peak,
                "halted": halted,
                "daily_floor_usd": daily_floor,
                "drawdown_floor_usd": dd_floor,
                "issues": tuple(sorted(set(issues))),
                "exposures": tuple(
                    p.exposure(markets[p.intent.asset]) for p in self.positions
                ),
                "positions": tuple(
                    VenuePosition(asset=k, signed_units=v)
                    for k, v in sorted(positions.items())
                ),
                "free_slots": max(ZERO, slots) if slots is not None else None,
            }
        )
        intents = []
        self.trigger_holds.clear()
        prospective = self.tape.provenance == "prospective"
        for signal in original.intents:
            key = signal.strategy_id, signal.result_revision
            contract = self.profiles.get(key)
            leg = signal.strategy_id, signal.asset
            path_hold = None
            if signal.intent_id in self.seen:
                path_hold = "already_evaluated"
            elif leg in active:
                path_hold = "position_open"
            elif contract and contract.position_rules:
                path_hold = contract.position_rules.entry_hold(
                    self.at, self.closed_at.get(leg)
                )
            self.seen.add(signal.intent_id)
            if self.research_hold and not path_hold and not signal.gate:
                path_hold = self.research_hold(signal)
            if path_hold:
                # Retain the trigger in the receipt ledger, but never submit,
                # size, or count it as an eligible order for this path.
                self.suppressed[path_hold] += 1
                evidence: dict[str, Any] = {"reason": path_hold}
                if path_hold == "position_open":
                    existing = next(
                        p
                        for p in self.positions
                        if (p.intent.strategy_id, p.intent.asset) == leg
                    )
                    evidence["opened_ms"] = existing.opened
                    evidence["prior_decision_id"] = existing.decision_id
                elif path_hold in {"exit_cooldown", "exit_this_scan"}:
                    evidence["closed_ms"] = self.closed_at[leg]
                    if contract.position_rules.cooldown_ms:
                        evidence["cooldown_end_ms"] = (
                            self.closed_at[leg] + contract.position_rules.cooldown_ms
                        )
                self.trigger_holds[signal.intent_id] = evidence
                intents.append(signal.model_copy(update={"gate": path_hold}))
                continue
            gate = signal.gate
            changes: dict[str, Any] = {}
            if prospective and (
                not signal.first_quote
                or not signal.first_quote.actionable
                or signal.first_quote.received_ms > signal.known_ms
                or signal.known_ms - signal.first_quote.at_ms > policy.max_age_ms
            ):
                self.gaps["actionable_quote_missing"] += 1
            if (
                prospective
                and policy.ranking == "evidence"
                and signal.evidence_ms is None
            ):
                gate = gate or "ranking_as_of_unknown"
                self.gaps["ranking_as_of_unknown"] += 1
            if self.arm == "strict":
                if signal.legacy_units is None:
                    gate = gate or "legacy_size_missing"
                    self.gaps["legacy_size_missing"] += 1
                elif signal.legacy_units == ZERO:
                    gate = gate or "legacy_zero_size"
                else:
                    if not signal.legacy_risk_usd or not signal.legacy_reference_usd:
                        self.gaps["legacy_reference_inferred"] += 1
                    # A recorded fixed-dollar profile does not scale linearly
                    # with wallet equity. Preserve each recorded bound separately.
                    ratio = signal.legacy_units / signal.full_units
                    changes.update(
                        full_units=signal.legacy_units,
                        full_risk_usd=signal.legacy_risk_usd
                        or signal.full_risk_usd * ratio,
                        reference_usd=signal.legacy_reference_usd
                        or signal.reference_usd * ratio,
                    )
            if self.arm == "pool":
                # The exact pool calculator owns the contract and lot floor.
                intents.append(signal.model_copy(update={"gate": gate}))
                continue
            if (
                contract
                and signal.asset in markets
                and (self.arm != "strict" or (contract.position_rules and changes))
            ):
                if changes:
                    # For a declared raw stream, recalculate the incumbent's
                    # path-dependent controls under its own recorded ceilings.
                    signal = signal.model_copy(update=changes)
                    changes = {}
                occupied = sum(
                    (
                        p.units * p.price / p.intent.leverage
                        for p in self.positions
                        if p.intent.strategy_id == signal.strategy_id
                        and (contract.legs == 1 or p.intent.asset == signal.asset)
                    ),
                    ZERO,
                )
                try:
                    signal = profiles.apply(
                        contract,
                        signal,
                        owned,
                        policy,
                        markets[signal.asset],
                        occupied=occupied,
                        closed=self.closed[key],
                    )
                    gate = gate or signal.gate
                    self.counts["profile_sized"] += 1
                except (ValueError, ArithmeticError) as exc:
                    reason = (
                        str(exc)
                        if str(exc)
                        in {
                            "atr_unavailable",
                            "atr_stop_changed",
                            "policy_missing",
                            "invalid_stop",
                            "profile_mismatch",
                        }
                        else "profile_unavailable"
                    )
                    self.gaps[reason] += 1
                    gate = gate or reason
            elif (
                self.arm != "strict"
                and signal.source == "scanner"
                and (prospective or self.profiles)
            ):
                self.gaps["profile_missing"] += 1
                gate = gate or "profile_missing"
            intents.append(signal.model_copy(update={**changes, "gate": gate}))
        return seal(
            mode=self.tape.mode,
            run_id=self.history,
            snapshot=owned,
            policy=policy,
            expected=original.expected,
            members=original.members,
            intents=intents,
            deadline_ms=original.deadline_ms,
        )

    def _benchmarks(
        self, arrival: Arrival, max_age: int
    ) -> tuple[Quote | None, Quote | None]:
        """Read only evaluation prices. They never affect a proposal, fill or position."""
        plan = self.tape.standards

        def observed(q: Quote | None, base: int, offset: int | None) -> Quote | None:
            if q is None:
                return None
            if (
                q.received_ms - q.at_ms > max_age
                or plan
                and q.received_ms >= plan.end_ms
            ):
                return None
            if offset is not None and plan and plan.benchmark_tolerance_ms is not None:
                if (
                    not base + offset
                    <= q.at_ms
                    <= base + offset + plan.benchmark_tolerance_ms
                ):
                    return None
            if not q.actionable:
                return None
            return q

        return (
            observed(
                arrival.horizon,
                self.at,
                plan.horizon_after_decision_ms if plan else None,
            ),
            observed(
                arrival.markout,
                arrival.quote.received_ms,
                plan.markout_after_arrival_ms if plan else None,
            ),
        )

    def enter(
        self,
        b: Batch,
        markets: dict[str, Market],
        arrivals: dict[str, Arrival],
        decisions: list[dict],
    ) -> None:
        depth: dict[tuple[str, bool, bool], Decimal] = {}
        requests = {i.intent_id: i for i in b.intents}
        for d in decisions:
            i = requests[d["intent_id"]]
            outcome = d["outcome"]
            self.signal_age.append(Decimal(self.at-i.known_ms))
            self.counts["candidates"] += 1
            self.counts[outcome] += 1
            if self.arm == "pool" and not i.gate:
                self.counts["ungated"] += 1
                if d["pool"]["fit"]["selected"] is not None:
                    self.counts["size_feasible"] += 1
            self.family[i.family]["candidates"] += 1
            if evidence := self.trigger_holds.get(i.intent_id):
                self.event(
                    d["decision_id"], "signal_held", self.at, self.at, **evidence
                )
            if outcome != "held":
                self.counts["eligible"] += 1
            if outcome != "proposed":
                self.reasons[d["reasons"][0]] += 1
                if outcome == "held" and not i.gate:
                    self.gaps[d["reasons"][0]] += 1
                continue
            units = decimal(d["approved_units"])
            if self.arm == "pool":
                i = i.model_copy(update={
                    "worst_price": decimal(d["worst_price"]),
                    "target": decimal(d["rounded_target"]) if d["rounded_target"] else None,
                    "stage_fraction": decimal(d["tier"]),
                })
            asset, buy = i.asset, i.side == "long"
            ref = self.quote(markets[asset], b.policy.max_age_ms)
            arrival = arrivals.get(asset)
            self.awards.append(decimal(d["risk_usd"]))
            if not ref or not arrival:
                self.gaps["missing_quote"] += 1
                continue
            book = arrival.quote
            delay = book.received_ms - self.at
            self.latency.append(Decimal(delay))
            expired = book.received_ms >= d["expires_ms"] or delay > self.tape.late_ms
            hold = "expired" if expired else None
            if book.received_ms - book.at_ms > b.policy.max_age_ms:
                self.gaps["stale_arrival"] += 1
                hold = "stale_arrival"
            if book.received_ms // DAY != self.current_day:
                # A new daily budget requires a fresh snapshot.
                self.gaps["arrival_crossed_day"] += 1
                hold = "arrival_crossed_day"
            price, capacity = _directional_quote(book, buy)
            if self.tape.pool and book.at_ms == markets[asset].quote.at_ms:
                capacity = min(capacity, self.exit_depth.get((asset, buy), capacity))
            stop = decimal(d["rounded_stop"])
            if not book.actionable:
                self.gaps["two_sided_quote_missing"] += 1
            hold = hold or price_hold(
                book,
                buy=buy,
                limit=i.worst_price,
                stop=stop,
                upper=markets[asset].upper_price,
                target=i.target,
            )
            expired = hold is not None
            horizon, markout = self._benchmarks(arrival, b.policy.max_age_ms)
            if not expired:
                self.counts["attempts"] += 1
                self.counts["refusals"] += int(arrival.refused)
            self.decision_notional += units * ref.mid
            for tight in (False, True):
                limit = (ref.ask if buy else ref.bid) if tight else i.worst_price
                limit = min(limit, i.worst_price) if buy else max(limit, i.worst_price)
                available = depth.setdefault((asset, buy, tight), capacity)
                allowed = (
                    (price <= limit if buy else price >= limit)
                    and not expired
                    and not arrival.refused
                )
                qty = (
                    floor_lots(min(units, available), markets[asset].step)
                    if allowed
                    else ZERO
                )
                depth[asset, buy, tight] -= qty
                fee = qty * price * self.rate
                fills = (
                    ()
                    if not qty
                    else (
                        Fill(
                            fill_id=d["decision_id"],
                            at_ms=book.at_ms,
                            received_ms=book.received_ms,
                            price=price,
                            units=qty,
                            fee_usd=fee,
                        ),
                    )
                )
                tca = shortfall(
                    Execution(
                        side="buy" if buy else "sell",
                        phase="entry",
                        approved=units,
                        decision_mid=ref.mid,
                        arrival_mid=book.mid,
                        fills=fills,
                        terminal=True,
                        horizon_mid=horizon.mid if horizon else None,
                        markout_mid=markout.mid if markout else None,
                    )
                )
                if tca["shortfall_usd"] is None:
                    self.gaps["missing_benchmark"] += 1
                elif tight:
                    self.tight += decimal(tca["shortfall_usd"])
                else:
                    self.shortfall += decimal(tca["shortfall_usd"])
                if tight:
                    self.counts["tight_fills"] += int(qty > 0)
                    continue
                self.event(
                    d["decision_id"],
                    "expired"
                    if expired
                    else "refused"
                    if arrival.refused
                    else "arrival",
                    book.at_ms,
                    book.received_ms,
                    submitted_units=fmt(units) if not expired else "0",
                    hold=hold,
                    arrival_quote=book,
                    decision_quote=ref,
                )
                if qty:
                    if tca["shortfall_usd"] is not None:
                        self.counts["costed_fills"] += 1
                    self.counts["fills"] += 1
                    self.family[i.family]["fills"] += 1
                    self.counts["partials"] += int(qty < units)
                    self.turnover += qty * price
                    self.cash -= fee
                    self.fees += fee
                    self.by_asset[asset] -= fee
                    self.family_pnl[i.family] -= fee
                    if self.arm == "pool":
                        if i.stage_fraction < ONE:
                            self.pinned.setdefault((i.strategy_id, i.result_revision), i.stage_fraction)
                        proof = self.facts[i.intent_id].protected_ms
                        if proof is None:
                            self.gaps["protection_unknown"] += 1
                        elif not book.received_ms <= proof <= book.received_ms + self.tape.pool.protection_ms:
                            self.incidents["protection_delayed"] += 1
                    self.positions.append(
                        Position(
                            i, d["decision_id"], price, qty, stop, book.received_ms, net_cost=fee
                        )
                    )
                    self.event(
                        d["decision_id"],
                        "fill",
                        book.at_ms,
                        book.received_ms,
                        units=fmt(qty),
                        price=fmt(price),
                        fee_usd=fmt(fee),
                    )
                    if tca["markout_usd"] is None:
                        self.gaps["missing_markout"] += 1
                    else:
                        self.markout += decimal(tca["markout_usd"])
                self.event(
                    d["decision_id"],
                    "terminal",
                    book.at_ms,
                    book.received_ms,
                    units=fmt(qty),
                    remainder=fmt(units - qty),
                )
                self.event(
                    d["decision_id"],
                    "shortfall",
                    max(q.at_ms for q in (book, horizon, markout) if q),
                    max(q.received_ms for q in (book, horizon, markout) if q),
                    **tca,
                )

    def _intervening(self, frame: Frame) -> None:
        """Replay only witnessed stop, target and funding events between scans.

        Interior marks are compressed to ordered extrema. A possible earlier
        trigger needs its own point and book. Refuse an optimistic exit at the
        next bar, even if only one of the adverse paths needs finer evidence.
        """
        if not self.tape.pool:
            raise ValueError("pool_path_required")
        snap = frame.batch.snapshot
        market = snap.markets[0]
        pool_path.verify(frame.watch, market, self.previous_ms, snap.as_of_ms,
                         min(1000, frame.batch.policy.max_age_ms), frame.opening_prices)
        self.history = identity(self.history, "watch", frame.watch)
        for span in frame.watch:
            if any(p.opened > span.end_ms for p in self.positions):
                raise ValueError("watch_precedes_fill")
            for point in span.extrema():
                for p in self.positions:
                    if pool_path.would_cross(p.sign, p.stop, p.intent.target, point.mark):
                        raise ValueError("unresolved_intrabar_trigger")
                marked = self.cash + sum(
                    (p.sign * p.units * (point.mark - p.price)
                     for p in self.positions if p.opened <= point.at_ms), ZERO,
                )
                self._path_risk(marked)
            if span.end_ms == snap.as_of_ms:
                # The scan handles the terminal quote once, including its
                # strategy exits. It cannot also stand in for a funding clock.
                return
            self.at = span.end_ms
            if self.positions:
                self.invested += self.at - max(
                    self.previous_ms, min(p.opened for p in self.positions)
                )
            self.previous_ms = self.at
            observed = market.model_copy(update={
                "mark":span.mark, "at_ms":self.at, "quote":span.quote,
            })
            markets = {span.asset:observed}
            before = self.marked(markets)
            self._path_risk(before)
            if self.at // DAY != self.current_day:
                if self.at % DAY or self.at // DAY != self.current_day+1:
                    raise ValueError("midnight_mark_missing")
                self.daily[self.current_day] += before-self.previous
                self.previous = self.day_start = before
                self.current_day = self.at // DAY
            if self.positions:
                if span.funding and any(p.opened == self.at for p in self.positions):
                    raise ValueError("ambiguous_settlement_order")
                self.settle(frame, markets, between=span)
            value = self.marked(markets)
            self._path_risk(value)
            self.daily[self.current_day] += value-self.previous
            self.last_equity = self.previous = value

    def _path_risk(self, value: Decimal) -> None:
        if value <= ZERO:
            raise ValueError("nonpositive_intrabar_equity")
        self.peak = max(self.peak, value)
        self.max_drawdown = max(self.max_drawdown, ONE - value/self.peak)
        if value <= max(self.day_start*self.daily_fraction, self.peak*self.dd_fraction):
            self.incidents["intrabar_risk_limit"] += 1

    def step(self, frame: Frame) -> None:
        if frame.watch:
            self._intervening(frame)
        snapshot = frame.batch.snapshot
        self.at = snapshot.as_of_ms
        markets = {m.asset: m for m in snapshot.markets}
        if self.positions:
            self.invested += self.at - max(
                self.previous_ms, min(p.opened for p in self.positions)
            )
        self.previous_ms = self.at
        if any(p.intent.asset not in markets for p in self.positions):
            raise ValueError("missing_position_mark")
        if self.at // DAY != self.current_day:
            opening = self.previous
            if self.tape.pool:
                # The two arms can have completely different books. Never
                # copy the incumbent account's opening equity to the candidate.
                if self.at // DAY != self.current_day + 1:
                    self.gaps["day_boundary_missing"] += 1
                if self.positions:
                    prices = frame.opening_prices
                    if self.at % DAY == 0 and not prices:
                        prices = {k: m.mark for k, m in markets.items() if m.at_ms == self.at}
                    if any(p.intent.asset not in prices for p in self.positions):
                        self.gaps["opening_prices_missing"] += 1
                    else:
                        opening = self.cash + sum((p.sign * p.units * (prices[p.intent.asset] - p.price)
                                                  for p in self.positions), ZERO)
                if (self.arm == "strict" and frame.opening_equity_usd is not None
                        and abs(opening - frame.opening_equity_usd) > Decimal(".005")):
                    self.gaps["opening_equity_mismatch"] += 1
                self.daily[self.current_day] += opening - self.previous
                self.previous = opening
                self.peak = max(self.peak, opening)
                self.max_drawdown = max(self.max_drawdown, ONE - opening / self.peak)
            self.day_start = max(Decimal("1e-18"), opening)
            self.current_day = self.at // DAY
        if self.tape.pool:
            before_flow = self.marked(markets)
            if before_flow <= ZERO or before_flow + frame.flow_usd <= ZERO:
                raise ValueError("invalid_external_flow")
            self.peak = max(self.peak, before_flow)
            self.max_drawdown = max(self.max_drawdown, ONE - before_flow / self.peak)
            factor = (before_flow + frame.flow_usd) / before_flow
            self.peak *= factor
            self.day_start *= factor
        else:
            self.peak += frame.flow_usd
            self.day_start += frame.flow_usd
        self.cash += frame.flow_usd
        self.flows += frame.flow_usd
        if min(self.peak, self.day_start) <= ZERO:
            raise ValueError("invalid_external_flow")
        self.settle(frame, markets)
        equity = self.marked(markets)
        self.peak = max(self.peak, equity)
        b = self.prepare(frame, equity, markets)
        if self.arm == "pool":
            self.facts = {f.intent: f for f in frame.pool_signals}
            settings = pool_study.settings(self.tape.pool, b, frame.pool_signals,
                                           self.profiles, self.closed, self.pinned,
                                           history_at=self.history_at, history_gaps=self.history_gaps)
            hold = self.reservation if self.released_ms is None else None
            records = pool_study.evaluations(b, settings, preference=hold)
            if hold and hold.active(self.at):
                release = next((i for i in b.intents if hold.applies(i.strategy_id, i.result_revision, i.asset)), None)
                if release:
                    self.released_ms = self.at
                    self.release_signal = release.intent_id
        else:
            records = ledger.evaluations(b)
        self.path.batches.append(records)
        if not records["complete"]:
            self.gaps.update(records["summary"]["reasons"])
        if frame.reconstructed:
            self.gaps["reconstructed"] += 1
        self.enter(
            b, markets, {a.asset: a for a in frame.entries}, records["decisions"]
        )
        self.history = identity(
            self.history,
            b.batch_id,
            sorted((a.asset, a.quote, a.refused) for a in frame.entries),
            sorted(frame.funding),
            frame.flow_usd,
        )
        equity = self.marked(markets)
        self.peak = max(self.peak, equity)
        self.max_drawdown = max(self.max_drawdown, ONE - equity / self.peak)
        self.daily[self.current_day] += equity - self.previous - frame.flow_usd
        self.last_equity = self.previous = equity
        post = b.snapshot.model_copy(
            update={
                "exposures": tuple(
                    p.exposure(markets[p.intent.asset]) for p in self.positions
                ),
                "equity_usd": max(Decimal("1e-18"), equity),
            }
        )
        book = measure(post, b.policy)
        self.peak_gross = max(self.peak_gross, book.used.get("gross", ZERO))
        self.peak_signed = max(
            self.peak_signed,
            sum((abs(qty) * markets[k].mark for k, qty in book.signed.items()), ZERO),
        )
        if self.arm == "pool":
            risk = pool_risk.measure(post, b.policy, self.tape.pool.limits, self.tape.pool.routes, post.exposures)
            self.peak_margin = max(self.peak_margin, risk.get("margin"))
            self.peak_stress = max(self.peak_stress, risk.get("pool_stress"))
            if post.exposures and risk.reasons:
                self.incidents.update(risk.reasons)
        elif book.overages():
            self.incidents["budget_breach"] += 1

    def finish(self) -> Path:
        elapsed = self.at - self.tape.frames[0].batch.snapshot.as_of_ms
        net = self.last_equity - self.start - self.flows
        held = (
            self.marked(
                {m.asset: m for m in self.tape.frames[-1].batch.snapshot.markets}
            )
            - self.cash
        )
        values = sorted(self.daily.values())
        tail = values[: max(1, (len(values) + 19) // 20)]
        fee_bps = self.fees / self.turnover * 10000 if self.turnover else None
        complete = self.decision_notional and not any(
            self.gaps[k]
            for k in (
                "missing_benchmark",
                "missing_quote",
                "two_sided_quote_missing",
                "stale_arrival",
                "arrival_crossed_day",
            )
        )
        median, p95 = percentile(self.latency, 50), percentile(self.latency, 95)
        for p in self.positions:
            self.longest = max(self.longest, self.at - p.opened)
        cumulative = ZERO
        cumulative_usd: dict[str, str] = {}
        for day, change in sorted(self.daily.items()):
            cumulative += change
            cumulative_usd[str(day)] = fmt(cumulative)
        self.path.report = {
            "arm": self.arm,
            "suppressed": dict(self.suppressed),
            "entry_signals": self.counts["candidates"] - sum(self.suppressed.values()),
            "exit_triggers": dict(self.exit_reasons),
            "profile_sized": self.counts["profile_sized"],
            "mode": self.tape.mode,
            "initial_usd": fmt(self.start),
            "end_usd": fmt(self.last_equity),
            "net_usd": fmt(net),
            "flow_usd": fmt(self.flows),
            "opening_to_mark_usd": fmt(held),
            "daily_usd": {str(day): fmt(value) for day, value in self.daily.items()},
            "cumulative_usd": cumulative_usd,
            "fees_usd": fmt(self.fees),
            "fee_bps": _dollars(fee_bps),
            "funding_usd": fmt(self.funding),
            "turnover_usd": fmt(self.turnover),
            "max_drawdown": fmt(self.max_drawdown),
            "break_even_cost_bps": fmt((net + self.fees) * 10000 / self.turnover)
            if self.turnover
            else None,
            "peak_gross_usd": fmt(self.peak_gross),
            "peak_signed_usd": fmt(self.peak_signed),
            "p50_latency_ms": int(median) if median is not None else None,
            "p95_latency_ms": int(p95) if p95 is not None else None,
            "longest_holding_ms": self.longest,
            "invested_fraction": fmt(Decimal(self.invested) / elapsed)
            if elapsed
            else None,
            "remaining_positions": len(self.positions),
            "participation": fmt(
                Decimal(self.counts["fills"]) / self.counts["eligible"]
            )
            if self.counts["eligible"]
            else None,
            "risk_range_usd": fmt(max(self.awards) - min(self.awards))
            if self.awards
            else None,
            "shortfall_usd": fmt(self.shortfall) if complete else None,
            "shortfall_bps": fmt(self.shortfall * 10000 / self.decision_notional)
            if complete
            else None,
            "tight_shortfall_usd": fmt(self.tight) if complete else None,
            "markout_usd": fmt(self.markout)
            if self.counts["fills"] and not self.gaps["missing_markout"]
            else None,
            "tail_loss_usd": fmt(max(ZERO, -sum(tail, ZERO) / len(tail))),
            "gaps": dict(self.gaps),
            "safety_incidents": dict(self.incidents),
            "by_family": {k: dict(v) for k, v in self.family.items()},
            "family_pnl_usd": {k: fmt(v) for k, v in self.family_pnl.items()},
            "realized_by_asset_usd": {k: fmt(v) for k, v in self.by_asset.items()},
            "reasons": dict(self.reasons),
            **{
                k: self.counts[k]
                for k in (
                    "candidates",
                    "eligible",
                    "proposed",
                    "attempts",
                    "fills",
                    "refusals",
                    "partials",
                    "closes",
                    "tight_fills",
                    "skipped",
                    "held",
                    "halts",
                )
            },
        }
        if self.tape.pool:
            self.path.report["max_signal_age_ms"] = int(max(self.signal_age)) if self.signal_age else None
            if self.arm == "pool":
                self.path.report["funnel"] = {
                    key: self.counts[key] for key in (
                        "candidates", "ungated", "size_feasible", "proposed", "attempts",
                        "fills", "costed_fills", "closes",
                    )
                }
                self.path.report["peak_exit_margin_usd"] = fmt(self.peak_margin)
                self.path.report["peak_pool_stress_usd"] = fmt(self.peak_stress)
        if self.reservation:
            self.path.report["release_ms"] = self.released_ms or self.reservation.expires_ms
            self.path.report["release_signal"] = self.release_signal
        return self.path


def simulate(
    tape: Replay,
    progress: Callable[[int, int], None] | None = None,
    *,
    registration: dict | None = None,
) -> Experiment:
    """Run the same published decision function, with no persistence or external reads."""
    run_id = tape.run_id
    paths, stress_paths = [], []
    arms = ("strict", "pool") if tape.pool else ARMS
    reservation = tape.pool.reservation if tape.pool else None
    run_extra = bool(reservation and reservation.cap_usd)
    alternate: list[Path] = []
    done, total = 0, 2 * (len(arms) + int(run_extra)) * len(tape.frames)
    with localcontext() as ctx:
        ctx.prec = 48
        for stressed in (False, True):
            for i, arm in enumerate((*arms, "pool") if run_extra else arms):
                extra = i == len(arms)
                state = Simulator(tape, arm, adverse=stressed, reservation=reservation if extra else None)
                for offset in range(0, len(tape.frames), pool_study.CHUNK):
                    for frame in tape.frames[offset:offset + pool_study.CHUNK]:
                        if progress:
                            progress(done, total)
                        state.step(frame)
                        done += 1
                path = state.finish()
                if extra:
                    alternate.append(path)
                elif stressed:
                    path.report["run_id"] = f"{run_id}.{arm}.adverse"
                    stress_paths.append(path)
                else:
                    path.report["run_id"] = f"{run_id}.{arm}"
                    paths.append(path)
        if progress:
            progress(done, total)
        reports = [p.report for p in paths]
        adverse = [p.report for p in stress_paths]
        comparison = scorecard.compare(
            tape, reports, adverse, registration=registration
        )
        if reservation:
            from forven.portfolio.pool_priority import compare
            comparison["reservation"] = compare(
                tape, (paths[-1], stress_paths[-1]), tuple(alternate), comparison
            )
    return Experiment(
        run_id,
        paths,
        stress_paths,
        {
            "run_id": run_id,
            "mode": tape.mode,
            "provenance": tape.provenance,
            "signal_basis": tape.signal_basis,
            "retired_minimum": retired.impact(tape),
            "schema_version": 1,
            "frames": len(tape.frames),
            "from_ms": tape.frames[0].batch.snapshot.as_of_ms,
            "to_ms": tape.frames[-1].batch.snapshot.as_of_ms,
            "arms": reports,
            "adverse": adverse,
            "standards": tape.standards.model_dump(mode="json")
            if tape.standards
            else None,
            "fee_bps": fmt(tape.fee_bps),
            "adverse_fee_bps": fmt(tape.adverse_fee_bps),
            "comparison": comparison,
            "registration": registration,
            "cash_usd": "0",
            "activation_allowed": False,
        },
    )
