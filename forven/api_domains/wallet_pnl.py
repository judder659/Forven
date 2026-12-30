"""Master-wallet realized perp cash flows, independent of strategy attribution.

Older funding is delivered in UTC day buckets. Never split a bucket across
trades or a rolling cutoff. This projection cannot provide admission evidence.
"""
from __future__ import annotations

import logging
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from threading import Lock
from time import time
from typing import Any

from forven import probation_costs
from forven.netted_costs import _integer, _number

log = logging.getLogger(__name__)
_HOUR = 3_600_000
_DAY = 24 * _HOUR
_LOCK = Lock()
_cached: tuple[str, float, dict[str, Any]] | None = None


def _coin(row: dict) -> str:
    coin = row["coin"]
    if not isinstance(coin, str) or not coin or coin.startswith("@") or "/" in coin or ":" in coin:
        raise ValueError("Unsupported instrument")
    return coin


def _amount(raw: object) -> Decimal:
    value = _number(raw)
    if abs(value) >= 10**18 or value.as_tuple().exponent < -18:
        raise ValueError("Invalid amount")
    return value


def _window(
    state: dict, fills: list[dict], funding: list[dict], days: int,
) -> dict[str, Any]:
    """Verify fill continuity and funding coverage against the ending venue position."""
    end = _integer(state["time"])
    start = (end // _DAY - days + 1) * _DAY
    if not isinstance(state["assetPositions"], list):
        raise ValueError("Missing closing positions")
    sizes: dict[str, Decimal] = {}
    for row in state["assetPositions"]:
        position = row["position"]
        coin = _coin(position)
        if coin in sizes:
            raise ValueError("Duplicate position")
        sizes[coin] = _amount(position["szi"])

    gross = fees = credit = Decimal(0)
    daily: dict[int, Decimal] = defaultdict(Decimal)
    seen: set[tuple[str, int]] = set()
    activity: dict[str, list[dict]] = defaultdict(list)
    for row in fills:
        stamp = _integer(row["time"])
        if not start <= stamp <= end:
            continue
        coin = _coin(row)
        key = (coin, _integer(row["tid"]))
        if (key in seen or row["feeToken"] != "USDC" or row["side"] not in ("A", "B")
                or row["dir"] not in ("Open Long", "Open Short", "Close Long", "Close Short",
                                      "Long > Short", "Short > Long")):
            raise ValueError("Duplicate or unsupported fill")
        seen.add(key)
        pnl, fee = _amount(row["closedPnl"]), _amount(row["fee"])
        gross += pnl
        fees += fee
        daily[stamp // _DAY] += pnl - fee
        activity[coin].append(row)

    # Walk backwards from the venue snapshot. Preserve the exchange's ordering
    # for fills in the same millisecond (trade identifiers are not sequential).
    expected: dict[tuple[str, int], Decimal] = {}
    for coin in sizes.keys() | activity.keys():
        size = sizes.get(coin, Decimal(0))
        hour = end // _HOUR
        for row in reversed(sorted(activity[coin], key=lambda r: r["time"])):
            filled = _amount(row["sz"])
            before = _amount(row["startPosition"])
            if filled <= 0 or size != before + (filled if row["side"] == "B" else -filled):
                raise ValueError("Fill history does not match the position")
            if size:
                for h in range(hour, row["time"] // _HOUR, -1):
                    expected[coin, h] = size
            size, hour = before, row["time"] // _HOUR
        if size:
            for h in range(hour, start // _HOUR - 1, -1):
                expected[coin, h] = size

    counts = Counter((coin, h // 24) for coin, h in expected)
    hourly: set[tuple[str, int]] = set()
    grouped: set[tuple[str, int]] = set()
    for row in funding:
        stamp = _integer(row["time"])
        if not start <= stamp <= end:
            continue
        delta = row["delta"]
        coin = _coin(delta)
        bucket = (coin, stamp // _DAY)
        slot = (coin, stamp // _HOUR)
        if delta["type"] != "funding" or bucket in grouped:
            raise ValueError("Duplicate or unsupported payment")
        if delta.get("nSamples") is not None:
            samples = _integer(delta["nSamples"])
            if (stamp % _DAY or stamp // _DAY == end // _DAY or counts[bucket] != samples
                    or any((coin, stamp // _HOUR + h) in hourly for h in range(24))):
                raise ValueError("Incomplete daily funding")
            grouped.add(bucket)
            counts[bucket] = 0
        else:
            if slot in hourly or expected.get(slot) != _amount(delta["szi"]):
                raise ValueError("Funding does not match the position")
            hourly.add(slot)
            counts[bucket] -= 1
        amount = _amount(delta["usdc"])
        credit += amount
        daily[stamp // _DAY] += amount
    if any(counts.values()):
        raise ValueError("Missing funding payments")

    total = Decimal(0)
    curve = [{"time": start, "value": 0.0}]
    for day in range(start // _DAY, end // _DAY + 1):
        total += daily[day]
        curve.append({"time": min((day + 1) * _DAY - 1, end), "value": float(total)})
    return {"gross": float(gross), "fees": float(fees), "funding": float(credit),
            "net": float(gross - fees + credit), "fills": len(seen), "curve": curve}


def _identity() -> tuple[bool, str, str]:
    from forven.api_domains.trading import current_account_scope
    from forven.exchange import books

    network, wallet = probation_costs._account()
    scope = current_account_scope()
    if not wallet or not scope or books.books_enabled():
        raise ValueError("Requires a single configured wallet")
    return network, wallet, scope


def _read(identity: tuple[bool, str, str]) -> dict[str, Any]:
    network, wallet, scope = identity
    info, address = probation_costs.account_reader(network, wallet)
    state = info.user_state(address)
    stamp = _integer(state["time"])
    if abs(stamp - time() * 1000) > 60_000:
        raise ValueError("Stale account snapshot")
    first = datetime.fromtimestamp((stamp // _DAY - 29) * 86400, timezone.utc)
    last = datetime.fromtimestamp(stamp / 1000, timezone.utc)
    fills, funding = probation_costs._read_account(network, wallet, first, last)
    windows = {}
    for days in (7, 30):
        try:
            windows[f"{days}d"] = _window(state, fills, funding, days)
        except (ValueError, ArithmeticError, KeyError, TypeError, AttributeError) as exc:
            log.warning("Wallet P&L could not reconcile %sd: %s", days, type(exc).__name__)
    if _identity() != identity:
        raise ValueError("Wallet changed")
    return {"account_scope": scope, "as_of": stamp, "windows": windows}


def wallet_pnl() -> dict[str, Any]:
    """Bound exchange reads across dashboard polls. Never reuse a different wallet's result."""
    global _cached
    try:
        with _LOCK:
            identity = _identity()
            now = time()
            if (_cached and _cached[0] == identity[2] and 0 <= now - _cached[1] < 120
                    and int(now // 86400) == int(_cached[1] // 86400)):
                return _cached[2]
            result = _read(identity)
            _cached = (identity[2], now, result)
            return result
    except Exception as exc:
        log.warning("Wallet P&L unavailable: %s", type(exc).__name__)
        return {"windows": {}}
