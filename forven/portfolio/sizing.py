"""Exact size ceilings for linear contracts. This module has no I/O."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext

ZERO = Decimal(0)
ONE = Decimal(1)


def decimal(value: object) -> Decimal:
    """Accept finite decimal quantities only. Bound magnitude and resource use."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError("invalid_number")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("invalid_number") from exc
    if not result.is_finite() or (result and not -36 <= result.adjusted() <= 36):
        raise ValueError("invalid_number")
    return result


def positive(value: object) -> Decimal:
    result = decimal(value)
    if result <= 0:
        raise ValueError("invalid_positive_quantity")
    return result


def fmt(value: Decimal) -> str:
    """Stable non-exponential representation without display rounding."""
    if not value:
        return "0"
    result = format(value, "f")
    return result.rstrip("0").rstrip(".") if "." in result else result


def perp_price_tick(price: float, size_decimals: int) -> Decimal:
    """The exact Hyperliquid perp price used by placement and stop verification.

    Prices use five significant figures within the asset's decimal limit.
    Integers retain all digits. A sub-tick request can round to zero.
    """
    value = Decimal(str(price))
    if value.is_finite() and value == value.to_integral_value():
        return value
    places = min(max(0, 6 - size_decimals), max(0, 4 - math.floor(math.log10(abs(price)))))
    with localcontext() as ctx:
        ctx.prec = 96
        return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)


def floor_lots(units: Decimal, step: Decimal) -> Decimal:
    if units < 0 or step <= 0:
        raise ValueError("invalid_lot")
    with localcontext() as ctx:
        ctx.prec = 96
        return (units // step) * step


def minimum_units(minimum: Decimal, price: Decimal, step: Decimal) -> Decimal:
    """For display and eligibility only. Never feed this value back into sizing."""
    if min(minimum, price, step) <= 0:
        raise ValueError("invalid_minimum")
    with localcontext() as ctx:
        ctx.prec = 96
        lots, remainder = divmod(minimum, price * step)
        return (lots + bool(remainder)) * step


@dataclass(frozen=True)
class LotCheck:
    requested: Decimal
    rounded: Decimal
    minimum_units: Decimal | None
    notional: Decimal
    reason: str | None


def check_lots(
    *,
    units: Decimal,
    price: Decimal,
    minimum: Decimal,
    step: Decimal | None,
) -> LotCheck:
    """Legacy callers may leave rounding to their adapter. Managed requests require a step."""
    if units < 0 or price <= 0 or minimum <= 0:
        raise ValueError("invalid_size")
    rounded = floor_lots(units, step) if step is not None else units
    needed = minimum_units(minimum, price, step) if step is not None else None
    notional = rounded * price
    reason = (
        "zero_after_rounding"
        if not rounded
        else ("below_minimum" if notional < minimum else None)
    )
    return LotCheck(units, rounded, needed, notional, reason)


def stage_ceiling(full_units: float, multiplier: float) -> float:
    """Scale a full-size request once and ensure a float bridge cannot round it up."""
    from math import nextafter

    scale = positive(multiplier)
    if scale > ONE:
        raise ValueError("invalid_stage")
    cap = decimal(full_units) * scale
    result = float(cap)
    return nextafter(result, 0.0) if decimal(result) > cap else result


def bounded_units(
    *,
    risk_usd: Decimal,
    worst: Decimal,
    stop: Decimal,
    upper: Decimal,
    step: Decimal,
    unit_cap: Decimal | None = None,
    notional_usd: Decimal | None = None,
) -> Decimal:
    """Largest whole lots inside the strict order bounds, before minimum checks.

    Quotients can round up to an integer near a lot boundary. Divide the two
    dollar amounts directly into whole lots and verify both products.
    """
    if min(risk_usd, worst, stop, upper, step) <= 0 or upper < worst or worst == stop:
        raise ValueError("invalid_order_bounds")
    if (unit_cap is not None and unit_cap < 0) or (
        notional_usd is not None and notional_usd < 0
    ):
        raise ValueError("invalid_order_caps")
    with localcontext() as ctx:
        ctx.prec = 96
        per_unit = abs(worst - stop)
        lots = risk_usd // (per_unit * step)
        if unit_cap is not None:
            lots = min(lots, unit_cap // step)
        if notional_usd is not None:
            lots = min(lots, notional_usd // (upper * step))
        units = lots * step
        if (
            units * per_unit > risk_usd
            or (unit_cap is not None and units > unit_cap)
            or (notional_usd is not None and units * upper > notional_usd)
        ):
            raise ValueError("unsafe_quantity")
        return units
