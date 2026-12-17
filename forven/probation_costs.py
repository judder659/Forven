"""Read-only venue evidence for the probation ladder.

The order path only records provenance. A protected operator action can match
already closed trades to the account's fills and funding. It never changes the
trade ledger. The ladder and its writer both recheck the local inputs.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from forven.execution_results import UNRESOLVED_COST_FLAGS
from forven.netted_costs import exposure_evidence
from forven.transition_evidence import evidence_timestamp, result_object

_KEY = "forven:probation:netted_costs:"
_BUFFER = timedelta(seconds=120)


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        val = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return val if math.isfinite(val) else None


def _shared(sd: dict) -> bool:
    return any(k in sd for k in ("netting_account", "netting_close_account", "netting_close_mode")) or bool(
        sd.get("netting")
    )


def costs_known(trade: dict, sd: dict, binding: dict) -> bool:
    """Unknown costs cannot earn size. Historical approvals keep their recorded losses."""
    if any(sd.get(flag) for flag in UNRESOLVED_COST_FLAGS) or sd.get("funding_complete", True) is not True:
        return False
    # Older engine records predate the new close receipts. They can only
    # contribute to full-period monitoring after an approved engine change.
    engine = binding.get("engine_version")
    if engine is not None and (type(engine) is not int or engine <= 0):
        return False
    if engine is None or engine < 14:
        return True
    if _shared(sd):
        return "verified_costs" in trade
    # A direct close uses the scanner's recorded fee model and the actual
    # funding since entry. No gross dollar or price-only fallback earns size.
    entry, exit_price, size, leverage, fees, net = (
        _number(trade.get(k)) for k in ("fill_entry_price", "fill_exit_price", "size", "leverage",
                                        "fees_pct", "net_pnl_pct")
    )
    paid = _number(sd.get("funding_usd"))
    if (not all(v is not None and v > 0 for v in (entry, exit_price, size, leverage)) or fees is None
            or fees < 0 or net is None or paid is None or sd.get("pnl_is_equity_fraction") or "gross_pnl_usd" in sd):
        return False
    margin = entry * size / leverage
    if not math.isfinite(margin) or margin <= 0:
        return False
    gross = (exit_price - entry) * size * (1 if str(trade.get("direction")).lower() == "long" else -1)
    # Scanner rounds dollar funding to six places and fee/return fractions to eight.
    return math.isclose(gross - fees * margin - paid, net * margin, rel_tol=1e-8, abs_tol=1e-6 + 2e-8 * margin)


def _digest(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def _meta(trade: dict) -> dict:
    return result_object(trade.get("signal_data")) or {}


def _account() -> tuple[bool, str | None]:
    from forven import live_netting

    try:
        network = live_netting._testnet()
        return network, live_netting._stop_account(network)
    except Exception:
        return True, None


def _book(conn: sqlite3.Connection, coin: str) -> list[dict]:
    return [dict(r) for r in conn.execute(
        """SELECT * FROM trades WHERE UPPER(asset)=? AND LOWER(COALESCE(execution_type, 'live')) LIKE 'live%'
           ORDER BY id""", (coin.upper(),),
    )]


def _overlap(trade: dict, book: list[dict], account: str) -> list[dict]:
    opened, closed = evidence_timestamp(trade["opened_at"]), evidence_timestamp(trade["closed_at"])
    if not opened or not closed or opened >= closed:
        return []
    others = []
    for row in book:
        start, end = evidence_timestamp(row["opened_at"]), evidence_timestamp(row["closed_at"])
        if (start and start - closed > _BUFFER) or (end and opened - end > _BUFFER):
            continue
        owner = _meta(row).get("netting_account")
        if not owner or owner == account:
            others.append(row)
    return others


def _stored(conn: sqlite3.Connection, sid: str) -> dict:
    row = conn.execute("SELECT value FROM kv WHERE key=?", (_KEY + sid,)).fetchone()
    return (result_object(row[0]) or {}) if row else {}


def _valid_receipt(receipt: object, snapshot: str) -> bool:
    if not isinstance(receipt, dict) or receipt.get("source") != snapshot:
        return False
    costs = receipt.get("costs")
    return (isinstance(costs, dict) and costs.get("ok") is True
            and all(_number(costs.get(k)) is not None for k in ("net_usd", "funding_usd", "fees_usd"))
            and receipt.get("checksum") == _digest([snapshot, costs]))


def attach(conn: sqlite3.Connection, sid: str, trades: list[dict]) -> None:
    """Annotate the in-memory decision sample. Include dependencies in the writer's hash."""
    shared = [(t, sd) for t in trades if (sd := _meta(t)).get("netting_account")]
    if not shared:
        return
    _, account = _account()
    if not account:
        return
    saved = _stored(conn, sid)
    books: dict[str, list[dict]] = {}
    for trade, sd in shared:
        if (sd.get("netting") is not True or sd.get("netting_account") != account
                or sd.get("netting_close_account") != account or any(sd.get(flag) for flag in UNRESOLVED_COST_FLAGS)
                or not sd.get("entry_exchange_order_id") or not sd.get("exit_exchange_order_id")):
            continue
        asset = trade["asset"]
        if not asset:
            continue
        if asset not in books:
            books[asset] = _book(conn, asset)
        rows = _overlap(trade, books[asset], account)
        if not any(row["id"] == trade["id"] for row in rows):
            continue
        # Retain the entire closed row being reviewed, including its original
        # fees. A peer's contribution is its account and execution history.
        source = _digest([account, [
            row if row["id"] == trade["id"] else exposure_evidence(row) for row in rows
        ]])
        trade["cost_source"] = source
        receipt = saved.get(str(trade["id"]))
        if _valid_receipt(receipt, source):
            trade["verified_costs"] = receipt["costs"]


