"""Validate late terminal evidence of a carry order without contacting a venue."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import StrictBool

from forven.portfolio.execution import Fill
from forven.portfolio.models import Amount, Frozen, Key, Millis, Number
from forven.portfolio.sizing import ZERO, decimal


class CarryReceipt(Frozen):
    """A trusted adapter must correlate every fill to this exact venue and client order."""

    account: Key
    testnet: StrictBool
    asset: Key
    request_id: Key
    client_id: Key
    venue_id: Key
    side: Literal["buy", "sell"]
    status: Literal["filled", "cancelled", "refused"]
    cumulative_units: Amount
    fills: tuple[Fill, ...]
    terminal_ms: Millis
    observed_ms: Millis
    signed_position: Number


def verify(
    row: dict, proof: CarryReceipt, *, account: str | None, held: float
) -> Decimal:
    """Reconcile matched executions and independently observed net inventory."""
    start = int(datetime.fromisoformat(row["started_at"]).timestamp() * 1000)
    signed = decimal(row["order_units"])
    if (
        not account
        or not row["account"]
        or row["account"] != account
        or account != proof.account
        or proof.request_id != row["request_id"]
        or proof.asset != row["coin"]
        or proof.client_id != row["client_id"]
        or proof.testnet != bool(row["testnet"])
        or proof.side != ("sell" if signed > 0 else "buy")
        or not start <= proof.terminal_ms <= proof.observed_ms
    ):
        raise ValueError("carry_order_mismatch")
    units = ZERO
    seen = set()
    for fill in proof.fills:
        if (
            fill.fill_id in seen
            or not start <= fill.at_ms <= proof.terminal_ms
            or not fill.at_ms <= fill.received_ms <= proof.observed_ms
        ):
            raise ValueError("carry_fill_mismatch")
        seen.add(fill.fill_id)
        units += fill.units
    if (
        units != proof.cumulative_units
        or units > abs(signed)
        or (units == abs(signed)) != (proof.status == "filled")
        or (proof.status == "refused" and units)
    ):
        raise ValueError("carry_total_mismatch")
    movement = units if signed < 0 else -units
    expected = decimal(row["held_before"]) + movement
    # Tolerate only the float conversion of the existing position API. A
    # different net is an incident, never evidence of an additional execution.
    if abs(expected - proof.signed_position) > Decimal("1e-12") or abs(
        decimal(held) - expected
    ) > Decimal("1e-12"):
        raise ValueError("carry_position_mismatch")
    return movement
