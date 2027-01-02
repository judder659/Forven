"""Match emergency fills to the local exposure seen before the first order."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from forven.price_snapshot import finite_number


@dataclass
class BookExposure:
    trade_ids: list[str] = field(default_factory=list)
    strategy_ids: list[str] = field(default_factory=list)
    net: Decimal = Decimal(0)
    uncertain: bool = False

    def include(self, trade: dict[str, Any], signals: dict[str, Any]) -> None:
        self.trade_ids.append(str(trade["id"]))
        strategy = str(trade["strategy_id"] or trade.get("strategy") or "").strip()
        if strategy and strategy not in self.strategy_ids:
            self.strategy_ids.append(strategy)
        size = finite_number(trade["size"])
        side = str(trade["direction"] or "").strip().lower()
        if not size or size < 0 or side not in ("long", "short"):
            self.uncertain = True
            return
        self.net += Decimal(str(size if side == "long" else -size))
        if (signals.get("pending_open_reconcile") or signals.get("fill_persistence_failed")
                or signals.get("entry_finalization_state") in (
                    "order_pending", "pending_reconciliation", "reconcile_required",
                )):
            self.uncertain = True

    def matches(self, signed_size: float) -> bool:
        # An exchange-only position can still be closed. No local rows are
        # eligible for settlement unless they explain the pre-close quantity.
        return not self.trade_ids or (
            not self.uncertain and self.net == Decimal(str(signed_size))
        )


def position_snapshot(row: object) -> tuple[str, float] | None:
    """Do not let one malformed position prevent exits on other accounts."""
    if not isinstance(row, dict):
        return None
    position = row.get("position", row)
    if not isinstance(position, dict):
        return None
    coin = position.get("coin")
    size = finite_number(position.get("szi"))
    if not isinstance(coin, str) or not coin.strip() or size is None:
        return None
    return coin.strip(), size


def summarize_exits(results: object) -> tuple[list[dict[str, object]], int]:
    """Flatten returns one outcome per attempted position or verification gap.

    Expose only confirmed outcomes. Raw exchange receipts and exception
    messages can contain sensitive account details.
    """
    if not isinstance(results, list):
        return [], 1
    closed: list[dict[str, object]] = []
    for row in results:
        if not isinstance(row, dict) or row.get("error") or row.get("close_pending"):
            continue
        coin = row.get("coin")
        size = finite_number(row.get("size"))
        receipt = row.get("result")
        if (not isinstance(coin, str) or not coin.strip() or not size or size < 0
                or row.get("side") not in ("sell", "buy") or not isinstance(receipt, dict)
                or receipt.get("error")):
            continue
        price = finite_number(receipt.get("exit_price") or receipt.get("fill_price"))
        amount = finite_number(receipt.get("filled_size"))
        if not price or price < 0 or not amount or amount < 0:
            continue
        closed.append({"coin": coin, "size": size, "side": row["side"]})
    return closed, len(results) - len(closed)
