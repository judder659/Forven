"""Immutable inputs and receipts shared by replay, paper and the pool order guard."""

from __future__ import annotations

from decimal import Decimal, localcontext
from typing import Annotated, Literal

from pydantic import (
    Field,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictInt,
    model_serializer,
    model_validator,
)

from forven.portfolio.models import (
    Amount,
    Fraction,
    Frozen,
    Key,
    Millis,
    Number,
    Positive,
    identity,
)
from forven.portfolio.profiles import Contract
from forven.portfolio.sizing import ONE, ZERO


def unsized_return(
    net_usd: Decimal, opening_value: Decimal, leverage: Decimal
) -> Decimal:
    """Kernel's pre-size Kelly observation, after costs and signed funding."""
    if opening_value <= ZERO or leverage <= ZERO:
        raise ValueError("invalid_return_basis")
    with localcontext() as ctx:
        ctx.prec = 48
        return net_usd * leverage / opening_value


class Limits(Frozen):
    """Study values. Never infer approval from the presence of this record."""

    revision: Key
    share: Fraction = Decimal(".15")
    anchor: Positive = Decimal(125)
    basis_cap: Fraction = Decimal(".9")
    initial: Fraction = Decimal(".01")
    coin: Fraction = Decimal(".01")
    emergency: Fraction = Decimal(".015")
    total: Fraction = Decimal(".01")
    margin: Fraction = Decimal(".8")
    # Hard account limits may be tightened before registration. These are
    # fractions of current equity, independent of the study's dollar caps.
    open_risk: Annotated[Fraction, Field(le=Decimal(".05"))] = Decimal(".05")
    order_notional: Fraction = ONE
    asset_notional: Annotated[Positive, Field(le=Decimal("1.5"))] = Decimal("1.5")
    gross_notional: Annotated[Positive, Field(le=Decimal("2"))] = Decimal("2")
    day_loss: Fraction = Decimal(".03")
    drawdown: Fraction = Decimal(".05")
    gap: Fraction = Decimal(".005")
    stop_slip: Fraction = Decimal(".10")
    max_ioc: Annotated[Fraction, Field(le=Decimal(".02"))] = Decimal(".02")
    entry_min: Positive = Decimal(12)
    exit_min: Positive = Decimal("10.20")
    leverage: Positive = Decimal(3)
    consent_ttl_ms: Annotated[StrictInt, Field(gt=0, le=86_400_000)] = 3_600_000

    @model_serializer(mode="wrap")
    def serialize(self, handler: SerializerFunctionWrapHandler) -> dict:
        # Preserve prior decision identifiers at the original hard ceilings.
        data = handler(self)
        for field in (
            "open_risk",
            "order_notional",
            "asset_notional",
            "gross_notional",
        ):
            if getattr(self, field) == Limits.model_fields[field].default:
                data.pop(field, None)
        return data

    @model_validator(mode="after")
    def bounds(self) -> Limits:
        if (
            self.total > Decimal(".05")
            or self.margin > Decimal(".80")
            or self.initial > Decimal(".02")
            or self.leverage > 3
            or self.stop_slip < Decimal(".10")
            or self.stop_slip >= ONE
            or self.gap >= ONE
            or min(self.entry_min, self.exit_min) < 10
        ):
            raise ValueError("unsafe_pool_limits")
        return self


