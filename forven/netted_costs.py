"""Attribute observed fills and hourly funding to one closed netted position.

The caller supplies the complete local book and raw histories for the same
wallet and network. This module never reads an account or modifies the ledger.
"""

from __future__ import annotations

import json
import math
from bisect import bisect_left
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Context, Decimal, localcontext

from forven.execution_results import UNRESOLVED_COST_FLAGS

_HOUR = 3_600_000
_SETTLEMENT_LAG = 60_000
_LAG = 120_000  # Maximum allowed distance from local order time, in ms.
_FLATTEN_MODES = ("disaster_stop", "kill_switch_flatten")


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

    @property
    def ids(self) -> tuple[int, ...]:
        return (self.oid,)


@dataclass(frozen=True)
class _Flatten(_Order):
    """One emergency exit can span several IOCs and cover multiple slices."""

    mode: str
    retries: tuple[int, ...]
    exchange_time: int | None

    @property
    def ids(self) -> tuple[int, ...]:
        return (self.oid, *self.retries)


@dataclass(frozen=True)
class _Position:
    key: str
    account: str
    units: Decimal
    entry: _Order
    exit: _Order | None


def _order(row: dict, sd: dict, leg: str, time_key: str) -> _Order:
    oid = sd.get(f"{leg}_exchange_order_id")
    multiple = sd.get(f"{leg}_exchange_order_ids")
    mode = sd.get("netting_close_mode")
    if multiple is not None:
        if (leg != "exit" or mode != "kill_switch_flatten" or oid is not None
                or not isinstance(multiple, list) or len(multiple) < 2):
            raise _Hold("ambiguous_order")
        ids = tuple(_integer(value) for value in multiple)
        if len(set(ids)) != len(ids):
            raise _Hold("duplicate_position_or_order")
    elif oid:
        ids = (_integer(oid),)
    else:
        raise _Hold("missing_order_id")
    price = _number(row[f"fill_{leg}_price"])
    if price <= 0:
        raise _Hold("price_mismatch")
    stamp = _stamp(row[time_key])
    if leg == "exit" and mode in _FLATTEN_MODES:
        reason = "disaster_stop" if mode == "disaster_stop" else "kill_switch"
        if sd.get("close_reason", reason) != reason or sd.get("netting_operator_close"):
            raise _Hold("unsupported_fill")
        stop_id = sd.get("netting_disaster_stop_oid")
        if stop_id is not None and (mode != "disaster_stop" or _integer(stop_id) != ids[0]):
            raise _Hold("ambiguous_order")
        # A stop may have fired well before the next sweep booked the close.
        filled_at = sd.get("netting_exchange_filled_at")
        exchange_time = _stamp(filled_at) if filled_at is not None else None
        if exchange_time is not None and exchange_time > stamp + _LAG:
            raise _Hold("invalid_exit")
        return _Flatten(ids[0], exchange_time if exchange_time is not None else stamp, price,
                        mode, ids[1:], exchange_time)
    return _Order(ids[0], stamp, price)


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
            or sd.get("netting_close_mode") not in (None, "reduce", "through_zero", *_FLATTEN_MODES)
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
        if exit_order.time <= entry.time or entry.oid in exit_order.ids:
            raise _Hold("invalid_exit")
        if isinstance(exit_order, _Flatten) and sd.get("netting_close_account") != account:
            raise _Hold("unverified_account")
    elif (row.get("closed_at") or sd.get("exit_exchange_order_id") or sd.get("exit_exchange_order_ids")
          or row.get("fill_exit_price") is not None or sd.get("netting_close_mode") in _FLATTEN_MODES):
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
    if not units or any(oid not in fills for oid in order.ids):
        raise _Hold("missing_fills")
    for fill in (row for oid in order.ids for row in fills[oid]):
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
    if isinstance(order, _Flatten) and order.exchange_time is not None and max(times) != order.exchange_time:
        raise _Hold("invalid_fill")
    if abs(quantity - abs(units)) > abs(units) * Decimal("1e-12"):
        raise _Hold("quantity_mismatch")
    # Allow the exchange's rounded average on multi-fill IOC receipts. Always
    # calculate actual cash flows from the constituent fills at full precision.
    tolerance = order.price * Decimal("1e-10")
    if len(times) > 1:
        # Hyperliquid reports multi-fill avgPx rounded to 5 significant figures
        # (half-ULP = 0.5 * 10^(adjusted - 4)); constituent fills still govern
        # actual cash flows at full precision.
        half_ulp = Decimal("0.5") * (Decimal(10) ** (order.price.adjusted() - 4))
        tolerance = max(tolerance, half_ulp + tolerance)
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
        if delta.get("nSamples") is not None and _integer(delta["nSamples"]) != 1:
            raise _Hold("aggregated_funding")
        if (hour <= first_hour or hour in seen or lag > _SETTLEMENT_LAG
                or not start.last < stamp < end.first or delta["type"] != "funding"):
            raise _Hold("ambiguous_settlement")
        seen.add(hour)
        net, credit, rate = (_number(delta[key]) for key in ("szi", "usdc", "fundingRate"))
        if not net or (credit and credit * net * rate >= 0):
            raise _Hold("invalid_settlement")
        payments[stamp] = (net, credit)
    return payments


