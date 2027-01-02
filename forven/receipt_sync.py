"""Archive public Hyperliquid history and reconcile reporting receipts, without signing."""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
import urllib.request
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from forven import netted_costs as netted
from forven import probation_costs as costs
from forven import receipt_estimates
from forven.receipt_archive import NAME, identity, open_archive
from forven.receipt_recovery import manual_close, recover, split_entry

_HOUR = 3_600_000
_OVERLAP = 6 * _HOUR
_WEEK = 168 * _HOUR
Rows = list[dict[str, Any]]


def _fetch(wallet: str, testnet: bool, kind: str, start: int, stop: int) -> Rows:
    url = "https://api.hyperliquid-testnet.xyz/info" if testnet else "https://api.hyperliquid.xyz/info"

    def page(left: int, right: int) -> Rows:
        body = {"type": kind, "user": wallet, "startTime": left, "endTime": right}
        if kind == "userFillsByTime":
            body["aggregateByTime"] = False
        request = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.load(response)

    return costs._history(page, start, stop, 2000 if kind == "userFillsByTime" else 500)


def _key(kind: str, row: dict) -> str:
    if kind == "userFillsByTime":
        return f"{row['coin']}:{netted._integer(row['tid'])}"
    delta = row["delta"]
    if delta["type"] != "funding":
        raise ValueError("Unexpected funding record.")
    # Aggregates can replace granular history at the venue. Keep both versions.
    samples = delta.get("nSamples")
    if samples is not None and netted._integer(samples) > 1:
        return f"{delta['coin']}:{row['time']}:aggregate:{costs._digest(row)}"
    return f"{delta['coin']}:{row['time']}"


def _capture(db: sqlite3.Connection, ledger: sqlite3.Connection, since: int | None, now: int) -> str:
    wallet, testnet, account = identity(ledger)
    previous = db.execute("SELECT account,since_ms,until_ms FROM capture").fetchone()
    if previous:
        if previous[0] != account:
            raise ValueError("Archive wallet or network changed. Use a separate profile.")
        if previous[2] > now:
            raise ValueError("Archive cursor is in the future.")
        start = max(previous[1], previous[2] - _OVERLAP)
        if since is not None:
            start = min(start, since)
    elif since is not None:
        start = since
    else:
        raise ValueError("First capture requires --since YYYY-MM-DD in UTC.")
    if not 0 < start <= now or (since is not None and since > now):
        raise ValueError("Invalid capture interval.")
    first = min(previous[1], start) if previous else start
    # Do not hold a ledger or archive transaction across HTTP requests.
    incoming = []
    while start <= now:
        stop = min(start + _WEEK - 1, now)
        for kind in ("userFillsByTime", "userFunding"):
            seen = set()
            for row in _fetch(wallet, testnet, kind, start, stop):
                key = _key(kind, row)
                stamp = netted._integer(row["time"])
                if key in seen or not start <= stamp <= stop:
                    raise ValueError("Duplicate or out-of-window exchange event.")
                seen.add(key)
                incoming.append((account, kind, key, stamp, json.dumps(row, sort_keys=True),
                                 costs._digest([account, kind, row])))
        start = stop + 1
    if identity(ledger) != (wallet, testnet, account):
        raise ValueError("Wallet or network changed during capture.")
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT account,since_ms,until_ms FROM capture").fetchone() != previous:
            raise ValueError("Another capture advanced the cursor.")
        for event in incoming:
            prior = db.execute("SELECT checksum FROM events WHERE account=? AND kind=? AND event_key=?",
                               event[:3]).fetchone()
            if prior and prior[0] != event[-1]:
                raise ValueError("Conflicting exchange history. Review archive before continuing.")
            if not prior:
                db.execute("INSERT INTO events VALUES (?,?,?,?,?,?)", event)
        db.execute("INSERT OR REPLACE INTO capture VALUES (?,?,?)", (account, first, now))
    return account


