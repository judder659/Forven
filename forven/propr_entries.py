"""Read-only reconciliation of Propr fills against a single venue order."""

import math
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EntryFill:
    quantity: float
    price: float | None


def _matches(order: dict, fields: tuple[str, ...], expected: str, *, required: bool = True) -> bool:
    supplied = [order[key] for key in fields if key in order]
    if not supplied:
        return not required
    return bool(expected) and all(
        isinstance(value, (str, int)) and not isinstance(value, bool) and str(value) == expected
        for value in supplied
    )


def _measured(order: dict, names: tuple[str, ...]) -> float | None:
    numbers: list[float] = []
    for name in names:
        if name not in order:
            continue
        if isinstance(order[name], bool):
            return None
        try:
            value = float(order[name])
        except (ValueError, TypeError, OverflowError):
            return None
        if not math.isfinite(value) or value < 0 or (numbers and value != numbers[0]):
            return None
        numbers.append(value)
    return numbers[0] if numbers else None


def confirmed_entry(entry: dict, order: dict[str, Any]) -> EntryFill | None:
    """A zero quantity is final only on a terminal, explicitly unfilled order.

    A cancelled IOC may have a real partial execution. An active partial is
    still changing, so keep the reservation until the final report arrives.
    """
    side = {"long": "buy", "short": "sell"}.get(str(entry.get("direction") or "").lower())
    asset = str(entry.get("asset") or "").strip().upper()
    supplied_assets = [str(order[k]).strip().upper() for k in ("asset", "base") if k in order]
    if (
        not side or not asset or not supplied_assets or set(supplied_assets) != {asset}
        or not _matches(order, ("orderId", "order_id", "id"), str(entry.get("entry_order_id") or ""))
        or not _matches(order, ("accountId", "account_id"), str(entry.get("account_id") or ""))
        or not _matches(order, ("intentId", "intent_id"), str(entry.get("intent_id") or ""), required=False)
        or str(order.get("side") or "").lower() != side
        or any(str(order[key]).lower() != str(entry["direction"]).lower()
               for key in ("positionSide", "position_side") if key in order)
        or any(order[k] is not False for k in ("reduceOnly", "reduce_only") if k in order)
        or order.get("error")
    ):
        return None
    return _terminal_fill(order, _measured(entry, ("requested_size",)))


def confirmed_close_order(entry: dict, order: dict) -> EntryFill | None:
    """A late receipt must identify the exact reduce-only order, including its owner."""
    pending = entry.get("close_pending") or {}
    side = {"long": "sell", "short": "buy"}.get(str(entry.get("direction") or "").lower())
    asset = str(entry.get("asset") or "").strip().upper()
    assets = {str(order[k]).strip().upper() for k in ("asset", "base") if k in order}
    reduced = [order[k] for k in ("reduceOnly", "reduce_only") if k in order]
    if (
        not side or not asset or assets != {asset} or order.get("error")
        or not _matches(order, ("orderId", "order_id", "id"), str(pending.get("order_id") or ""))
        or not _matches(order, ("accountId", "account_id"), str(entry.get("account_id") or ""))
        or str(order.get("side") or "").lower() != side
        or not reduced or any(value is not True for value in reduced)
    ):
        return None
    return _terminal_fill(order, _measured(pending, ("quantity",)))


def confirmed_close_receipt(result: object, quantity: float, account: str | None) -> EntryFill | None:
    """Never substitute an order's requested size, its limit or a market mid for a fill."""
    if not isinstance(result, dict) or result.get("error") or result.get("sim"):
        return None
    if not _matches(result, ("account_id", "accountId"), account or "", required=False):
        return None
    if "order_id" in result and "exit_order_id" in result and result["order_id"] != result["exit_order_id"]:
        return None
    filled = _measured(result, ("filled_size",))
    price = _measured(result, ("exit_price",))
    requested = _measured(result, ("requested_size",)) if "requested_size" in result else quantity
    if (not filled or not price or not requested
            or requested > quantity * (1 + 1e-9) or filled > requested * (1 + 1e-9)):
        return None
    return EntryFill(filled, price)


def _terminal_fill(order: dict, requested: float | None) -> EntryFill | None:
    status = str(order.get("status") or "").strip().lower()
    quantity = _measured(order, ("cumulativeQuantity", "cumulative_quantity", "filledQuantity", "executedQuantity"))
    price = _measured(order, ("averageFillPrice", "average_fill_price", "avgFillPrice", "fillPrice"))
    if not requested or quantity is None or quantity > requested * (1 + 1e-9):
        return None
    if not quantity:
        if status in ("cancelled", "canceled", "rejected", "expired") and not price:
            return EntryFill(0, None)
        return None
    if status not in ("filled", "cancelled", "canceled", "expired") or not price:
        return None
    return EntryFill(quantity, price)