def _venue_positions(
    orders: dict[int, list[dict]], known_ids: set[int], opening: _Execution, closing: _Execution,
) -> list[tuple[int, int, Decimal]]:
    """Prove venue exposure between adjacent fills, including split IOCs."""
    tape = []
    for oid, rows in orders.items():
        for row in rows:
            stamp = _integer(row["time"])
            if not opening.first <= stamp <= closing.last:
                continue
            if oid not in known_ids or row.get("startPosition") is None:
                raise _Hold("missing_settlements")
            # Equal-time partial fills progress monotonically in execution
            # direction. Different orders at one timestamp are ambiguous.
            sign = 1 if row["side"] == "B" else -1
            before = _number(row["startPosition"])
            tape.append((stamp, oid, sign * before, before, sign * _number(row["sz"])))
    intervals = []
    previous = None
    for stamp, oid, _, before, change in sorted(tape):
        if previous is not None:
            last, prior_oid, after = previous
            if (stamp == last and oid != prior_oid) or before != after:
                raise _Hold("exposure_mismatch")
            if stamp > last:
                intervals.append((last, stamp, before))
        previous = (stamp, oid, before + change)
    return intervals


def _interval(order: _Order, units: Decimal, coin: str, fills: dict[int, list[dict]],
              start: int, stop: int) -> tuple[int, int]:
    # A peer's entry can predate the requested history. Its local timestamps
    # suffice only for settlements unambiguously outside the fill time window.
    if not any(oid in fills for oid in order.ids) and not start <= order.time <= stop:
        return order.time - _LAG, order.time + _LAG
    leg = _execution(order, units, coin, fills)
    return leg.first, leg.last


def _peer_position(
    row: dict, position: _Position, coin: str, orders: dict[int, list[dict]],
) -> tuple[_Position, int | None]:
    """Recover only exposure for an identified peer, never costs for its own close."""
    sd = row["signal_data"]
    if isinstance(sd, str):
        sd = json.loads(sd)
    if row["id"] == position.key or row["status"] != "CLOSED":
        return _position(row), None
    if "netting_account" not in sd and sd.get("netting_close_account") == position.account:
        # Pre-upgrade entry. The close account alone is insufficient: require
        # both exact orders in this wallet's history, including the older entry.
        peer = _position({**row, "signal_data": {**sd, "netting_account": position.account}})
        if not peer.exit or isinstance(peer.exit, _Flatten):
            raise _Hold("unverified_account")
        entry = _execution(peer.entry, peer.units, coin, orders)
        exit_fill = _execution(peer.exit, -peer.units, coin, orders)
        if entry.last >= exit_fill.first:
            raise _Hold("fill_chronology")
        return peer, None
    if sd.get("netting_close_mode") != "carried":
        return _position(row), None
    if (sd.get("netting_close_account") != position.account
            or sd.get("netting_under_minimum_close") is not True
            or sd.get("netting_fill_price_estimated") is not True
            or sd.get("exit_exchange_order_id") or sd.get("exit_exchange_order_ids")):
        raise _Hold("unsupported_fill")
    # This mid-price bookkeeping event did not change the wallet. Parse and
    # prove the entry independently. The real release, if needed, is below.
    entry_sd = {k: v for k, v in sd.items() if k not in (
        "netting_close_mode", "netting_under_minimum_close", "netting_fill_price_estimated",
    )}
    peer = _position({**row, "signal_data": entry_sd, "status": "OPEN", "closed_at": None, "fill_exit_price": None})
    booked = _stamp(row["closed_at"])
    if _execution(peer.entry, peer.units, coin, orders).last >= booked:
        raise _Hold("fill_chronology")
    return peer, booked


