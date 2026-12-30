"""Point-in-time history for local portfolio experiments.

Timestamps are UTC milliseconds. The caller supplies already-authorized
development or prospective observations, never a filesystem path or holdout.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, SerializerFunctionWrapHandler, StrictBool, StrictInt, model_serializer, model_validator

from forven.portfolio.models import (
    Amount,
    Batch,
    Fraction,
    Frozen,
    Key,
    Millis,
    Number,
    Positive,
    Quote,
    Side,
    identity,
)
from forven.portfolio.pool_path import Span
from forven.portfolio.pool_study import MAX_SCANS, SignalFact, Study
from forven.portfolio.profiles import Contract
from forven.portfolio.retired import MinimumBasis
from forven.portfolio.sizing import ZERO

DAY = 86_400_000
Arm = Literal["strict", "reference", "equal", "constrained", "ranked", "drawdown", "pool"]
ARMS: tuple[Arm, ...] = (
    "strict",
    "reference",
    "equal",
    "constrained",
    "ranked",
    "drawdown",
)


class Observation(Frozen):
    stream: Literal["price", "regime", "funding", "eligibility", "cost"]
    asset: Key
    interval: Key
    at_ms: Millis
    available_ms: Millis
    revision: Key
    value: Number


class AsOfHistory:
    """Apply both time cutoffs before taking a tail. Late revisions stay late."""

    def __init__(self, rows: tuple[Observation, ...]) -> None:
        index: dict[tuple, dict[tuple, Observation]] = defaultdict(dict)
        for row in rows:
            if row.available_ms < row.at_ms:
                raise ValueError("negative_reporting_delay")
            key = (row.stream, row.asset, row.interval)
            stamp = (row.available_ms, row.at_ms)
            if index[key].setdefault(stamp, row) != row:
                raise ValueError("conflicting_history")
        self.streams = {k: tuple(v[i] for i in sorted(v)) for k, v in index.items()}
        self.cache: dict[tuple, tuple[Observation, ...]] = {}

    def window(
        self, stream: str, asset: str, interval: str, cutoff: int, n: int
    ) -> tuple[Observation, ...]:
        if n < 1:
            raise ValueError("window")
        series = self.streams.get((stream, asset, interval), ())
        end = bisect_right(series, cutoff, key=lambda r: r.available_ms)
        # The index is immutable and privately owned, so the end offset identifies
        # the last available revision in this stream.
        key = (stream, asset, interval, cutoff, n, end)
        if key not in self.cache:
            complete = {o.at_ms: o for o in series[:end] if o.at_ms <= cutoff}
            self.cache[key] = tuple(complete[t] for t in sorted(complete)[-n:])
        return self.cache[key]

    def correlation(
        self,
        a: str,
        b: str,
        interval: str,
        cutoff: int,
        n: int,
    ) -> Decimal | None:
        def returns(asset: str) -> dict[tuple[int, int], Decimal]:
            prices = self.window("price", asset, interval, cutoff, n + 1)
            return {
                (p.at_ms, q.at_ms): q.value / p.value - 1
                for p, q in zip(prices, prices[1:])
                if p.value > 0 and q.value > 0
            }

        x, y = returns(a), returns(b)
        periods = sorted(x.keys() & y.keys())
        if n < 2 or len(periods) < n:
            return None
        mx = sum(x[t] for t in periods) / n
        my = sum(y[t] for t in periods) / n
        vx = sum((x[t] - mx) ** 2 for t in periods)
        vy = sum((y[t] - my) ** 2 for t in periods)
        if not vx or not vy:
            return None
        return sum((x[t] - mx) * (y[t] - my) for t in periods) / (vx * vy).sqrt()


class Arrival(Frozen):
    asset: Key
    quote: Quote
    horizon: Quote | None = None
    markout: Quote | None = None
    refused: StrictBool = False

    @model_validator(mode="after")
    def ordered(self) -> Arrival:
        for future in (self.horizon, self.markout):
            if future and future.at_ms < self.quote.received_ms:
                raise ValueError("benchmark_before_arrival")
        return self


class Frame(Frozen):
    batch: Batch
    regime: Key
    entries: tuple[Arrival, ...]
    # Exits happen before the new batch, using only then-available quotes.
    exit_strategies: tuple[Key, ...] = ()
    exit_legs: tuple[tuple[Key, Key], ...] = ()
    exit_sides: tuple[tuple[Key, Key, Side], ...] = ()
    watch: tuple[Span, ...] = Field(default=(), max_length=4096)
    funding: tuple[tuple[Key, Number], ...] = ()
    flow_usd: Number = ZERO
    pool_signals: tuple[SignalFact, ...] = ()
    opening_equity_usd: Positive | None = None
    # Verified UTC-midnight prices, shared across the independent books.
    opening_prices: dict[Key, Positive] = Field(default_factory=dict, max_length=128)
    watcher_down: StrictBool = False
    reconstructed: StrictBool = False
    funding_complete: StrictBool | None = None
    # Audit-only inputs. Never incorporated into a decision or its history.
    retired_minima: tuple[MinimumBasis, ...] = Field(default=(), max_length=128)

    @model_serializer(mode="wrap")
    def serialize(self, handler: SerializerFunctionWrapHandler) -> dict:
        result = handler(self)
        if not self.watch:
            result.pop("watch", None)
        if not self.exit_sides:
            result.pop("exit_sides", None)
        if not self.pool_signals:
            result.pop("pool_signals", None)
        if not self.opening_prices:
            result.pop("opening_prices", None)
        if self.opening_equity_usd is None:
            result.pop("opening_equity_usd", None)
        return result

    @model_validator(mode="after")
    def causal(self) -> Frame:
        b, snapshot = self.batch, self.batch.snapshot
        facts = {f.intent for f in self.pool_signals}
        if len(facts) != len(self.pool_signals) or not facts.issubset(i.intent_id for i in b.intents):
            raise ValueError("ambiguous_pool_signals")
        if (
            b.mode not in ("paper", "shadow", "replay")
            or snapshot.scope.network != "simulation"
        ):
            raise ValueError("simulation_only")
        if self.watch and (len(snapshot.markets)!=1 or self.funding):
            raise ValueError("ambiguous_watch_market")
        if b.policy.scope != snapshot.scope or any(
            i.scope != snapshot.scope for i in b.intents
        ):
            raise ValueError("scope_changed")
        if snapshot.exposures or any(p.signed_units for p in snapshot.positions):
            raise ValueError("replay_owns_its_book")
        if len({a.asset for a in self.entries}) != len(self.entries) or len(
            dict(self.funding)
        ) != len(self.funding):
            raise ValueError("duplicate_market_event")
        if any(a.quote.at_ms < snapshot.as_of_ms for a in self.entries):
            raise ValueError("arrival_before_decision")
        if self.retired_minima:
            ids = {r.intent_id for r in self.retired_minima}
            if len(ids) != len(self.retired_minima) or not ids.issubset(
                i.intent_id
                for i in b.intents
                if i.source == "scanner" and i.stage == "probation"
            ):
                raise ValueError("unmatched_minimum_basis")
        # Settlement precedes allocation. Reject a future mark or trigger
        # before it can close an existing leg, change equity or free a slot.
        at = snapshot.as_of_ms
        if any(
            m.at_ms > at or (m.quote and m.quote.received_ms > at)
            for m in snapshot.markets
        ):
            raise ValueError("future_market")
        if any(not i.bar_ms <= i.known_ms <= at or i.cutoff_ms > at for i in b.intents):
            raise ValueError("future_trigger")
        if (
            len(set(self.exit_sides)) != len(self.exit_sides)
            or any(s in self.exit_strategies or (s,a) in self.exit_legs for s,a,_ in self.exit_sides)
            or len(set(self.exit_legs)) != len(self.exit_legs)
            or len(set(self.exit_strategies)) != len(self.exit_strategies)
            or any(strategy in self.exit_strategies for strategy, _ in self.exit_legs)
        ):
            raise ValueError("invalid_exit_trigger")
        if (
            len(b.intents) > 128
            or len(snapshot.markets) > 128
            or len(b.expected) > 500
            or len(self.exit_sides) > 500
            or len(self.exit_legs) > 500
            or len(self.exit_strategies) > 500
            or len(b.policy.pools) > 256
        ):
            raise ValueError("frame_too_large")
        if len({m.asset for m in snapshot.markets}) != len(snapshot.markets):
            raise ValueError("market_conflict")
        return self


class Standards(Frozen):
    """Frozen before evaluation. No default minimum return or auto-activation."""

    declared_ms: Millis
    development_end_ms: Millis
    evaluation_ms: Millis
    end_ms: Millis
    primary: Arm
    benchmark: Arm
    min_daily_gain_usd: Amount
    operating_cost_usd_per_day: Amount
    block_days: Annotated[StrictInt, Field(ge=1, le=90)]
    min_blocks: Annotated[StrictInt, Field(ge=2, le=365)]
    min_regimes: Annotated[StrictInt, Field(ge=1, le=50)]
    min_participation: Fraction
    max_drawdown: Fraction
    max_tail_loss_usd: Amount
    max_p95_latency_ms: Millis
    max_shortfall_bps: Amount
    # Freeze observation times. A next quote may lag the requested instant
    # by a predeclared amount but cannot precede it.
    horizon_after_decision_ms: Millis | None = None
    markout_after_arrival_ms: Millis | None = None
    benchmark_tolerance_ms: Millis | None = None
    comparisons: Annotated[StrictInt, Field(ge=1, le=100)]
    rationale: Key

    @model_validator(mode="after")
    def ordered(self) -> Standards:
        if (
            not self.development_end_ms
            <= self.declared_ms
            < self.evaluation_ms
            < self.end_ms
        ):
            raise ValueError("windows_overlap")
        if (
            self.primary == self.benchmark
            or self.end_ms - self.evaluation_ms > DAY * 1096
        ):
            raise ValueError("invalid_comparison")
        delay = self.benchmark_tolerance_ms
        horizon, markout = self.horizon_after_decision_ms, self.markout_after_arrival_ms
        if any(v is not None for v in (delay, horizon, markout)) and (
            delay is None
            or not horizon
            or not markout
            or delay >= min(horizon, markout)
        ):
            raise ValueError("benchmark_schedule_invalid")
        return self


class Replay(Frozen):
    mode: Literal["paper", "shadow", "replay"] = "replay"
    provenance: Literal["synthetic", "development", "prospective"]
    frames: Annotated[tuple[Frame, ...], Field(min_length=1, max_length=MAX_SCANS)]
    pool: Study | None = None
    fee_bps: Annotated[Amount, Field(le=1000)]
    adverse_fee_bps: Annotated[Amount, Field(le=2000)]
    exit_slippage_bps: Annotated[Amount, Field(le=5000)]
    late_ms: Millis
    standards: Standards | None = None
    profiles: tuple[Contract, ...] = Field(default=(), max_length=500)
    expected_scans: tuple[Millis, ...] = Field(default=(), max_length=MAX_SCANS)

    @model_serializer(mode="wrap")
    def serialize(self, handler: SerializerFunctionWrapHandler) -> dict:
        result = handler(self)
        if self.pool is None:
            result.pop("pool", None)
        return result

    @property
    def signal_basis(self) -> str:
        """A supplied candidate list alone cannot establish a full path comparison."""
        declared = {p.key for p in self.profiles if p.position_rules is not None}
        if not declared:
            return "recorded"
        if len(declared) != len(self.profiles) or any(
            i.source != "scanner" or (i.strategy_id, i.result_revision) not in declared
            for frame in self.frames
            for i in frame.batch.intents
        ):
            return "mixed"
        return "raw_triggers"

    @model_validator(mode="after")
    def consistent(self) -> Replay:
        first = self.frames[0].batch
        if self.pool:
            if not self.standards:
                raise ValueError("pool_criteria_required")
            self.pool.validate_plan(self.profiles, self.standards, first.snapshot.equity_usd)
        elif self.standards and "pool" in (self.standards.primary, self.standards.benchmark):
            raise ValueError("pool_design_missing")
        if len({profile.key for profile in self.profiles}) != len(self.profiles):
            raise ValueError("conflicting_profiles")
        cutoff = (
            self.standards.declared_ms if self.standards else first.snapshot.as_of_ms
        )
        if any(p.known_ms > cutoff for p in self.profiles):
            raise ValueError("future_profile")
        if sum(len(p.warmup) for p in self.profiles) > 50_000:
            raise ValueError("warmup_too_large")
        if tuple(sorted(set(self.expected_scans))) != self.expected_scans:
            raise ValueError("invalid_scan_schedule")
        if self.standards and any(
            not self.standards.evaluation_ms <= t < self.standards.end_ms
            for t in self.expected_scans
        ):
            raise ValueError("schedule_outside_window")
        if self.adverse_fee_bps < self.fee_bps:
            raise ValueError("invalid_cost_sensitivity")
        if sum(len(frame.batch.intents) for frame in self.frames) > 12_000:
            raise ValueError("too_many_decisions")
        previous = -1
        revisions: dict[str, str] = {}
        rules = {p.key for p in self.profiles if p.position_rules is not None}
        for frame in self.frames:
            b = frame.batch
            legs = set()
            for signal in b.intents:
                if (signal.strategy_id, signal.result_revision) not in rules:
                    continue
                leg = signal.strategy_id, signal.asset
                if leg in legs:
                    raise ValueError("ambiguous_leg_trigger")
                if signal.gate in {"position_open", "exit_cooldown", "exit_this_scan"}:
                    raise ValueError("preconditioned_trigger")
                legs.add(leg)
            if (
                b.snapshot.scope != first.snapshot.scope
                or b.snapshot.as_of_ms <= previous
            ):
                raise ValueError("out_of_order_or_changed_scope")
            if (
                self.standards
                and not self.standards.evaluation_ms
                <= b.snapshot.as_of_ms
                < self.standards.end_ms
            ):
                raise ValueError("outside_evaluation")
            if self.standards and b.policy.effective_ms > self.standards.declared_ms:
                raise ValueError("policy_not_frozen")
            if revisions.setdefault(b.policy.revision, identity(b.policy)) != identity(
                b.policy
            ):
                raise ValueError("policy_revision_conflict")
            previous = max(
                [b.snapshot.as_of_ms, *(a.quote.received_ms for a in frame.entries)]
            )
        if previous - first.snapshot.as_of_ms > 1096 * DAY:
            raise ValueError("window_too_large")
        if self.standards and previous >= self.standards.end_ms:
            raise ValueError("late_arrival")
        return self

    @property
    def run_id(self) -> str:
        from forven.portfolio.models import ENGINE

        return identity(ENGINE, self)
