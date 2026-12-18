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


UNRESOLVED_COST_FLAGS = (
    "pending_open_reconcile", "pending_close_reconcile", "fill_persistence_failed",
    "partial_close", "close_incomplete", "netting_fill_price_estimated",
    "netting_under_minimum_close", "netting_unbacked_close", "netting_carry_sent_units",
    "paper_test_simulation", "forced_test_signal", "fill_price_unknown", "netting_ambiguous_order",
)


def extract_filled_order_ids(result: object) -> list[str]:
    """Return unique exchange order IDs from a filled close payload, in order.

    Ignores resting orders, booleans, and empty values so callers never attach
    an unrelated or unexecuted order ID to a closed trade.
    """
    if not isinstance(result, dict):
        return []
    candidates: list[object] = [result.get(k) for k in ("order_id", "exit_order_id", "orderId", "oid")]
    order_ids = result.get("order_ids")
    if isinstance(order_ids, dict):
        candidates.append(order_ids.get("exit"))
    nested = result.get("response")
    data = nested.get("data") if isinstance(nested, dict) else None
    statuses = data.get("statuses") if isinstance(data, dict) else None
    if isinstance(statuses, list):
        for status in statuses:
            if isinstance(status, dict) and isinstance(status.get("filled"), dict):
                candidates.append(status["filled"].get("oid"))
    out: list[str] = []
    for raw in candidates:
        if raw is None or isinstance(raw, bool):
            continue
        text = str(raw).strip()
        if text and text not in out:
            out.append(text)
    return out


def netted_close_metadata(result: dict, account: str | None) -> dict:
    """Keep only cost evidence from one actual close. Never infer an ID from a resting order."""
    out: dict = {"netting_close_account": account, "netting_close_mode": result.get("netting_close_mode")}
    for flag in ("netting_under_minimum_close", "netting_fill_price_estimated", "netting_unbacked_close",
                 "netting_carry_sent_units", "fill_price_unknown"):
        if result.get(flag):
            out[flag] = True
    nested = result.get("response")
    data = nested.get("data") if isinstance(nested, dict) else None
    statuses = data.get("statuses") if isinstance(data, dict) else None
    ids = [result.get(k) for k in ("order_id", "exit_order_id", "orderId", "oid")]
    if isinstance(result.get("order_ids"), dict):
        ids.append(result["order_ids"].get("exit"))
    if statuses is not None:
        if (isinstance(statuses, list) and len(statuses) == 1 and isinstance(statuses[0], dict)
                and isinstance(statuses[0].get("filled"), dict)):
            ids.append(statuses[0]["filled"].get("oid"))
        else:
            out["netting_ambiguous_order"] = True
    values = {str(v) for v in ids if v is not None}
    if len(values) == 1:
        out["exit_exchange_order_id"] = values.pop()
    elif values:
        out["netting_ambiguous_order"] = True
    return out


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


__all__ = [
    "CloseReceipt",
    "definitive_open_refusal",
    "extract_filled_order_ids",
    "parse_close_receipt",
    "parse_open_receipt",
]
