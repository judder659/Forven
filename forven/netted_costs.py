"""Attribute observed fills and hourly funding to one closed netted position.

The caller supplies the complete local book and raw histories for the same
wallet and network. This module never reads an account or modifies the ledger.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Context, Decimal, localcontext

from forven.execution_results import UNRESOLVED_COST_FLAGS

_HOUR = 3_600_000
_LAG = 120_000  # Maximum allowed distance from local order time, in ms.


class _Hold(ValueError):
    """Evidence is insufficient or conflicts with the submitted ledger."""


def _number(value: object) -> Decimal:
    text = str(value)
    if not text.isascii() or "_" in text:
        raise _Hold("invalid_number")
    number = Decimal(text)
    if not number.is_finite() or abs(number.adjusted()) > 300:
        raise _Hold("invalid_number")
    return number


def _integer(value: object) -> int:
    text = str(value)
    if not text.isascii() or not text.isdecimal() or not 0 < int(text) < 2**64:
        raise _Hold("invalid_identifier_or_time")
    return int(text)


def _stamp(value: str) -> int:
    if not isinstance(value, str) or ":" not in value:
        raise _Hold("invalid_local_time")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not stamp.tzinfo:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return int(stamp.timestamp() * 1000)


@dataclass(frozen=True)
class _Order:
    oid: int
    time: int
    price: Decimal


@dataclass(frozen=True)
class _Position:
    key: str
    account: str
    units: Decimal
    entry: _Order
    exit: _Order | None


def _order(row: dict, sd: dict, leg: str, time_key: str) -> _Order:
    if not sd.get(f"{leg}_exchange_order_id"):
        raise _Hold("missing_order_id")
    price = _number(row[f"fill_{leg}_price"])
    if price <= 0:
        raise _Hold("price_mismatch")
    return _Order(_integer(sd[f"{leg}_exchange_order_id"]), _stamp(row[time_key]), price)


def _position(row: dict) -> _Position:
    sd = row["signal_data"]
    if isinstance(sd, str):
        sd = json.loads(sd)
    account = sd.get("netting_account")
    if (sd.get("netting") is not True or not isinstance(account, str) or not account.strip()
            or sd.get("netting_close_account", account) != account):
        raise _Hold("unverified_account")
    if (row["execution_type"].lower() != "live" or row["status"] not in ("OPEN", "CLOSED")
            or any(sd.get(flag) for flag in UNRESOLVED_COST_FLAGS)
            or sd.get("netting_close_mode") not in (None, "reduce", "through_zero")
            or sd.get("entry_finalization_state") not in (None, "finalized_direct", "finalized_reconciled",
                                                         "finalized_recovered")):
        raise _Hold("unsupported_fill")
    side = {"long": 1, "short": -1}.get(row["direction"].lower())
    size = _number(row["size"])
    if not side or size <= 0 or not row["id"] or _number(sd.get("filled_size", size)) != size:
        raise _Hold("invalid_position")
    entry = _order(row, sd, "entry", "opened_at")
    exit_order = None
    if row["status"] == "CLOSED":
        exit_order = _order(row, sd, "exit", "closed_at")
        if exit_order.time <= entry.time or exit_order.oid == entry.oid:
            raise _Hold("invalid_exit")
    elif row.get("closed_at") or sd.get("exit_exchange_order_id") or row.get("fill_exit_price") is not None:
        raise _Hold("unfinished_exit")
    if entry.time <= 0:
        raise _Hold("invalid_entry")
    return _Position(row["id"], account, side * size, entry, exit_order)


def exposure_evidence(row: dict) -> dict:
    """Bind peer receipts to exactly the exposure used during reconciliation.

    A still-open sibling can change its trailing stop or scanner notes on every
    bar. Those updates have no bearing on a settled funding allocation. Use the
    same parser and precision as reconciliation, including its rejection checks.
    """
    try:
        with localcontext(Context(prec=36)):
            return {"asset": row["asset"], "position": asdict(_position(row))}
    except (KeyError, TypeError, AttributeError, ValueError, ArithmeticError, OSError):
        # Invalid peers can never share a digest with a valid position.
        return {"invalid": row}


@dataclass(frozen=True)
class _Execution:
    first: int
    last: int
    notional: Decimal
    fees: Decimal


def _execution(order: _Order, units: Decimal, coin: str, fills: dict[int, list[dict]]) -> _Execution:
    times = []
    quantity = notional = fees = Decimal(0)
    for fill in fills.get(order.oid, ()):
        if (fill["coin"].upper() != coin or fill["side"] != ("B" if units > 0 else "A")
                or fill["feeToken"].strip() != "USDC"):
            raise _Hold("unsupported_fill")
        stamp = _integer(fill["time"])
        px, size = _number(fill["px"]), _number(fill["sz"])
        if px <= 0 or size <= 0 or abs(stamp - order.time) > _LAG:
            raise _Hold("invalid_fill")
        times.append(stamp)
        quantity += size
        notional += size * px
        # The venue's fee already includes any builder fee and may be a rebate.
        fees += _number(fill["fee"])
    if not times:
        raise _Hold("missing_fills")
    if abs(quantity - abs(units)) > abs(units) * Decimal("1e-12"):
        raise _Hold("quantity_mismatch")
    # Allow the exchange's rounded average on multi-fill IOC receipts. Always
    # calculate actual cash flows from the constituent fills at full precision.
    tolerance = order.price * Decimal("1e-10")
    if len(times) > 1:
        tolerance = max(tolerance, min(order.price * Decimal("1e-6"), Decimal("1e-8")))
    if abs(notional / quantity - order.price) > tolerance:
        raise _Hold("price_mismatch")
    return _Execution(min(times), max(times), notional, fees)


def _payments(coin: str, funding: list[dict], start: _Execution,
              end: _Execution) -> dict[int, tuple[Decimal, Decimal]]:
    if start.last >= end.first:
        raise _Hold("fill_chronology")
    # An order spanning a payment boundary needs per-partial-fill accounting.
    for leg in (start, end):
        if leg.first // _HOUR != leg.last // _HOUR or leg.first % _HOUR == 0:
            raise _Hold("ambiguous_settlement")
    first_hour = start.first // _HOUR
    seen: set[int] = set()
    payments = {}
    for record in funding:
        delta = record["delta"]
        if delta["coin"].upper() != coin:
            continue
        stamp = _integer(record["time"])
        if stamp < start.first or stamp > end.last:
            continue
        hour, lag = divmod(stamp, _HOUR)
        if (hour <= first_hour or hour in seen or lag > 60_000
                or not start.last < stamp < end.first or delta["type"] != "funding"):
            raise _Hold("ambiguous_settlement")
        seen.add(hour)
        net, credit, rate = (_number(delta[key]) for key in ("szi", "usdc", "fundingRate"))
        if not net or (credit and credit * net * rate >= 0):
            raise _Hold("invalid_settlement")
        payments[stamp] = (net, credit)
    if len(payments) != end.first // _HOUR - first_hour:
        raise _Hold("missing_settlements")
    return payments


def _interval(order: _Order, units: Decimal, coin: str, fills: dict[int, list[dict]],
              start: int, stop: int) -> tuple[int, int]:
    # A peer's entry can predate the requested history. Its local timestamps
    # suffice only for settlements unambiguously outside the fill time window.
    if order.oid not in fills and not start <= order.time <= stop:
        return order.time - _LAG, order.time + _LAG
    leg = _execution(order, units, coin, fills)
    return leg.first, leg.last


def _reconcile(trade: dict, book: list[dict], fills: list[dict], funding: list[dict]) -> dict:
    coin = trade["asset"].upper()
    position = _position(trade)
    if not coin.strip() or not position.exit:
        raise _Hold("invalid_trade")
    orders: dict[int, list[dict]] = {}
    target_ids = {position.entry.oid, position.exit.oid}
    seen = set()
    for row in fills:
        if row["coin"].upper() != coin:
            if str(row.get("oid")).isdecimal() and int(row["oid"]) in target_ids:
                raise _Hold("unsupported_fill")
            continue
        oid = _integer(row["oid"])
        tid = _integer(row["tid"])
        if tid in seen:
            raise _Hold("duplicate_fill")
        seen.add(tid)
        orders.setdefault(oid, []).append(row)
    opening = _execution(position.entry, position.units, coin, orders)
    closing = _execution(position.exit, -position.units, coin, orders)
    payments = _payments(coin, funding, opening, closing)
    exposure = dict.fromkeys(payments, position.units)
    members: set[str] = set()
    claimed: set[int] = set()
    for row in book:
        if row["asset"].upper() != coin:
            continue
        peer = _position(row)
        ids = {peer.entry.oid}
        if peer.exit:
            ids.add(peer.exit.oid)
        if peer.key in members or claimed & ids:
            raise _Hold("duplicate_position_or_order")
        members.add(peer.key)
        claimed.update(ids)
        if peer.account != position.account:
            raise _Hold("unverified_account")
        if peer.key == position.key:
            if peer != position:
                raise _Hold("book_mismatch")
            continue
        if not exposure:
            continue
        begin = _interval(peer.entry, peer.units, coin, orders, position.entry.time, position.exit.time)
        end = (_interval(peer.exit, -peer.units, coin, orders, position.entry.time, position.exit.time)
               if peer.exit else None)
        if end and begin[0] >= end[1]:
            raise _Hold("fill_chronology")
        for stamp in exposure:
            if begin[0] <= stamp <= begin[1] or (end and end[0] <= stamp <= end[1]):
                raise _Hold("ambiguous_settlement")
            if begin[1] < stamp and (not end or stamp < end[0]):
                exposure[stamp] += peer.units
    if position.key not in members:
        raise _Hold("book_mismatch")
    paid = Decimal(0)
    for stamp, (net, credit) in payments.items():
        if not exposure[stamp] or abs(net - exposure[stamp]) > abs(net) * Decimal("1e-12"):
            raise _Hold("exposure_mismatch")
        # userFunding.usdc is a signed credit for the net position. Opposing
        # slices receive opposite shares, which sum back to that single credit.
        paid -= credit * position.units / net
    fees = opening.fees + closing.fees
    gross = (closing.notional - opening.notional) * (1 if position.units > 0 else -1)
    net_usd = gross - fees - paid
    if not all(math.isfinite(float(value)) for value in (net_usd, fees, paid)):
        raise _Hold("invalid_number")
    return {"ok": True, "fees_usd": float(fees), "funding_usd": float(paid),
            "net_usd": float(net_usd), "settlements": len(payments)}


def reconcile(trade: dict, book: list[dict], fills: list[dict], funding: list[dict]) -> dict:
    """Return a verified net dollar result or a reason to keep the trade on hold."""
    if not all(isinstance(rows, list) for rows in (book, fills, funding)):
        return {"ok": False, "reason": "malformed_history"}
    try:
        with localcontext(Context(prec=36)):
            return _reconcile(trade, book, fills, funding)
    except _Hold as exc:
        return {"ok": False, "reason": str(exc)}
    except (KeyError, TypeError, AttributeError, ValueError, ArithmeticError, OSError):
        return {"ok": False, "reason": "malformed_history"}