def _history(db: sqlite3.Connection, account: str) -> tuple[Rows, Rows, Rows]:
    fills, funding = [], []
    aggregates = []
    for kind, raw, checksum in db.execute("SELECT kind,payload,checksum FROM events WHERE account=?", (account,)):
        row = json.loads(raw)
        if checksum != costs._digest([account, kind, row]):
            raise ValueError("Corrupt archived exchange event.")
        if kind == "userFillsByTime":
            fills.append(row)
        elif int(row["delta"].get("nSamples") or 1) > 1:
            # Never spread an aggregate across hours. The reconciler independently
            # requires every hourly payment or proof of a flat settlement interval.
            aggregates.append(row)
        else:
            funding.append(row)
    return fills, funding, aggregates


def _leg_fee(trade: dict, leg: str, oid: object, orders: dict[int, Rows]) -> str | None:
    """Separate order-level evidence. This never makes an incomplete net measurable."""
    try:
        side = {"long": 1, "short": -1}[trade["direction"].lower()]
        units = netted._number(trade["size"])
        price = netted._number(trade[f"fill_{leg}_price"])
        if price <= 0 or units <= 0:
            return None
        stamp = netted._stamp(trade["opened_at" if leg == "entry" else "closed_at"])
        order = netted._Order(netted._integer(oid), stamp, price)
        signed = units * side * (1 if leg == "entry" else -1)
        return str(netted._execution(order, signed, trade["asset"].upper(), orders).fees)
    except (TypeError, ValueError, KeyError, AttributeError, ArithmeticError, OSError):
        return None


