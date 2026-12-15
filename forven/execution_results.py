"""Small, shared parsers for exchange execution results.

Live callers must agree on what constitutes a confirmed fill.  In particular,
an IOC response without ``filled_size`` is ambiguous: it must never be treated
as a complete close merely because the response lacks a top-level error.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Literal


CloseOutcome = Literal["filled", "partial", "unfilled", "unknown"]


@dataclass(frozen=True)
class CloseReceipt:
    outcome: CloseOutcome
    requested_size: float
    filled_size: float | None
    residual_size: float
    fill_price: float | None


def _positive_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if isfinite(parsed) and parsed > 0 else None


def definitive_open_refusal(result: object) -> str | None:
    """Distinguish explicit adapter refusals from a lost acknowledgement."""
    if isinstance(result, RuntimeError) and str(result).startswith("HyperLiquid refused the order: "):
        return str(result)
    if isinstance(result, dict) and result.get("error") and (
        result.get("liquidity_blocked") or result.get("status") == "err"
    ):
        return str(result["error"])
    return None


def parse_open_receipt(
    result: object, requested_size: float, *, netting: bool = False,
) -> tuple[float, float] | None:
    """Return the observed price and quantity, never the quote or submitted size."""
    if not isinstance(result, dict) or result.get("error") or result.get("fill_price_unknown"):
        return None
    requested = _positive_float(requested_size)
    submitted = _positive_float(result.get("requested_size", requested_size))
    price = _positive_float(result.get("entry_price")) or _positive_float(result.get("fill_price"))
    size = _positive_float(result.get("filled_size"))
    # The SDK can supply the requested quantity as a fallback when totalSz
    # is missing. A native entry response must carry the actual fill fields.
    # The netting engine can independently confirm volume via position delta.
    response = result.get("response")
    if isinstance(response, dict) and not (netting and result.get("netting_fill_price_estimated")):
        data = response.get("data")
        if isinstance(data, dict) and "statuses" in data:
            statuses = data.get("statuses")
            if not isinstance(statuses, list) or not statuses or not isinstance(statuses[0], dict):
                return None
            fill = statuses[0].get("filled")
            if not isinstance(fill, dict):
                return None
            size = _positive_float(fill.get("totalSz"))
            price = _positive_float(fill.get("avgPx"))
    if not requested or not submitted or not size or not price:
        return None
    if size > min(requested, submitted) + max(1e-12, min(requested, submitted) * 1e-9):
        return None
    return price, size


def parse_close_receipt(result: object, requested_size: float) -> CloseReceipt:
    """Classify a reduce-only close result using confirmed venue quantities.

    ``close_price`` and ``mid`` are deliberately ignored as fill prices: they
    are request-time prices, not proof that an IOC executed.
    """
    requested = _positive_float(requested_size)
    if requested is None:
        return CloseReceipt("unknown", 0.0, None, 0.0, None)
    if not isinstance(result, dict):
        return CloseReceipt("unknown", requested, None, requested, None)

    fill_price = _positive_float(result.get("exit_price")) or _positive_float(result.get("fill_price"))
    raw_filled = result.get("filled_size")
    if raw_filled is None or isinstance(raw_filled, bool):
        return CloseReceipt("unknown", requested, None, requested, fill_price)

    try:
        filled = float(raw_filled)
    except (TypeError, ValueError, OverflowError):
        return CloseReceipt("unknown", requested, None, requested, fill_price)

    if not isfinite(filled) or filled < 0:
        return CloseReceipt("unknown", requested, None, requested, fill_price)

    # An oversized receipt cannot safely be attributed to this lot.
    if filled > requested + requested * 1e-12:
        return CloseReceipt("unknown", requested, None, requested, fill_price)
    filled = min(filled, requested)
    residual = max(requested - filled, 0.0)
    dust = max(1e-9, requested * 1e-6)
    if filled <= dust:
        outcome: CloseOutcome = "unfilled"
    elif residual > dust:
        outcome = "partial"
    else:
        outcome = "filled"
        residual = 0.0
    return CloseReceipt(outcome, requested, filled, residual, fill_price)


__all__ = ["CloseReceipt", "definitive_open_refusal", "parse_close_receipt", "parse_open_receipt"]
