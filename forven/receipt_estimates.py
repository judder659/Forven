"""Optional trading desk estimates. Never consumed by accounting or trading controls."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from bisect import bisect_left
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from forven import netted_costs as netted
from forven import probation_costs as costs
from forven.execution_results import UNRESOLVED_COST_FLAGS
from forven.receipt_archive import NAME, identity

log = logging.getLogger(__name__)
_HOUR = 3_600_000
_DAY = 24 * _HOUR
_BAD = (KeyError, TypeError, AttributeError, ValueError, ArithmeticError, OSError)
_ZERO = Decimal(0)


@dataclass(frozen=True)
class _Fill:
    oid: str
    at: int
    units: Decimal
    price: Decimal
    fee: Decimal
    before: Decimal
    client: str | None

    @property
    def after(self) -> Decimal:
        return self.before + self.units


def _fill(parts: list[dict]) -> _Fill:
    """Combine only same-time partials that form one continuous position change."""
    first = parts[0]
    at = netted._integer(first["time"])
    sign = {"B": 1, "A": -1}[first["side"]]
    sequence = sorted(parts, key=lambda f: sign * netted._number(f["startPosition"]))
    start = netted._number(sequence[0]["startPosition"])
    size = notional = fee = _ZERO
    for f in sequence:
        qty, price = netted._number(f["sz"]), netted._number(f["px"])
        if (f["side"] != first["side"] or f["coin"] != first["coin"] or f["time"] != at
                or f["feeToken"] != "USDC" or f.get("cloid") != first.get("cloid")
                or netted._number(f["startPosition"]) != start + sign * size or qty <= 0 or price <= 0):
            raise ValueError("Inconsistent order")
        size += qty
        notional += qty * price
        fee += netted._number(f["fee"])
    return _Fill(str(first["oid"]), at, sign * size, notional / size, fee, start, first.get("cloid"))


def _funding(
    tape: list[_Fill], postings: list[dict], first: int, last: int,
) -> dict[int, tuple[Decimal, bool]]:
    """Estimated credit per signed unit at each settlement. Never synthesize exchange events."""
    days: dict[int, list[dict]] = defaultdict(list)
    for row in postings:
        days[row["time"] // _DAY].append(row)
    rates: dict[int, tuple[Decimal, bool]] = {}
    times = [f.at for f in tape]

    def exposure(at: int) -> Decimal:
        index = bisect_left(times, at)
        return tape[index - 1].after if index else tape[0].before

    cursor = 0
    for hour in range(tape[0].at // _HOUR + 1, tape[-1].at // _HOUR + 1):
        # Bound work to observed intervals. Positions that are flat for a
        # whole settlement window have no wallet funding to allocate.
        at = hour * _HOUR
        while cursor < len(tape) and tape[cursor].at < at:
            cursor += 1
        if cursor and cursor < len(tape) and tape[cursor - 1].after == tape[cursor].before == 0:
            if tape[cursor].at > at + netted._SETTLEMENT_LAG:
                rates[hour] = (_ZERO, False)

    for day, records in days.items():
        daily = [r for r in records if r["delta"].get("nSamples") is not None and r["time"] % _DAY == 0]
        hourly = [r for r in records if r not in daily]
        left = day * _DAY
        if daily and not hourly:
            if first > left or last < left + _DAY or len(daily) != 1:
                continue
            delta = daily[0]["delta"]
            # The daily total is known, its hourly distribution is not.
            # Weight by absolute wallet size, then split by signed slice size.
            sizes = {}
            for h in range(day * 24, day * 24 + 24):
                t = h * _HOUR
                size = exposure(t)
                if size:
                    sizes[h] = size
            count = netted._integer(delta["nSamples"])
            if (len(sizes) != count or
                    abs(sum(sizes.values()) / count - netted._number(delta["szi"])) > Decimal("1e-10")):
                continue
            credit = netted._number(delta["usdc"]) / sum(map(abs, sizes.values()))
            for h, size in sizes.items():
                rates[h] = (credit if size > 0 else -credit, True)
        else:
            for row in hourly:
                delta = row["delta"]
                stamp = row["time"]
                hour, lag = divmod(stamp, _HOUR)
                size = netted._number(delta["szi"])
                if (lag <= netted._SETTLEMENT_LAG and size and exposure(stamp) == size
                        and (delta.get("nSamples") in (None, 1))):
                    rates[hour] = (netted._number(delta["usdc"]) / size, False)
    return rates


def _eligible(sd: dict, account: str) -> bool:
    carried = sd.get("netting_close_mode") == "carried"
    flags = set(UNRESOLVED_COST_FLAGS)
    if carried:
        flags -= {"netting_under_minimum_close", "netting_fill_price_estimated"}
    return (
        sd.get("netting") is True and sd.get("entry_finalization_state") == "finalized_direct"
        and sd.get("close_incomplete") is False and not any(sd.get(k) for k in flags)
        and not sd.get("emergency_ledger_adjustment") and not sd.get("exit_exchange_order_ids")
        and sd.get("close_reason") in {"signal", "stop_loss", "take_profit", "kill_switch", "disaster_stop",
                                       "manual_close", "manual_force_close", "manual_flip_close"}
        and all(sd.get(k) in (None, account) for k in ("netting_account", "netting_close_account"))
    )


def _assign(
    tape: list[_Fill], entries: dict[str, _Fill], closed: dict[str, int], named: dict[str, str],
    reserved: set[str], switches: set[str],
) -> dict[str, tuple[_Fill, str]]:
    """Use a recorded ID first, then a unique, quantity-conserving allocation."""
    proposals: dict[str, list[tuple[_Fill, str]]] = defaultdict(list)
    owners: dict[str, list[str]] = defaultdict(list)
    for tid, oid in named.items():
        owners[oid].append(tid)
    for fill in tape:
        anchored = owners[fill.oid]
        if fill.oid in reserved or len(anchored) > 1:
            continue
        if anchored:
            key = anchored[0]
            if entries[key].at >= fill.at or abs(closed[key] - fill.at) > 120_000:
                continue
            if entries[key].units == -fill.units:
                proposals[key].append((fill, "matched"))
                continue
        candidates = [
            k for k, entry in entries.items()
            if k not in named and entry.at < fill.at and entry.units * fill.units < 0
            and (0 if anchored else -30_000) <= fill.at - closed[k] <= _DAY
        ]
        # An oversized named IOC may include a prior residual. A shared
        # emergency order must flatten the wallet near a logged shutdown.
        flatten = not fill.after and any(k in switches and abs(closed[k] - fill.at) <= 30_000 for k in candidates)
        if anchored or flatten:
            batch = anchored + candidates
            if (len(batch) > 1 and all(entries[k].units * fill.units < 0 for k in batch)
                    and sum(entries[k].units for k in batch) == -fill.units):
                for k in batch:
                    proposals[k].append((fill, "shared"))
        elif fill.client:
            # An unmatched delayed maintenance fill must be unique in both directions.
            single = [k for k in candidates if entries[k].units == -fill.units and closed[k] <= fill.at]
            if len(single) == 1:
                proposals[single[0]].append((fill, "delayed"))
    blocked = {f.oid for options in proposals.values() if len(options) > 1 for f, _ in options}
    return {k: options[0] for k, options in proposals.items() if len(options) == 1 and options[0][0].oid not in blocked}


def _asset(
    rows: list[dict], tape: list[_Fill], matches: dict[str, tuple], account: str,
    funding: list[dict], first: int, last: int,
) -> dict[str, dict]:
    by_id = {f.oid: f for f in tape}
    if any(x.at >= y.at or x.after != y.before for x, y in zip(tape, tape[1:])):
        return {}
    entries, named, closed = {}, {}, {}
    reserved: set[str] = set()
    switches: set[str] = set()
    for row in rows:
        sd = costs._meta(row)
        tid = row["id"]
        entry_id = str(sd.get("entry_exchange_order_id"))
        reserved.add(entry_id)
        match = matches.get(tid)
        oid = sd.get("exit_exchange_order_id") or (match and match[5])
        if match and match[6]:
            oid = oid or json.loads(match[6])["costs"].get("exit_oid")
        retries = sd.get("exit_exchange_order_ids")
        if isinstance(retries, list):
            reserved.update(map(str, retries))
        if not match or match[3] is None or match[6] or not _eligible(sd, account):
            if oid:
                reserved.add(str(oid))
            continue
        entry = by_id.get(entry_id)
        if (not entry or not entry.client or entry.client != sd.get("entry_exchange_client_order_id")
                or netted._number(sd.get("filled_size", row["size"])) != abs(entry.units)):
            if oid:
                reserved.add(str(oid))
            continue
        entries[tid] = entry
        closed[tid] = netted._stamp(row["closed_at"])
        if sd.get("close_reason") == "kill_switch":
            switches.add(tid)
        if oid:
            named[tid] = str(oid)
            fill = by_id.get(str(oid))
            if fill and not match[4] and not match[5]:
                # An oversized order can combine the named slice with older
                # residuals. Its price must still match the recorded fill.
                if (abs(fill.units) <= abs(entry.units) or not row.get("fill_exit_price")
                        or netted._number(row["fill_exit_price"]) != fill.price):
                    reserved.add(str(oid))
    assigned = _assign(tape, entries, closed, named, reserved, switches)
    if not assigned:
        return {}
    rates = _funding(tape, funding, first, last)
    results = {}
    for tid, (exit_fill, method) in assigned.items():
        entry = entries[tid]
        if method == "delayed" and any(closed[tid] < f.at < exit_fill.at for f in tape):
            continue
        hours = range(entry.at // _HOUR + 1, exit_fill.at // _HOUR + 1)
        if not first <= entry.at < exit_fill.at <= last or not all(h in rates for h in hours):
            continue
        gross = (exit_fill.price - entry.price) * entry.units
        fees = entry.fee + exit_fill.fee * abs(entry.units / exit_fill.units)
        credit = sum((rates[h][0] * entry.units for h in hours), _ZERO)
        if method == "matched" and matches[tid][5]:
            method = "candidate"
        amounts = {"gross_usd": float(gross), "fees_usd": float(fees), "funding_credit_usd": float(credit),
                   "estimated_pnl_usd": float(gross - fees + credit), "exit_price": float(exit_fill.price)}
        if all(math.isfinite(v) for v in amounts.values()):
            results[tid] = {**amounts, "exit_time_ms": exit_fill.at, "method": method,
                            "daily_allocation": any(rates[h][1] for h in hours)}
    return results


def _source(account: str, rows: list[dict]) -> str:
    # Include closed siblings used in shared exits and outstanding order claims.
    evidence = []
    for row in rows:
        if row["status"] == "CLOSED":
            evidence.append(row)
        else:
            sd = costs._meta(row)
            evidence.append([row["id"], sd.get("entry_exchange_order_id"), sd.get("exit_exchange_order_id"),
                             sd.get("exit_exchange_order_ids")])
    return costs._digest([account, evidence])


def project(
    books: dict[str, costs._CostBook], account: str, orders: dict[int, list[dict]],
    funding: dict[str, list[dict]], daily: dict[str, list[dict]], matches: list[tuple],
    first: int, last: int,
) -> list[tuple]:
    """Keep estimates in a separate index. Missing evidence cannot invalidate real receipts."""
    index = {row[1]: row for row in matches}
    result = []
    by_coin: dict[str, list[list[dict]]] = defaultdict(list)
    for parts in orders.values():
        by_coin[parts[0]["coin"].upper()].append(parts)
    for coin, book in books.items():
        try:
            tape = sorted((_fill(parts) for parts in by_coin[coin]), key=lambda f: f.at)
            estimates = _asset(book.rows, tape, index, account, funding[coin] + daily[coin], first, last)
            if estimates:
                source = _source(account, book.rows)
                result.append((account, coin, source, json.dumps(estimates), costs._digest([source, estimates])))
        except _BAD as exc:
            log.warning("Skipping incomplete %s reconstruction (%s)", coin, type(exc).__name__)
    return result


def read(ledger: sqlite3.Connection, assets: set[str]) -> dict[str, dict]:
    """Only the live desk may request estimates. Reject stale books and altered projections."""
    if not assets:
        return {}
    try:
        name = ledger.execute("PRAGMA database_list").fetchone()[2]
        if not name or Path(name).name != "forven.db":
            return {}
        path = Path(name).with_name(NAME)
        if not path.is_file() or path.is_symlink():
            return {}
        account = identity(ledger)[2]
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='desk_estimates'").fetchone():
                return {}
            saved = db.execute(
                "SELECT asset,source,payload,checksum FROM desk_estimates WHERE account=?", (account,)
            ).fetchall()
        results = {}
        for coin, source, raw, checksum in saved:
            if coin not in assets or source != _source(account, costs._book(ledger, coin)):
                continue
            estimates = json.loads(raw)
            if checksum == costs._digest([source, estimates]):
                results.update(estimates)
        return results
    except (OSError, sqlite3.Error, TypeError, ValueError):
        log.warning("Reconstruction unavailable for this report.")
        return {}