def _project(ledger: sqlite3.Connection, account: str, fills: Rows, funding: Rows,
             first: int, last: int, aggregates: Rows | None = None) -> tuple[list[tuple], list[tuple]]:
    orders: dict[int, Rows] = defaultdict(list)
    fills_by_asset: dict[str, Rows] = defaultdict(list)
    funding_by_asset: dict[str, Rows] = defaultdict(list)
    for row in fills:
        oid = netted._integer(row["oid"])
        if orders[oid] and orders[oid][0]["coin"].upper() != row["coin"].upper():
            raise ValueError("Order appears on different assets.")
        orders[oid].append(row)
        fills_by_asset[row["coin"].upper()].append(row)
    for row in funding:
        funding_by_asset[row["delta"]["coin"].upper()].append(row)

    daily_by_asset: dict[str, Rows] = defaultdict(list)
    for row in aggregates or []:
        daily_by_asset[row["delta"]["coin"].upper()].append(row)

    # Use the same overlap and refusal rules as the regular cost verifier.
    with ledger:
        ledger.execute("BEGIN")
        assets = ledger.execute("""SELECT DISTINCT UPPER(asset) FROM trades
            WHERE execution_type='live' AND status='CLOSED' AND asset IS NOT NULL
            AND datetime(closed_at)>=datetime(?,'unixepoch')""", (first // 1000,)).fetchall()
        books = {asset: costs._CostBook(costs._book(ledger, asset)) for asset, in assets}
    claimed: Counter[str] = Counter()
    for book in books.values():
        for row in book.rows:
            sd = costs._meta(row)
            for field in ("entry_exchange_order_id", "exit_exchange_order_id"):
                if sd.get(field):
                    claimed[str(sd[field])] += 1
            retries = sd.get("exit_exchange_order_ids")
            if isinstance(retries, list):
                claimed.update(map(str, retries))

    matches = []
    suggestions: Counter[str] = Counter()
    candidates: dict[str, tuple[str, dict]] = {}
    for asset, book in books.items():
        for trade in book.rows:
            sd = costs._meta(trade)
            if (trade["status"] != "CLOSED" or trade["execution_type"] != "live" or sd.get("netting") is not True
                    or any(sd.get(k) not in (None, account) for k in ("netting_account", "netting_close_account"))):
                continue
            try:
                if not first <= netted._stamp(trade["closed_at"]) <= last:
                    continue
            except (TypeError, ValueError, OverflowError, OSError):
                continue
            entry, exit_id = sd.get("entry_exchange_order_id"), sd.get("exit_exchange_order_id")
            entry_fee = _leg_fee(trade, "entry", entry, orders) if claimed[str(entry)] == 1 else None
            exit_fee = _leg_fee(trade, "exit", exit_id, orders) if claimed[str(exit_id)] == 1 else None
            candidate = None
            receipt = None
            reason = "missing_account" if not sd.get("netting_account") else "unresolved_order"
            legacy = (entry_fee is not None and exit_fee is not None
                      and costs.legacy_report_entry(sd, account))
            if costs._reviewable(sd, account) or legacy:
                source = costs._cost_source(trade, book, account)
                peers = costs._overlap(trade, book.candidates(trade), account)
                if legacy and source:
                    # Both exact, uniquely claimed order IDs matched the closing
                    # wallet. Only the in-memory projection gets the proven tag.
                    source = costs._digest(["archived_entry_orders", source])
                    trade = {**trade, "signal_data": {**sd, "netting_account": account}}
                    peers = [trade if p["id"] == trade["id"] else p for p in peers]
                result = netted.reconcile(trade, peers, fills_by_asset[asset], funding_by_asset[asset])
                if result.get("reason") == "price_mismatch" and source and not legacy:
                    projected = [split_entry(peer, orders) for peer in peers]
                    result = netted.reconcile(split_entry(trade, orders), projected,
                                              fills_by_asset[asset], funding_by_asset[asset])
                    if result["ok"]:
                        result["proof"] = "split_entry_v1"
                        source = costs.split_source(source, peers)
                reason = result.get("reason", "missing_source")
                if source and result["ok"] is True:
                    receipt = json.dumps({"source": source, "costs": result,
                                          "checksum": costs._digest([source, result])})
                    reason = "verified"
            elif (entry_fee is not None and not exit_id and not sd.get("exit_exchange_order_ids")
                  and ((not sd.get("netting_account") and trade.get("fill_exit_price"))
                       or manual_close(sd, account))):
                if manual_close(sd, account) and trade.get("fill_exit_price") is None:
                    trade = {**trade, "fill_exit_price": trade.get("exit_price")}
                # No inference is fed back into the book, even for a unique candidate.
                possible = {str(r["oid"]) for r in fills_by_asset[asset] if str(r["oid"]) not in claimed
                            and _leg_fee(trade, "exit", r["oid"], orders) is not None}
                if len(possible) == 1:
                    candidate = possible.pop()
                    suggestions[candidate] += 1
                    candidates[trade["id"]] = (asset, trade)
            matches.append((account, trade["id"], reason, entry_fee, exit_fee, candidate, receipt))
    for index, match in enumerate(matches):
        _, tid, _, entry_fee, _, candidate, _ = match
        if candidate is None:
            continue
        if suggestions[candidate] != 1:
            matches[index] = (*match[:5], None, None)
            continue
        asset, trade = candidates[tid]
        book = books[asset]
        peers = costs._overlap(trade, book.candidates(trade), account)
        result = recover(trade, costs._meta(trade), account, candidate, peers, orders,
                         fills_by_asset[asset], funding_by_asset[asset] + daily_by_asset[asset], first, last)
        if result and (source := costs.recovered_source(book.by_id[tid], book, account, candidate)):
            receipt = json.dumps({"source": source, "costs": result, "checksum": costs._digest([source, result])})
            fee = _leg_fee(trade, "exit", candidate, orders)
            matches[index] = (account, tid, "verified_round_trip", entry_fee, fee, None, receipt)
    estimates = receipt_estimates.project(
        books, account, orders, funding_by_asset, daily_by_asset, matches, first, last,
    )
    return matches, estimates


def sync(profile: Path, *, since: int | None = None) -> dict[str, Any]:
    """Capture a complete interval, then rebuild the disposable report index."""
    path = profile.resolve()
    with FileLock(str(path / NAME) + ".lock", timeout=15):
        return _sync(path, since)


def sync_due() -> dict[str, Any] | None:
    """One background collector per active profile, shared by all API workers."""
    from forven.config import FORVEN_HOME

    path = FORVEN_HOME.resolve()
    if not (path / "forven.db").is_file():
        return None
    try:
        with FileLock(str(path / NAME) + ".lock", timeout=0):
            return _sync(path, None, automatic=True) or None
    except Timeout:
        return None


def _sync(path: Path, since: int | None, *, automatic: bool = False) -> dict[str, Any]:
    with closing(sqlite3.connect((path / "forven.db").as_uri() + "?mode=ro", uri=True, timeout=2)) as ledger:
        ledger.execute("PRAGMA query_only=ON")
        ledger.row_factory = sqlite3.Row
        now = int(time.time() * 1000)
        if automatic:
            try:
                account = identity(ledger)[2]
            except ValueError:
                return {}
            oldest = ledger.execute("""
                SELECT MIN(unixepoch(opened_at)) FROM trades
                WHERE execution_type='live' AND status IN ('OPEN','CLOSED')
                AND json_valid(signal_data) AND json_extract(signal_data,'$.netting')=1
                AND COALESCE(json_extract(signal_data,'$.netting_account'), ?) = ?
                AND COALESCE(json_extract(signal_data,'$.paper_test_simulation'),0)=0
                AND COALESCE(json_extract(signal_data,'$.forced_test_signal'),0)=0
            """, (account, account)).fetchone()[0]
            if not oldest or oldest * 1000 > now:
                return {}
        with closing(open_archive(path / NAME)) as archive:
            if automatic:
                cursor = archive.execute("SELECT account,until_ms FROM capture").fetchone()
                if not cursor:
                    since = (oldest // 86400) * 86400000
                elif cursor[0] == account and 0 <= now - cursor[1] < 600_000:
                    return {}
            account = _capture(archive, ledger, since, now)
            first, last = archive.execute("SELECT since_ms,until_ms FROM capture WHERE account=?", (account,)).fetchone()
            fills, funding, aggregates = _history(archive, account)
            matches, estimates = _project(ledger, account, fills, funding, first, last, aggregates)
            if identity(ledger)[2] != account:
                raise ValueError("Wallet changed during reconciliation.")
            with archive:
                archive.execute("BEGIN IMMEDIATE")
                if archive.execute("SELECT until_ms FROM capture WHERE account=?", (account,)).fetchone()[0] != last:
                    raise ValueError("Concurrent capture. Retry reconciliation.")
                archive.execute("DELETE FROM desk_estimates WHERE account=?", (account,))
                archive.executemany("INSERT INTO desk_estimates VALUES (?,?,?,?,?)", estimates)
                archive.execute("DELETE FROM matches WHERE account=?", (account,))
                archive.executemany("INSERT INTO matches VALUES (?,?,?,?,?,?,?)", matches)
            return {"through": datetime.fromtimestamp(last / 1000, timezone.utc).isoformat(),
                    "fills": len(fills), "hourly_funding": len(funding), "aggregates_held": len(aggregates),
                    "entry_fees": sum(m[3] is not None for m in matches),
                    "exit_fees": sum(m[4] is not None for m in matches),
                    "candidate_exits": sum(m[5] is not None for m in matches),
                    "closes": dict(Counter(m[2] for m in matches))}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--since", type=date.fromisoformat, help="First date to capture in UTC (YYYY-MM-DD)")
    args = parser.parse_args()
    start = datetime.combine(args.since, datetime.min.time(), timezone.utc) if args.since else None
    print(json.dumps(sync(args.profile, since=int(start.timestamp() * 1000) if start else None), sort_keys=True))


if __name__ == "__main__":
    main()
