"""Report-only proof for pre-receipt netted closes. Never modify an order or trade."""

from __future__ import annotations

from collections import Counter, defaultdict
from decimal import ROUND_DOWN, Decimal
from typing import Any

from forven import netted_costs as netted
from forven.execution_results import UNRESOLVED_COST_FLAGS
from forven.transition_evidence import result_object

_HOUR = 3_600_000
_DAY = 24 * _HOUR
Rows = list[dict[str, Any]]


def manual_close(sd: dict, account: str) -> bool:
    """Old manual writers persisted the filled IOC price in exit_price only."""
    return (
        sd.get("netting_account") == account and "netting_close_account" not in sd
        and (sd.get("close_reason"), sd.get("close_price_source")) in {
            ("manual_force_close", "manual_close"), ("manual_close", "manual_live_close"),
            ("manual_flip_close", "manual_live_close"),
        }
    )


def eligible(sd: dict, account: str) -> bool:
    """Only old direct, filled single-order paths with a recorded client ID."""
    legacy = (
        sd.get("close_price_source") == "fill_exit_price"
        and sd.get("close_reason") in ("signal", "stop_loss", "take_profit")
        and "netting_account" not in sd and "netting_close_account" not in sd
    )
    return bool(
        (legacy or manual_close(sd, account))
        and sd.get("netting") is True and sd.get("entry_finalization_state") == "finalized_direct"
        and sd.get("close_incomplete") is False and sd.get("exit_exchange_order_id") is None
        and sd.get("entry_exchange_order_id") and sd.get("entry_exchange_client_order_id")
        and not any(sd.get(k) for k in UNRESOLVED_COST_FLAGS)
        and not any(k in sd for k in (
            "netting_close_mode", "entry_exchange_order_ids", "exit_exchange_order_ids", "exit_exchange_client_order_id",
        ))
    )


def split_entry(row: dict, orders: dict[int, Rows]) -> dict:
    """Rebuild a truncated IOC average from a single continuous, client-bound execution."""
    try:
        sd = result_object(row["signal_data"]) or {}
        client = sd.get("entry_exchange_client_order_id")
        if not client or sd.get("entry_finalization_state") != "finalized_direct":
            return row
        position = netted._position(row)
        order = position.entry
        parts = orders.get(order.oid, [])
        if len(parts) < 2 or any(f.get("cloid") != client or f["time"] != parts[0]["time"] for f in parts):
            return row
        prices = [netted._number(f["px"]) for f in parts]
        sizes = [netted._number(f["sz"]) for f in parts]
        if sum(sizes) != abs(position.units) or order.price not in prices:
            return row
        average = sum(p * q for p, q in zip(prices, sizes)) / sum(sizes)
        tick = Decimal(1).scaleb(average.adjusted() - 4)
        if average.quantize(tick, rounding=ROUND_DOWN) != order.price:
            return row
        actual = netted._Order(order.oid, order.time, average)
        leg = netted._execution(actual, position.units, row["asset"].upper(), orders)
        netted._venue_positions({order.oid: parts}, {order.oid}, leg, leg)
        return {**row, "fill_entry_price": str(average)}
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError, OSError):
        return row


def _manual_costs(
    trade: dict, proof: dict, peers: Rows, fills: Rows, funding: Rows,
    opening: netted._Execution, closing: netted._Execution,
) -> dict | None:
    """Require a continuous, fully attributed venue book and the original hourly evidence."""
    projected = {**trade, "signal_data": {**proof, "netting_close_account": proof["netting_account"],
                                         "netting_close_mode": "reduce"}}
    book = [projected if row["id"] == trade["id"] else row for row in peers]
    known = set()
    for row in book:
        member = netted._position(row)
        known.add(member.entry.oid)
        if member.exit:
            known.update(member.exit.ids)
    orders: dict[int, Rows] = defaultdict(list)
    for fill in fills:
        orders[netted._integer(fill["oid"])].append(fill)
    netted._venue_positions(orders, known, opening, closing)
    hourly = [r for r in funding if int(r["delta"].get("nSamples") or 1) == 1]
    book = [split_entry(row, orders) for row in book]
    result = netted.reconcile(projected, book, fills, hourly)
    if result["ok"]:
        return {**result, "exit_oid": proof["exit_exchange_order_id"], "proof": "wallet_round_trip_v1"}
    return None