def _members(
    position: _Position, coin: str, book: list[dict], orders: dict[int, list[dict]],
) -> tuple[list[_Position], dict[int, list[_Position]], dict[str, int]]:
    """IDs may be shared only by slices of the exact same emergency exit."""
    members: dict[str, _Position] = {}
    entries: set[int] = set()
    exits: dict[int, list[_Position]] = {}
    carried = {}
    for row in book:
        if row["asset"].upper() != coin:
            continue
        peer, booked = _peer_position(row, position, coin, orders)
        if booked is not None:
            carried[peer.key] = booked
        if peer.account != position.account:
            raise _Hold("unverified_account")
        if peer.key in members or peer.entry.oid in entries or peer.entry.oid in exits:
            raise _Hold("duplicate_position_or_order")
        members[peer.key] = peer
        entries.add(peer.entry.oid)
        if not peer.exit:
            continue
        for oid in peer.exit.ids:
            group = exits.setdefault(oid, [])
            if oid in entries:
                raise _Hold("duplicate_position_or_order")
            if group:
                prior = group[0].exit
                if (not isinstance(prior, _Flatten) or not isinstance(peer.exit, _Flatten)
                        or prior.ids != peer.exit.ids or prior.mode != peer.exit.mode
                        or prior.price != peer.exit.price or prior.exchange_time != peer.exit.exchange_time
                        or abs(prior.time - peer.exit.time) > _LAG):
                    raise _Hold("duplicate_position_or_order")
            group.append(peer)
    if members.get(position.key) != position:
        raise _Hold("book_mismatch")
    return list(members.values()), exits, carried


def _carry_release(
    peer: _Position, booked: int, stop: int, coin: str, known_ids: set[int], orders: dict[int, list[dict]],
) -> tuple[int, int] | None:
    if booked > stop:
        return None
    # Exactly one unassigned order can remove this entire residual. No
    # splitting a combined carry, guessing between orders or pricing the peer.
    candidates = [
        oid for oid, rows in orders.items() if oid not in known_ids
        and any(booked < _integer(row["time"]) <= stop for row in rows)
    ]
    if len(candidates) != 1 or len(orders[candidates[0]]) != 1:
        raise _Hold("ambiguous_carry")
    oid = candidates[0]
    fill = orders[oid][0]
    release = _Order(oid, _integer(fill["time"]), _number(fill["px"]))
    leg = _execution(release, -peer.units, coin, orders)
    if leg.last >= stop:
        raise _Hold("ambiguous_carry")
    known_ids.add(oid)
    return leg.first, leg.last