def _history(fetch: Callable[[int, int], Any], start: int, end: int, limit: int) -> list[dict]:
    """Split saturated inclusive windows, never splice or assume a truncated page is complete."""
    pending, result = [(start, end)], []
    for _ in range(15):
        left, right = pending.pop()
        data = fetch(left, right)
        if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
            raise ValueError("Invalid response.")
        if len(data) >= limit:
            if left == right:
                raise ValueError("Ambiguous timestamp.")
            mid = (left + right) // 2
            pending.extend([(mid + 1, right), (left, mid)])
        else:
            result.extend(data)
        if not pending:
            return result
    raise ValueError("Incomplete history.")


def _read_account(network: bool, account: str, first: datetime, last: datetime) -> tuple[list[dict], list[dict]]:
    from forven.exchange import hyperliquid as hl

    # Derive the network and master wallet locally. The request body cannot
    # specify a destination, address, fill, funding value or API credential.
    info, wallet = hl._get_account_info_client(testnet=network)
    url = hl.constants.TESTNET_API_URL if network else hl.constants.MAINNET_API_URL
    if (str(info.base_url).rstrip("/") != url.rstrip("/")
            or hashlib.sha256(f"{network}:{wallet.strip().lower()}".encode()).hexdigest() != account):
        raise ValueError("Account changed.")
    start = int(first.timestamp() * 1000) - 120_000
    stop = int(last.timestamp() * 1000) + 120_000

    def funding(left: int, right: int) -> Any:
        if isinstance(info, hl._HyperliquidDirectInfoClient):
            return info._post({"type": "userFunding", "user": wallet, "startTime": left, "endTime": right})
        return info.user_funding_history(wallet, left, right)

    fills = _history(lambda a, b: info.user_fills_by_time(wallet, a, b), start, stop, 2000)
    return fills, _history(funding, start, stop, 500)


def _review_inputs(conn: sqlite3.Connection, sid: str, version: str) -> tuple[list[dict], str]:
    from forven import probation

    rec = conn.execute(
        """SELECT p.state, p.entered_at FROM strategy_probation p JOIN strategies s ON s.id=p.strategy_id
           WHERE p.strategy_id=? AND s.stage IN ('live_graduated','live','deployed')""", (sid,),
    ).fetchone()
    if not rec or rec["state"] not in ("active", "paused"):
        raise probation.ProbationError("Only an active or paused probation strategy can review costs.")
    trades, _, contract, periods, current = probation._live_inputs(sid, rec["entered_at"], conn=conn)
    if not version or current != version or not contract.get("result_id") or periods is None:
        raise probation.ProbationError("The review changed or its approval is missing. Refresh the strategy.")
    pending = [t for t in trades if t.get("cost_source") and "verified_costs" not in t]
    if not pending:
        raise probation.ProbationError("No unverified, account-matched netted orders are available.")
    return pending, rec["entered_at"]


def review(sid: str, version: str) -> dict:
    """Check a strategy's closed positions. No venue call is made under a database lock."""
    from forven import db, probation
    from forven.netted_costs import reconcile

    network, account = _account()
    if not account:
        raise probation.ProbationError("The netting account could not be verified.")
    with db.kv_read_scope() as conn:
        conn.execute("BEGIN")
        trades, entry = _review_inputs(conn, sid, version)
        books = {coin: _book(conn, coin) for coin in {t["asset"] for t in trades}}
    first = min(evidence_timestamp(t["opened_at"]) for t in trades)
    last = max(evidence_timestamp(t["closed_at"]) for t in trades)
    if last > datetime.now(timezone.utc) or any(_meta(t).get("netting_account") != account for t in trades):
        raise probation.ProbationError("Check trade times and the netting account.")
    try:
        fills, funding = _read_account(network, account, first, last)
    except Exception:
        raise probation.ProbationError("Could not verify the account history. No costs were changed.") from None
    verified, held = {}, []
    for trade in trades:
        book = _overlap(trade, books[trade["asset"]], account)
        costs = reconcile(trade, book, fills, funding)
        if costs["ok"] is not True:
            held.append(costs["reason"])
            continue
        source = trade["cost_source"]
        verified[str(trade["id"])] = {
            "source": source, "costs": costs, "checksum": _digest([source, costs]),
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
    if verified:
        with db.kv_write_scope() as conn:
            _, current_entry = _review_inputs(conn, sid, version)
            if current_entry != entry or _account() != (network, account):
                raise probation.ProbationError("The probation period or netting account changed. Refresh the review.")
            db.kv_set(_KEY + sid, {**_stored(conn, sid), **verified})
    return {**probation.status(sid), "cost_review": {"verified": len(verified), "held": held}}
