"""Combine measured trade outcomes without loading execution or account services."""

import math
from typing import Literal, TypedDict


MeasurementStatus = Literal["no_closes", "complete", "partial", "unavailable"]


class ReportTotals(TypedDict):
    measured_count: int
    incomplete_count: int
    measurement_status: MeasurementStatus
    measured_net_pnl_usd: float | None
    net_pnl_usd: float | None


def measurement_status(closed: int, measured: int) -> MeasurementStatus:
    if not closed:
        return "no_closes"
    if measured == closed:
        return "complete"
    return "partial" if measured else "unavailable"


def report_totals(
    closed: int, measured: int, amount: float | None, *, digits: int | None = None,
) -> ReportTotals:
    """Keep the known subtotal separate when at least one close lacks a usable receipt."""
    subtotal = amount if measured and amount is not None and math.isfinite(amount) else None
    if digits is not None and subtotal is not None:
        subtotal = round(subtotal, digits)
    return {
        "measured_count": measured,
        "incomplete_count": closed - measured,
        "measurement_status": measurement_status(closed, measured),
        "measured_net_pnl_usd": subtotal,
        "net_pnl_usd": 0.0 if not closed else subtotal if measured == closed else None,
    }