def _funding_time(coin: str, hour: int, market: list[dict] | None) -> int:
    """Only the same market's actual settlement time can narrow a flat window."""
    if market is None:
        raise _Hold("need_funding_time")
    stamps = [_integer(row["time"]) for row in market if row["coin"].upper() == coin
              and _integer(row["time"]) // _HOUR == hour]
    if len(stamps) != 1 or stamps[0] % _HOUR > _SETTLEMENT_LAG:
        raise _Hold("ambiguous_settlement")
    return stamps[0]


def _reconcile(
    trade: dict, book: list[dict], fills: list[dict], funding: list[dict], market: list[dict] | None,
) -> dict:
    coin = trade["asset"].upper()
    position = _position(trade)
    if not coin.strip() or not position.exit:
        raise _Hold("invalid_trade")
    orders: dict[int, list[dict]] = {}
    other_coins = set()
    seen = set()
    for row in fills:
        if row["coin"].upper() != coin:
            if str(row.get("oid")).isdecimal():
                other_coins.add(int(row["oid"]))
            continue
        oid = _integer(row["oid"])
        tid = _integer(row["tid"])
        if tid in seen:
            raise _Hold("duplicate_fill")
        seen.add(tid)
        orders.setdefault(oid, []).append(row)
    members, exits, carried = _members(position, coin, book, orders)
    known_ids = set(exits).union(peer.entry.oid for peer in members)
    if other_coins & known_ids:
        raise _Hold("unsupported_fill")
    group = exits[position.exit.oid]
    opening = _execution(position.entry, position.units, coin, orders)
    net_units = sum((peer.units for peer in group), Decimal(0))
    closing = _execution(position.exit, -net_units, coin, orders)
    if isinstance(position.exit, _Flatten):
        for peer in group:
            # Even a same-hour flatten must prove every slice was actually
            # opened before the exit. The venue saw only the signed net.
            if (_execution(peer.entry, peer.units, coin, orders).last >= closing.first
                    or not peer.exit or closing.first < peer.exit.time - _LAG
                    or closing.last > peer.exit.time + _LAG):
                raise _Hold("fill_chronology")
        # All slices settle at the confirmed common VWAP. Allocate the single
        # actual fee (or rebate) by absolute size so offsetting legs never get
        # a fictitious rebate and the allocations conserve the venue total.
        gross_units = sum((abs(peer.units) for peer in group), Decimal(0))
        closing = _Execution(closing.first, closing.last, closing.notional * abs(position.units / net_units),
                             closing.fees * abs(position.units) / gross_units)
    payments = _payments(coin, funding, opening, closing)
    first_hour = opening.first // _HOUR
    last_hour = closing.first // _HOUR
    if len(carried) > 1 or (carried and isinstance(position.exit, _Flatten)):
        raise _Hold("ambiguous_carry")
    peers = []
    for peer in members:
        if peer.key == position.key:
            continue
        if first_hour == last_hour and not isinstance(position.exit, _Flatten):
            continue
        begin = _interval(peer.entry, peer.units, coin, orders, position.entry.time, position.exit.time)
        end = None
        if peer.exit:
            total = sum((p.units for p in exits[peer.exit.oid]), Decimal(0))
            end = _interval(peer.exit, -total, coin, orders, position.entry.time, position.exit.time)
        elif peer.key in carried:
            end = _carry_release(peer, carried[peer.key], closing.first, coin, known_ids, orders)
        if end and begin[0] >= end[1]:
            raise _Hold("fill_chronology")
        if (isinstance(position.exit, _Flatten) and peer not in group and begin[0] <= closing.last
                and (not end or end[1] >= closing.first)):
            raise _Hold("incomplete_flatten")
        peers.append((begin, end, peer.units))

    def exposure_at(left: int, right: int) -> Decimal:
        units = position.units
        for begin, end, quantity in peers:
            if (begin[0] <= right and begin[1] >= left) or (end and end[0] <= right and end[1] >= left):
                raise _Hold("ambiguous_settlement")
            if begin[1] < left and (not end or right < end[0]):
                units += quantity
        return units

    gaps = len(payments) != last_hour - first_hour
    if gaps or carried:
        intervals = _venue_positions(orders, known_ids, opening, closing)
    if gaps:
        # A flat wallet can have no funding row. Without its exact timestamp,
        # both the venue and the local book must prove zero for the full
        # settlement window. Never synthesize a payment or divide by zero.
        flat = [(start, stop) for start, stop, net in intervals if not net]
        observed = {stamp // _HOUR for stamp in payments}
        for hour in range(first_hour + 1, last_hour + 1):
            if hour in observed:
                continue
            left = hour * _HOUR
            right = left + _SETTLEMENT_LAG
            i = bisect_left(flat, (left,)) - 1
            if (i < 0 or flat[i][1] <= right) and any(a < right and b > left for a, b in flat):
                left = right = _funding_time(coin, hour, market)
                i = bisect_left(flat, (left,)) - 1
            if i < 0 or flat[i][1] <= right or exposure_at(left, right) != 0:
                raise _Hold("missing_settlements")

    paid = Decimal(0)
    for stamp, (net, credit) in payments.items():
        if carried and not any(a < stamp < b and units == net for a, b, units in intervals):
            raise _Hold("exposure_mismatch")
        exposure = exposure_at(stamp, stamp)
        if not exposure or abs(net - exposure) > abs(net) * Decimal("1e-12"):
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


def reconcile(
    trade: dict, book: list[dict], fills: list[dict], funding: list[dict], *, market: list[dict] | None = None,
) -> dict:
    """Return a verified net dollar result or a reason to keep the trade on hold."""
    if not all(isinstance(rows, list) for rows in (book, fills, funding)):
        return {"ok": False, "reason": "malformed_history"}
    try:
        with localcontext(Context(prec=36)):
            return _reconcile(trade, book, fills, funding, market)
    except _Hold as exc:
        return {"ok": False, "reason": str(exc)}
    except (KeyError, TypeError, AttributeError, ValueError, ArithmeticError, OSError):
        return {"ok": False, "reason": "malformed_history"}