class Route(Frozen):
    """Fresh evidence for an instrument. Order size alone cannot establish support."""

    asset: Key
    revision: Key
    size_decimals: Annotated[StrictInt, Field(ge=0, le=6)]
    max_leverage: Positive
    max_notional: Positive
    maintenance: Fraction
    no_fill_move: Fraction
    protection_verified: StrictBool
    recovery_verified: StrictBool
    cross: StrictBool
    # A non-cross route needs its own retained, signed isolation drill.
    isolated_proof: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    can_reopen: StrictBool
    # Absolute adverse price bounds after gap, funding and emergency recovery.
    lower_price: Positive | None = None
    reversal_verified: StrictBool = False
    # Independent route-matrix proof that any one-lot IOC residue can be
    # protected, monitored and resolved, including cancellation of the parent.
    # This never grants a minimum-size exemption for a planned order.
    partial_recovery: StrictBool = False
    # Additional, exact full-close IOC permissions for unexpected residuals.
    # Positive counts in this instrument's integer lots. Never use for sizing.
    residual_lots: tuple[Annotated[StrictInt, Field(gt=0, le=1_000_000)], ...] = Field(
        default=(), max_length=256
    )

    @model_validator(mode="after")
    def residual_matrix(self) -> Route:
        if self.residual_lots and (
            tuple(sorted(set(self.residual_lots))) != self.residual_lots
            or not (
                self.partial_recovery
                and self.recovery_verified
                and self.protection_verified
            )
        ):
            raise ValueError("invalid_residual_matrix")
        return self

    @property
    def margin_supported(self) -> bool:
        return (
            self.isolated_proof is None
            if self.cross
            else bool(self.isolated_proof and self.max_leverage == ONE)
        )

    def allows_residual(self, units: Decimal) -> bool:
        return bool(
            self.residual_lots
            and self.partial_recovery
            and units > ZERO
            and units.scaleb(self.size_decimals) in self.residual_lots
        )

    @model_serializer(mode="wrap")
    def serialize(self, handler: SerializerFunctionWrapHandler) -> dict:
        data = handler(self)
        if not self.residual_lots:
            data.pop("residual_lots", None)
        if self.isolated_proof is None:
            data.pop("isolated_proof", None)
        return data


class Terms(Frozen):
    """Version-specific, precommitted state, independent of an incumbent slot order."""

    contract: Contract
    reference: Positive
    # Trial multipliers have to be validated for this exact contract.
    tiers: tuple[Fraction, ...] = ()
    stage: Literal["select", "trial", "normal", "exception"] = "select"
    pinned: Fraction | None = None
    compatible_leverages: tuple[Positive, ...] = ()
    tested_equity: Positive | None = None
    closes: tuple[Number, ...] | None = None
    # A time/indicator exit on a short needs a tested lower price bound.
    exit_low: Positive | None = None
    partial_exits: tuple[Fraction, ...] = Field(default=(), max_length=32)
    atr_fallback: Fraction | None = None
    consent_id: Key | None = None
    risk_cap_usd: Positive | None = None
    units_cap: Positive | None = None

    @model_validator(mode="after")
    def exact(self) -> Terms:
        if tuple(sorted(set(self.tiers))) != self.tiers or any(
            t not in (Decimal(".25"), Decimal(".5"), Decimal(".75")) for t in self.tiers
        ):
            raise ValueError("invalid_tiers")
        if self.stage == "trial":
            if not self.pinned or self.pinned not in self.tiers:
                raise ValueError("invalid_pinned_tier")
        elif self.pinned is not None:
            raise ValueError("unexpected_pin")
        if (self.stage == "exception") != (self.consent_id is not None):
            raise ValueError("invalid_consent_reference")
        if sum(self.partial_exits, ZERO) >= ONE:
            raise ValueError("invalid_exit_schedule")
        return self


class Measure(Frozen):
    name: Key
    used: Amount
    limit: Amount

    @property
    def excess(self) -> Decimal:
        return max(ZERO, self.used - self.limit)


class CoinRisk(Frozen):
    asset: Key
    long_units: Amount
    short_units: Amount
    signed_units: Number
    forward: Amount
    stress: Amount
    margin: Amount
    gross: Amount
    leverage: Positive
    long_trigger: Positive | None
    short_trigger: Positive | None


class Risk(Frozen):
    coins: tuple[CoinRisk, ...] = ()
    checks: tuple[Measure, ...] = ()
    reasons: tuple[Key, ...] = ()

    def get(self, name: str) -> Decimal:
        return next(x.used for x in self.checks if x.name == name)


class Size(Frozen):
    tier: Fraction
    units: Amount
    requested: Amount
    basis: Positive
    notional: Amount
    exit_notional: Amount
    limit: Positive
    stop: Positive
    target: Positive | None
    cost_per_unit: Amount
    initial: Amount
    forward: Amount
    stress: Amount
    min_entry: Positive
    min_exit: Positive
    exits: tuple[Amount, ...]
    blockers: tuple[Key, ...] = ()


class Fit(Frozen):
    status: Literal["trial", "normal_only", "neither", "unknown"]
    normal: Size | None = None
    trials: tuple[Size, ...] = ()
    selected: Size | None = None
    reasons: tuple[Key, ...] = ()


