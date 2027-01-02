"""Point-in-time translation of reviewed strategy controls into sizing ceilings.

The contract only constrains a scanner request. A larger capital reference,
a manual edit or a venue minimum cannot silently lift a validated ceiling.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, model_validator

from forven.portfolio.models import (
    EntryIntent,
    Fraction,
    Frozen,
    Key,
    Market,
    Millis,
    Number,
    PolicySnapshot,
    PortfolioSnapshot,
    Positive,
    identity,
)
from forven.portfolio.policy import profile_units
from forven.portfolio.sizing import ZERO


class ClosedReturn(Frozen):
    trade_id: Key
    closed_ms: Millis
    available_ms: Millis
    gross_return: Number


class PositionRules(Frozen):
    """Explicit rules for a raw, position-independent scanner trigger stream.

    Time starts at an observed fill. Each strategy and asset owns one leg.
    A partial close leaves the leg open and cannot start its cooldown.
    """

    cooldown_ms: Millis
    max_holding_ms: Annotated[Millis, Field(gt=0)] | None
    exit_on_opposite: StrictBool
    reenter_on_exit: StrictBool

    def entry_hold(self, now: int, last_close: int | None) -> str | None:
        if last_close is None:
            return None
        if not self.reenter_on_exit and now == last_close:
            return "exit_this_scan"
        return "exit_cooldown" if now - last_close < self.cooldown_ms else None


class Contract(Frozen):
    strategy_id: Key
    result_revision: Key
    known_ms: Millis
    mode: Literal["full", "fixed", "fraction", "atr", "kelly"]
    legs: Annotated[StrictInt, Field(ge=1, le=128)] = 1
    fixed_size: Positive | None = None
    risk_per_trade: Fraction | None = None
    atr_stop_multiplier: Positive | None = None
    kelly_multiplier: Fraction | None = None
    kelly_lookback: Annotated[StrictInt, Field(ge=1, le=10_000)] | None = None
    warmup: tuple[ClosedReturn, ...] = Field(default=(), max_length=10_000)
    position_rules: PositionRules | None = None

    @model_validator(mode="after")
    def complete(self) -> Contract:
        if self.mode == "fixed" and self.fixed_size is None:
            raise ValueError("fixed_amount_missing")
        if self.mode in {"fraction", "atr"} and self.risk_per_trade is None:
            raise ValueError("risk_fraction_missing")
        if self.mode == "atr" and self.atr_stop_multiplier is None:
            raise ValueError("atr_multiplier_missing")
        if self.mode == "kelly" and (
            self.kelly_multiplier is None or not self.kelly_lookback
        ):
            raise ValueError("kelly_contract_missing")
        if self.warmup and self.mode != "kelly":
            raise ValueError("unexpected_history")
        seen = set()
        for close in self.warmup:
            if (
                close.trade_id in seen
                or not close.closed_ms <= close.available_ms <= self.known_ms
            ):
                raise ValueError("invalid_closed_history")
            seen.add(close.trade_id)
        return self

    @property
    def key(self) -> tuple[str, str]:
        return self.strategy_id, self.result_revision

    def seed(self) -> list[Decimal]:
        return [
            r.gross_return
            for r in sorted(self.warmup, key=lambda r: (r.closed_ms, r.trade_id))
        ]


def apply(
    contract: Contract,
    signal: EntryIntent,
    snapshot: PortfolioSnapshot,
    policy: PolicySnapshot,
    market: Market,
    *,
    occupied: Decimal,
    closed: list[Decimal],
) -> EntryIntent:
    """Recompute full-size controls. Stage scaling happens once in the allocator."""
    if (
        contract.key != (signal.strategy_id, signal.result_revision)
        or signal.source != "scanner"
        or contract.mode != signal.sizing_mode
        or contract.known_ms > signal.known_ms
        or market.asset != signal.asset
    ):
        raise ValueError("profile_mismatch")
    # The original reviewed per-strategy tier can be lower than the wallet
    # ceiling. It is expressed before the multi-leg split.
    if not policy.reference_usd:
        raise ValueError("policy_missing")
    bounded = policy.model_copy(
        update={"reference_usd": min(policy.reference_usd, signal.reference_usd)}
    )
    distance = abs(market.mark - signal.stop) / market.mark
    if not distance:
        raise ValueError("invalid_stop")
    if contract.mode == "atr":
        # Use only the recorded, available ATR, never the next bar or a
        # default fallback. A different stop invalidates this request.
        if not signal.atr or signal.atr_ms is None or signal.atr_ms > signal.cutoff_ms:
            raise ValueError("atr_unavailable")
        expected = signal.atr * contract.atr_stop_multiplier
        if abs(abs(market.mark - signal.stop) - expected) >= market.tick:
            raise ValueError("atr_stop_changed")
        distance = expected / market.mark
    controls = {
        "sizing_mode": contract.mode,
        "fixed_size": contract.fixed_size,
        "risk_per_trade": contract.risk_per_trade,
        "atr_stop_multiplier": contract.atr_stop_multiplier,
        "kelly_multiplier": contract.kelly_multiplier,
        "kelly_lookback": contract.kelly_lookback,
    }
    history = (
        closed[-(contract.kelly_lookback or 1) :] if contract.mode == "kelly" else []
    )
    capital, desired = profile_units(
        bounded,
        snapshot,
        controls=controls,
        price=market.mark,
        leverage=signal.leverage,
        stop_distance=distance,
        closed_gross=tuple(float(r) for r in history),
        occupied_usd=occupied,
        legs=contract.legs,
    )
    if contract.mode == "fixed":
        desired = min(desired, contract.fixed_size * signal.leverage / market.mark)
    risk = signal.full_risk_usd
    if contract.mode in {"fraction", "atr"}:
        risk = min(risk, capital * contract.risk_per_trade)
        desired = min(desired, risk / (distance * market.mark))
    changes = {
        "profile_revision": identity(contract),
        "profile_history": identity(history),
        "reference_usd": capital,
        "closed_count": len(history),
        "occupied_usd": occupied,
        "full_risk_usd": risk,
    }
    if desired <= ZERO:
        changes["gate"] = signal.gate or (
            "kelly_zero" if contract.mode == "kelly" else "profile_exhausted"
        )
    else:
        changes["full_units"] = min(signal.full_units, desired)
    return EntryIntent.model_validate({**signal.model_dump(), **changes})
