"""Immutable, versioned portfolio contracts. Times are UTC epoch milliseconds.

Only opaque identifiers and explicitly enumerated data enter the evidence log.
No raw strategy definitions, credential material or wallet addresses belong here.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    StrictBool,
    StrictInt,
    model_validator,
)

from forven.portfolio.sizing import ONE, ZERO, decimal, fmt

ENGINE = "portfolio-1"
Number = Annotated[
    Decimal,
    BeforeValidator(decimal),
    PlainSerializer(fmt, return_type=str, when_used="json"),
]
Amount = Annotated[Number, Field(ge=ZERO)]
Positive = Annotated[Number, Field(gt=ZERO)]
Fraction = Annotated[Number, Field(gt=ZERO, le=ONE)]
Millis = Annotated[StrictInt, Field(ge=0, le=253402300799999)]
Key = Annotated[
    str, Field(min_length=1, max_length=160, pattern=r"^[A-Za-z0-9_.:+/@-]+$")
]
Side = Literal["long", "short"]
Mode = Literal["observe", "paper", "shadow", "replay", "rehearsal", "mandated"]


def encode(value: Any) -> str:
    """Canonical JSON. Fail on non-finite or unsupported input."""

    def default(obj: Any) -> Any:
        if isinstance(obj, BaseModel):
            return obj.model_dump(mode="json")
        if isinstance(obj, Decimal):
            return fmt(obj)
        raise TypeError(type(obj).__name__)

    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), default=default, allow_nan=False
    )


def identity(*fields: object) -> str:
    return hashlib.sha256(encode(fields).encode()).hexdigest()


class Frozen(BaseModel):
    model_config = ConfigDict(
        frozen=True, extra="forbid", allow_inf_nan=False, revalidate_instances="always"
    )


class Scope(Frozen):
    network: Literal["mainnet", "testnet", "simulation", "unknown"]
    wallet: Key
    book: Key
    profile: Key

    @model_validator(mode="after")
    def opaque_wallet(self) -> Scope:
        if self.wallet.lower().startswith("0x") or len(self.wallet) > 32:
            raise ValueError("use an opaque wallet alias")
        return self

    @property
    def key(self) -> str:
        return identity(self)


class Source(Frozen):
    name: Key
    as_of_ms: Millis
    received_ms: Millis
    revision: Key
    sequence: Millis | None = None


class Quote(Frozen):
    at_ms: Millis
    received_ms: Millis
    bid: Positive
    ask: Positive
    bid_units: Amount
    ask_units: Amount

    @model_validator(mode="after")
    def valid_quote(self) -> Quote:
        if self.ask < self.bid or self.received_ms < self.at_ms:
            raise ValueError("invalid_quote")
        return self

    @property
    def actionable(self) -> bool:
        return self.bid < self.ask and min(self.bid_units, self.ask_units) > ZERO

    @property
    def mid(self) -> Decimal:
        return (self.ask + self.bid) / 2


class Market(Frozen):
    asset: Key
    mark: Positive
    step: Positive
    tick: Positive
    minimum_usd: Positive
    revision: Key
    at_ms: Millis
    # Upper valuation is independent of an adverse sell limit.
    upper_price: Positive
    coin_leverage: Positive
    disaster_stop: Positive | None = None
    quote: Quote | None = None


class Exposure(Frozen):
    key: Key
    strategy_id: Key
    asset: Key
    side: Side
    family: Key
    cluster: Key
    stage: Key
    units: Positive
    entry: Positive
    stop: Positive
    margin_usd: Amount
    remaining_cost_usd: Amount
    kind: Literal["open", "pending", "carry"] = "open"
    protected: StrictBool
    # For an uncertain remainder the original authorization remains fully charged.
    reserved_risk_usd: Amount | None = None
    trade_id: Key | None = None
    reservation_id: Key | None = None


class VenuePosition(Frozen):
    asset: Key
    signed_units: Number


class PortfolioSnapshot(Frozen):
    scope: Scope
    as_of_ms: Millis
    generation: Millis
    equity_usd: Positive
    start_usd: Positive
    high_water_usd: Positive
    daily_floor_usd: Amount
    drawdown_floor_usd: Amount
    halted: StrictBool
    reconciled: StrictBool
    exits_verified: StrictBool
    sources: tuple[Source, ...]
    markets: tuple[Market, ...]
    positions: tuple[VenuePosition, ...]
    exposures: tuple[Exposure, ...]
    # Missing correlation is safe only with an explicitly approved gross fallback.
    correlation_known: StrictBool
    free_slots: Amount | None = None
    issues: tuple[Key, ...] = ()

    @property
    def snapshot_id(self) -> str:
        return identity(ENGINE, self)


class Pool(Frozen):
    dimension: Literal["asset", "side", "family", "cluster", "stage", "strategy_id"]
    value: Key
    limit_usd: Amount

    @property
    def key(self) -> str:
        return f"{self.dimension}:{self.value}"


class PolicySnapshot(Frozen):
    revision: Key
    scope: Scope
    effective_ms: Millis
    expires_ms: Millis
    max_age_ms: Annotated[StrictInt, Field(gt=0)]
    approval: Key | None
    # Absence of a reviewed capital basis is an ineligibility, never wallet equity.
    reference_usd: Positive | None
    reference_fraction: Fraction | None
    per_order_usd: Amount
    total_usd: Amount
    margin_usd: Amount
    gross_usd: Amount
    signed_asset_usd: Amount
    stress_usd: Amount
    gap_fraction: Amount
    watcher_fraction: Amount
    pools: tuple[Pool, ...]
    gross_fallback: StrictBool
    require_slots: StrictBool
    allocation: Literal["constrained", "sequential", "equal"] = "constrained"
    ranking: Literal["time", "evidence"] = "time"
    drawdown_scale: Fraction = ONE
    cost_revision: Key

    @model_validator(mode="after")
    def valid_policy(self) -> PolicySnapshot:
        if self.expires_ms <= self.effective_ms or len(
            {p.key for p in self.pools}
        ) != len(self.pools):
            raise ValueError("invalid_policy")
        return self


class EntryIntent(Frozen):
    scope: Scope
    source: Literal["scanner", "manual", "bot"]
    strategy_id: Key
    result_revision: Key
    asset: Key
    timeframe: Key
    side: Side
    family: Key
    cluster: Key
    stage: Key
    bar_ms: Millis
    known_ms: Millis
    cutoff_ms: Millis
    expires_ms: Millis
    ordinal: Millis = 0
    request_id: Key | None = None
    order_type: Literal["ioc"] = "ioc"
    sizing_mode: Literal["full", "fixed", "fraction", "atr", "kelly"]
    reference_usd: Positive
    full_units: Positive
    full_risk_usd: Positive
    stage_fraction: Fraction
    strategy_cap_usd: Positive
    liquidity_units: Amount
    leverage: Positive
    worst_price: Positive
    stop: Positive
    target: Positive | None = None
    fees_per_unit: Amount
    slip_per_unit: Amount
    funding_per_unit: Amount
    metadata_revision: Key
    cost_revision: Key
    gate: Key | None = None
    evidence_score: Number | None = None
    uncertainty: Amount | None = None
    diversification: Number | None = None
    verified_costs: StrictBool = False
    first_quote: Quote | None = None
    legacy_units: Amount | None = None
    legacy_reference_usd: Positive | None = None
    legacy_risk_usd: Positive | None = None
    atr: Positive | None = None
    atr_ms: Millis | None = None
    evidence_ms: Millis | None = None
    profile_revision: Key | None = None
    profile_history: Key | None = None
    closed_count: Millis | None = None
    occupied_usd: Amount | None = None

    @model_validator(mode="after")
    def request_identity(self) -> EntryIntent:
        if self.source != "scanner" and not self.request_id:
            raise ValueError("request_id_required")
        return self

    @property
    def intent_id(self) -> str:
        # Never include a policy, model revision, quantity, timestamp of retry or mode.
        if self.source != "scanner":
            return identity(self.scope, self.source, self.request_id)
        return identity(
            self.scope,
            self.source,
            self.strategy_id,
            self.asset,
            self.side,
            self.timeframe,
            self.bar_ms,
            self.ordinal,
        )


class Member(Frozen):
    strategy_id: Key
    source: Literal["scanner", "manual", "bot"] = "scanner"
    outcome: Literal["candidates", "no_signal", "ineligible", "failed"]
    reason: Key | None = None


class Batch(Frozen):
    mode: Mode
    run_id: Key
    snapshot: PortfolioSnapshot
    policy: PolicySnapshot
    expected: tuple[Key, ...]
    members: tuple[Member, ...]
    intents: tuple[EntryIntent, ...]
    deadline_ms: Millis

    @model_validator(mode="after")
    def canonical(self) -> Batch:
        if self.expected != tuple(sorted(set(self.expected))):
            raise ValueError("invalid_roster")
        if self.members != tuple(sorted(self.members, key=lambda m: m.strategy_id)):
            raise ValueError("unsorted_members")
        if self.intents != tuple(sorted(self.intents, key=lambda i: i.intent_id)):
            raise ValueError("unsorted_intents")
        return self

    @property
    def roster_digest(self) -> str:
        return identity(
            self.expected, [(m.strategy_id, m.source) for m in self.members]
        )

    @property
    def batch_id(self) -> str:
        return identity(ENGINE, self)


class AllocationDecision(Frozen):
    batch_id: Key
    snapshot_id: Key
    intent_id: Key
    mode: Mode
    policy_revision: Key
    strategy_id: Key
    asset: Key
    side: Side
    source: Key
    stage: Key
    family: Key
    outcome: Literal["proposed", "held", "skipped"]
    reasons: tuple[Key, ...]
    rank: int
    competitor_ids: tuple[Key, ...]
    full_units: Positive
    stage_units: Amount
    stage_risk_usd: Amount
    worst_price: Positive
    rounded_stop: Positive | None
    cost_per_unit: Amount
    loss_per_unit: Amount | None
    minimum_units: Amount | None
    minimum_risk_usd: Amount | None
    rounded_units: Amount | None
    approved_units: Amount
    risk_usd: Amount
    margin_usd: Amount
    signed_delta: Number
    expires_ms: Millis
    constraints: tuple[tuple[str, Number], ...]
    engine: Literal["portfolio-1"] = ENGINE

    @property
    def decision_id(self) -> str:
        return identity(self)