def _whole_days(
    records: Rows, start: int, end: int, units: Decimal,
) -> Decimal:
    """Use only complete daily postings belonging entirely to this one position."""
    expected = Counter(h // 24 for h in range(start // _HOUR + 1, end // _HOUR + 1))
    days: dict[int, Rows] = defaultdict(list)
    for record in records:
        day = netted._integer(record["time"]) // _DAY
        if start // _DAY <= day <= end // _DAY:
            days[day].append(record)
    if days.keys() != expected.keys():
        raise ValueError("Incomplete funding history")
    paid = Decimal(0)
    for day, count in expected.items():
        record, = days[day]
        delta = record["delta"]
        if (record["time"] != day * _DAY or delta["type"] != "funding"
                or netted._integer(delta["nSamples"]) != count or netted._number(delta["szi"]) != units):
            raise ValueError("Ambiguous daily funding")
        paid -= netted._number(delta["usdc"])
    return paid


def recover(
    trade: dict, sd: dict, account: str, candidate: str, peers: Rows, orders: dict[int, Rows],
    fills: Rows, funding: Rows, first: int, last: int,
) -> dict | None:
    """Require an independent wallet trajectory in addition to a unique fill match."""
    if not eligible(sd, account):
        return None
    try:
        proof = {**sd, "netting_account": account, "exit_exchange_order_id": candidate}
        position = netted._position({**trade, "signal_data": proof})
        if not position.exit:
            return None
        coin = trade["asset"].upper()
        units = position.units
        entry, = orders[position.entry.oid]
        exit_fill, = orders[position.exit.oid]
        opening = netted._execution(position.entry, units, coin, orders)
        closing = netted._execution(position.exit, -units, coin, orders)
        start, end = opening.first, closing.first
        direction = "Long" if units > 0 else "Short"
        if (not first <= start < end <= last or not 0 <= position.exit.time - end <= 2000
                or entry["cloid"] != sd["entry_exchange_client_order_id"]
                or entry["dir"] != f"Open {direction}" or exit_fill["dir"] != f"Close {direction}"
                or netted._number(entry["closedPnl"]) != 0):
            return None
        base = netted._number(entry["startPosition"])
        before_exit = netted._number(exit_fill["startPosition"])
        if manual_close(sd, account):
            if before_exit * units <= 0 or abs(before_exit) < abs(units):
                return None
            return _manual_costs(trade, proof, peers, fills, funding, opening, closing)
        if (base * units < 0 or before_exit != base + units
                or start % _HOUR <= netted._SETTLEMENT_LAG or end % _HOUR <= netted._SETTLEMENT_LAG):
            return None
        gross = (closing.notional - opening.notional) * (1 if units > 0 else -1)
        if not base and abs(netted._number(exit_fill["closedPnl"]) - gross) > Decimal("0.000001"):
            return None
        hours = end // _HOUR - start // _HOUR
        if hours:
            # The wallet must be flat either side, with no other fills on
            # any of the affected UTC days and no overlapping local owner.
            left, right = start // _DAY * _DAY, (end // _DAY + 1) * _DAY
            if base or len(peers) != 1 or first > left or last < right:
                return None
            paid = _whole_days(funding, start, end, units)
        else:
            # An intrahour slice incurs no funding. Use the slice's actual
            # fill prices, never the wallet's pooled average entry price.
            left, right = start, end + 1
            if any(start <= row["time"] <= end for row in funding):
                return None
            paid = Decimal(0)
        if sum(left <= row["time"] < right for row in fills) != 2:
            return None
        fees = opening.fees + closing.fees
        return {"ok": True, "fees_usd": float(fees), "funding_usd": float(paid),
                "net_usd": float(gross - fees - paid), "settlements": hours,
                "exit_oid": candidate, "proof": "wallet_round_trip_v1"}
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError, OSError):
        return None