class Decision(Frozen):
    snapshot: Key
    policy: Key
    intent: Key
    strategy: Key
    asset: Key
    side: Literal["long", "short"]
    source: Key
    bar_ms: Millis
    expires_ms: Millis
    rank: int
    fit: Fit
    before: Risk
    after: Risk
    status: Literal["accepted", "blocked", "skipped", "unknown"]
    reasons: tuple[Key, ...]
    competitors: tuple[Key, ...]
    terms_digest: Key
    reservation: Key | None = None
    held_usd: Amount = ZERO

    @property
    def key(self) -> str:
        return identity("shared-pool-r8", self)


class Collateral(Frozen):
    """Independent cross-margin inventory at the same cut as prices and positions."""

    account: Key
    at_ms: Millis
    equity: Positive
    available: Amount
    charged: Amount
    net_of_charge: StrictBool
    complete: StrictBool
    positions_id: Key
    liquidation_verified: StrictBool

    def capacity(
        self,
        account: str,
        at: int,
        equity: Decimal,
        positions: dict[str, Decimal],
        marks: dict[str, Decimal],
        leverage: dict[str, Decimal],
    ) -> Decimal:
        from forven.portfolio.ledger import Conflict

        if (
            not self.complete
            or not self.liquidation_verified
            or self.account != account
            or self.equity != equity
            or self.positions_id != identity(positions)
            or self.at_ms != at
            or not positions
            or positions.keys() != marks.keys()
            or positions.keys() != leverage.keys()
            or any(
                not isinstance(v, Decimal) or not v.is_finite() or v < ONE or v % 1
                for v in leverage.values()
            )
            or any(
                not isinstance(v, Decimal) or not v.is_finite() or v <= ZERO
                for v in marks.values()
            )
            or any(
                not isinstance(v, Decimal) or not v.is_finite()
                for v in positions.values()
            )
        ):
            raise Conflict("collateral_unverified")
        # Only verified own margin may be added back. Other locked funds are
        # unavailable, even if equity includes them. No credit for order cancellation.
        used = sum(
            (abs(u) * marks[a] / leverage[a] for a, u in positions.items()), ZERO
        )
        funds = self.available + (self.charged if self.net_of_charge else ZERO)
        if (
            abs(used - self.charged) > Decimal(".000001")
            or funds > equity
            or funds < self.charged
        ):
            raise Conflict("collateral_mismatch")
        return funds


class Settings(Frozen):
    """Closed set of supported instrument paths and contract versions."""

    limits: Limits
    routes: tuple[Route, ...]
    requests: dict[Key, Terms]
    remaining_exits: dict[Key, tuple[Positive, ...]] = Field(default_factory=dict)
    # A research path can model an otherwise free book. The writer must verify this independently.
    venue_room_usd: Amount | None = None

    @model_validator(mode="after")
    def unique(self) -> Settings:
        if len({r.asset for r in self.routes}) != len(self.routes):
            raise ValueError("conflicting_routes")
        return self


class Pressure(Frozen):
    """A dated capacity refusal for a structurally executable signal."""

    signal: Key
    strategy: Key
    result: Key
    at_ms: Millis
    required: Positive
    available: Amount
    reason: Literal["pool_stress"]


class Preference(Frozen):
    """One temporary reservation for one version. The initial plan has none."""

    strategy: Key
    result: Key
    asset: Key
    cap_usd: Amount
    starts_ms: Millis
    expires_ms: Millis
    release: Literal["first_signal_or_expiry"]
    pressure: tuple[Pressure, ...]
    daily_idle_rate: Fraction

    @model_validator(mode="after")
    def eligible(self) -> Preference:
        if (
            self.starts_ms >= self.expires_ms
            or self.cap_usd
            and (
                len({p.signal for p in self.pressure}) < 2
                or any(
                    p.strategy != self.strategy
                    or p.result != self.result
                    or p.at_ms >= self.starts_ms
                    or p.available >= p.required
                    for p in self.pressure
                )
            )
        ):
            raise ValueError("reservation_unproven")
        return self

    @property
    def key(self) -> str:
        return identity("priority-v1", self)

    def active(self, at: int) -> bool:
        return bool(self.cap_usd and self.starts_ms <= at < self.expires_ms)

    def applies(self, strategy: str, result: str, asset: str) -> bool:
        return (strategy, result, asset) == (self.strategy, self.result, self.asset)
