"""Durable ownership of a trade close spanning a resting order and/or an IOC.

The marker lives on the OPEN trade and is committed before either signed post.
Time alone never releases it. The normal trade finalizer owns a full fill, while
a confirmed rejection or partial fill may release only its own unchanged claim.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from forven.portfolio.sizing import decimal, positive

KEY = "pending_maker_close"


def netting_account_tag(address: str, testnet: bool) -> str:
    """Use the same network and wallet identity as the original shared stop."""
    master = str(address or "").strip().lower()
    return hashlib.sha256(f"{testnet}:{master}".encode()).hexdigest() if master else ""


def emergency_pending(data: dict[str, Any]) -> bool:
    """The account-wide flatten supersedes an ordinary close on this lot."""
    return (data.get("pending_close_reason") == "kill_switch"
            or data.get("pending_close_price_source") == "kill_switch_close")


def require_recorded_route(
    data: dict, account: str, *, testnet: bool, book: str | None,
    scope_lookup: Callable[[bool], str | None] | None,
) -> None:
    """Retain the wallet proved by an earlier close, including after a partial fill."""
    plan = data.get("pool_open_corr_sizing", {})
    network = "testnet" if testnet else "mainnet"
    if (not isinstance(plan, dict) or any(value not in (None, network) for value in (
            data.get("portfolio_network"), data.get("recovery_network"), plan.get("network"),
    ))):
        raise ValueError("close_entry_network_changed")
    if plan.get("book", book or "main") != (book or "main"):
        raise ValueError("close_entry_book_changed")
    if "wallet" in plan:
        from forven.portfolio.book import scope_view

        if scope_lookup is not None:
            scope = scope_lookup(testnet)
            expected = scope_view(network, scope)["wallet"] if scope else None
        else:
            # A receipt can settle after a route change. Compare with the
            # original durable claim, never substitute the new active wallet.
            pending = data.get(KEY)
            expected = pending.get("pool_wallet") if isinstance(pending, dict) else None
        if not expected or plan["wallet"] != expected:
            raise ValueError("close_entry_wallet_changed")
    for key in ("last_maker_close", KEY):
        if key in data:
            proof = data[key]
            if (not account or not isinstance(proof, dict) or proof.get("network") != network
                    or proof.get("account") != account):
                raise ValueError("close_receipt_owner_changed")


def require_entry_owner(
    conn: sqlite3.Connection, trade_id: str, account: str, *, testnet: bool = False,
    scope_lookup: Callable[[bool], str | None] | None = None,
) -> None:
    """A strict lot belongs to its recorded route, even before the first exit.

    Older trades lack these records. A partial strict record is not legacy
    evidence. A lost entry acknowledgement still allows a verified reduction.
    """
    row = conn.execute(
        """SELECT t.signal_data, t.book, p.trade_id AS preflight, c.trade_id AS context, s.trade_id AS submission,
                  c.account_tag AS owner, s.account_tag AS submitted_owner,
                  c.book IS t.book AND c.asset=t.asset AND c.side=t.direction
                      AND c.strategy_id=COALESCE(NULLIF(t.strategy_id,''),t.strategy) AS same_lot,
                  s.asset=t.asset AND s.side=t.direction AS same_order
           FROM trades t
           LEFT JOIN portfolio_strict_preflights p ON p.trade_id=t.id
           LEFT JOIN portfolio_strict_context c ON c.trade_id=t.id
           LEFT JOIN portfolio_strict_submissions s ON s.trade_id=t.id
           WHERE t.id=?""", (trade_id,),
    ).fetchone()
    if row is None:
        raise ValueError("close_lot_missing")
    data = json.loads(row["signal_data"] or "{}")
    if not isinstance(data, dict):
        raise ValueError("invalid_close_state")
    require_recorded_route(data, account, testnet=testnet, book=row["book"], scope_lookup=scope_lookup)
    if not (row["preflight"] or row["context"] or row["submission"]):
        return
    if (testnet or not account or not row["preflight"] or not row["same_lot"] or row["owner"] != account
            or (row["submission"] and (row["submitted_owner"] != account or not row["same_order"]))):
        raise ValueError("close_entry_owner_changed")


def _read(conn: sqlite3.Connection, trade_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    if not conn.in_transaction:
        raise ValueError("close_transaction_required")
    row = conn.execute(
        """SELECT id, strategy, strategy_id, source, opened_at, entry_price, asset, direction,
                  size, signal_data, fill_entry_price, leverage, book FROM trades
           WHERE id=? AND status='OPEN' AND execution_type='live'""",
        (trade_id,),
    ).fetchone()
    if row is None:
        raise ValueError("close_lot_missing")
    data = json.loads(row["signal_data"] or "{}")
    if not isinstance(data, dict):
        raise ValueError("invalid_close_state")
    return dict(row), data


def lot_identity(row: dict[str, Any]) -> str:
    """Bind stable ownership fields separately from mutable exit telemetry."""
    from forven.portfolio.models import identity

    return identity(*(row[key] for key in (
        "id", "strategy", "strategy_id", "source", "opened_at", "entry_price", "leverage",
    )))


def reserve(
    conn: sqlite3.Connection, trade_id: str, *, account: str, asset: str,
    buy: bool, units: float, requested: float, client_id: str, phase: str = "maker",
    reduce_only: bool = True, netting_account: str | None = None, limit_price: float | None = None,
    testnet: bool = False,
    scope_lookup: Callable[[bool], str | None] | None = None,
) -> dict[str, Any]:
    """Direct IOC reductions and maker orders compete for the same open lot.

    An uncertain entry still permits an immediate reduce-only exit. An
    uncertain *exit* cannot be submitted again, even by another process.
    """
    row, data = _read(conn, trade_id)
    require_entry_owner(conn, trade_id, account, testnet=testnet, scope_lookup=scope_lookup)
    if (not account or not client_id or row["asset"] != asset or row["direction"] != ("short" if buy else "long")
            or positive(requested) != positive(row["size"]) or positive(units) > positive(requested)
            or KEY in data or data.get("pending_close_reconcile") or emergency_pending(data)
            or (data.get("netting_account") and data["netting_account"] != netting_account)
            or phase not in {"maker", "ioc"} or (testnet and phase != "ioc")
            or (phase == "maker" and data.get("pending_open_reconcile"))
            or (not reduce_only and (
                phase != "ioc" or row["book"] not in ("", None, "main") or not row["fill_entry_price"]
                or data.get("pending_open_reconcile") or data.get("fill_persistence_failed")
            ))):
        raise ValueError("close_lot_changed_or_pending")
    claim = {
        "network": "testnet" if testnet else "mainnet", "account": account,
        "asset": asset, "buy": buy, "lot": row["size"], "lot_identity": lot_identity(row),
        "book": row["book"], "entry": row["fill_entry_price"],
        "phase": phase, "client_id": client_id, "units": units, "prior_filled": 0.0,
    }
    if limit_price is not None:
        claim["limit_price"] = float(positive(limit_price))
    # A verified netting exit can cross zero. All earlier claims describe
    # ordinary reduce-only orders, including the IOC after a maker fill.
    if not reduce_only:
        claim["reduce_only"] = False
    if data.get("netting_account"):
        claim["netting_account"] = data["netting_account"]
    if wallet := data.get("pool_open_corr_sizing", {}).get("wallet"):
        claim["pool_wallet"] = wallet
    data[KEY] = claim
    data.update(pending_close_reconcile=True, pending_close_reconcile_at=datetime.now(timezone.utc).isoformat())
    conn.execute("UPDATE trades SET signal_data=? WHERE id=?", (json.dumps(data), trade_id))
    return claim


def update(
    conn: sqlite3.Connection, trade_id: str, previous: dict[str, Any], *,
    scope_lookup: Callable[[bool], str | None] | None = None, **changes: Any,
) -> dict[str, Any]:
    """Compare with the exact request. A stale worker cannot release or advance a newer one."""
    row, data = _read(conn, trade_id)
    require_entry_owner(
        conn, trade_id, previous.get("account", ""),
        testnet=previous.get("network") == "testnet", scope_lookup=scope_lookup,
    )
    if (not data.get("pending_close_reconcile") or emergency_pending(data)
            or previous.get("pool_wallet") != data.get("pool_open_corr_sizing", {}).get("wallet")
            or not previous or data.get(KEY) != previous
            or ("lot_identity" in previous and previous["lot_identity"] != lot_identity(row))
            or (data.get("netting_account") or None) != previous.get("netting_account")
            or row["size"] != previous["lot"] or row["asset"] != previous["asset"]
            or row["book"] != previous["book"] or row["fill_entry_price"] != previous["entry"]
            or row["direction"] != ("short" if previous["buy"] else "long")):
        raise ValueError("close_claim_changed")
    current = {**previous, **changes}
    if changes:
        data[KEY] = current
        conn.execute("UPDATE trades SET signal_data=? WHERE id=?", (json.dumps(data), trade_id))
    return current


def _fee_usd(row: dict) -> float | None:
    """Keep rebates, zero and missing fees distinct. Unsupported tokens have no USD value here."""
    try:
        return float(decimal(row.get("fee"))) if row.get("feeToken") == "USDC" else None
    except ValueError:
        return None


@dataclass(frozen=True)
class Confirmation:
    """A matched maker leg and/or its IOC. Keep order evidence even when fees are incomplete."""

    legs: tuple[dict, ...] = ()

    @property
    def amount(self) -> float:
        return float(sum(positive(leg["units"]) for leg in self.legs))

    @property
    def price(self) -> float | None:
        if not self.legs:
            return None
        value = sum(positive(leg["units"]) * positive(leg["price"]) for leg in self.legs)
        return float(value / positive(self.amount))

    def metadata(self) -> dict:
        meta: dict = {"maker_close_legs": list(self.legs)}
        if self.legs and all(leg["fee_usd"] is not None for leg in self.legs):
            meta["exit_fee_usd"] = float(sum(decimal(leg["fee_usd"]) for leg in self.legs))
        return meta


def manual_fill(result: dict) -> Confirmation | None:
    """Only a direct IOC can settle through the manual reduction writer."""
    client_id = result.get("maker_close_client_id")
    if not client_id:
        return None
    receipt = Confirmation(tuple(result["maker_close_legs"]))
    if (len(receipt.legs) != 1 or receipt.legs[0]["phase"] != "ioc"
            or receipt.legs[0]["client_id"] != client_id or receipt.amount != result.get("filled_size")
            or receipt.price != result.get("exit_price")):
        raise ValueError("manual_close_receipt_changed")
    return receipt


def _leg(claim: dict, oid: int | None, units: object, price: object, fee: float | None) -> Confirmation:
    if oid is not None and (type(oid) is not int or oid <= 0):
        raise ValueError("invalid_close_order")
    if positive(units) > positive(claim["units"]):
        raise ValueError("oversized_close_fill")
    if not _within_limit(claim, price):
        raise ValueError("close_outside_limit")
    return Confirmation(({
        "client_id": claim["client_id"], "oid": oid, "phase": claim["phase"],
        "units": float(positive(units)), "price": float(positive(price)), "fee_usd": fee,
    },))


def _within_limit(claim: dict, price: object) -> bool:
    # Older claims predate persistence of the signed price.
    if "limit_price" not in claim:
        return True
    limit = positive(claim["limit_price"])
    return positive(price) <= limit if claim["buy"] else positive(price) >= limit


def matches_request(row: dict, claim: dict) -> bool:
    """Every optional venue echo must agree with the original signed leg."""
    from forven.exchange.entry_guard import account_tag

    if (row.get("cloid") not in (None, claim["client_id"])
            or ("coin" in row and row["coin"] != claim["asset"])
            or ("side" in row and row["side"] != ("B" if claim["buy"] else "A"))
            or ("reduceOnly" in row and row["reduceOnly"] is not claim.get("reduce_only", True))
            or ("tif" in row and row["tif"] != ("Alo" if claim["phase"] == "maker" else "Ioc"))
            or any(key in row and account_tag(row[key]) != claim.get("account")
                   for key in ("user", "account", "address"))):
        return False
    try:
        if "origSz" in row and positive(row["origSz"]) != positive(claim["units"]):
            return False
        if "limitPx" in row:
            limit = positive(row["limitPx"])
            if "limit_price" in claim and limit != positive(claim["limit_price"]):
                return False
            if row.get("avgPx") is not None and not _within_limit({**claim, "limit_price": limit}, row["avgPx"]):
                return False
        return True
    except (TypeError, ValueError, ArithmeticError):
        return False


def acknowledged_fill(status: dict | None, claim: dict) -> Confirmation | None:
    """A raw fill must state the executed size and price. Never substitute requested values."""
    row = status.get("filled") if status else None
    if not isinstance(row, dict) or not matches_request(row, claim):
        return None
    if row.get("oid") is None and (not claim.get("client_id") or row.get("cloid") != claim["client_id"]):
        return None
    try:
        return _leg(claim, row.get("oid"), row["totalSz"], row["avgPx"], _fee_usd(row))
    except (KeyError, ValueError):
        return None


def verified_ioc(
    result: object, *, asset: str, buy: bool, units: float, reduce_only: bool,
    client_id: str | None, limit: float, address: str,
) -> bool:
    """Validate a single account-level IOC against the exact request.

    A successful transport response can still refer to a different instrument,
    account, order or side. Optional echoes must agree with the signed order.
    """
    from forven.exchange.entry_guard import account_tag

    claim = {
        "asset": asset, "buy": buy, "units": units, "reduce_only": reduce_only,
        "phase": "ioc", "client_id": client_id,
        "limit_price": limit, "account": account_tag(address),
    }
    status = single_status(result, claim)
    fill = acknowledged_fill(status, claim)
    return bool(fill and fill.legs[0]["oid"])


def combine(claim: dict, current: Confirmation) -> Confirmation:
    prior = Confirmation(tuple(claim.get("prior_legs", [])))
    if (prior.amount != claim["prior_filled"] or prior.price != claim.get("prior_price")
            or (prior.legs and (len(prior.legs) != 1 or claim["phase"] != "ioc"
                                or prior.legs[0]["phase"] != "maker"))
            or (current.legs and (len(current.legs) != 1 or current.legs[0]["client_id"] != claim["client_id"]
                                  or current.legs[0]["phase"] != claim["phase"]))
            or decimal(current.amount) > positive(claim["units"])
            or (current.legs and not _within_limit(claim, current.price))):
        raise ValueError("invalid_close_legs")
    combined = Confirmation(prior.legs + current.legs)
    oids = [leg["oid"] for leg in combined.legs if leg["oid"] is not None]
    if len(set(oids)) != len(oids) or decimal(combined.amount) > positive(claim["lot"]):
        raise ValueError("conflicting_close_legs")
    return combined


def validate_fill(
    conn: sqlite3.Connection, trade_id: str, claim: dict[str, Any], fill: Confirmation,
) -> None:
    """A late response may never change a closed lot or another order's accounting."""
    update(conn, trade_id, claim)
    prior = len(claim.get("prior_legs", []))
    if combine(claim, Confirmation(fill.legs[prior:])) != fill:
        raise ValueError("changed_close_receipt")


def release(
    conn: sqlite3.Connection, trade_id: str, claim: dict[str, Any], *,
    fill: Confirmation, child_id: str | None = None, manual_request: float | None = None,
) -> None:
    """Settle a terminal no-fill or a partial. Book the slice and its residual in one transaction."""
    validate_fill(conn, trade_id, claim, fill)
    row, data = _read(conn, trade_id)
    amount, lot = decimal(fill.amount), positive(row["size"])
    if amount >= lot:
        raise ValueError("invalid_close_remainder")
    remaining = float(lot - amount)
    data["last_maker_close"] = {**data.pop(KEY), "filled": fill.amount, **fill.metadata()}
    data.pop("pending_close_reconcile", None)
    data.pop("pending_close_reconcile_at", None)
    if amount:
        if not child_id:
            raise ValueError("missing_reduction_id")
        closed = datetime.now(timezone.utc).isoformat()
        entry = positive(row["fill_entry_price"])
        move = (positive(fill.price) - entry) * (-1 if claim["buy"] else 1)
        gross = float(move * amount)
        relative = float(move / entry * positive(row["leverage"])) if row["leverage"] is not None else None
        # A partial has no standalone funding receipt. Preserve the measured
        # cash flows and exclude it from measured net until costs are resolved.
        child = {
            "close_reason": "maker_partial_close", "close_price_source": "maker_close_receipt",
            "partial_of": trade_id, "partial_close": True, "funding_complete": False,
            **fill.metadata(),
        }
        if manual_request is not None:
            child.update(source="manual", close_reason="manual_partial_close",
                         close_price_source="manual_live_close", manually_closed_at=closed)
        if data.get("entry_fee_usd") is not None:
            fee = decimal(data["entry_fee_usd"])
            child["entry_fee_usd"] = float(fee * amount / lot)
            data["entry_fee_usd"] = float(fee - decimal(child["entry_fee_usd"]))
        conn.execute(
            """INSERT INTO trades
               (id,strategy,strategy_id,strategy_name,asset,symbol,direction,entry_price,signal_entry_price,
                fill_entry_price,exit_price,fill_exit_price,size,risk_pct,leverage,pnl,pnl_usd,pnl_pct,
                status,execution_type,source,signal_data,opened_at,closed_at,book,timeframe,regime)
               SELECT ?,strategy,strategy_id,strategy_name,asset,symbol,direction,entry_price,signal_entry_price,
                      fill_entry_price,?,?,?,risk_pct,leverage,?,?,?,
                      'CLOSED',execution_type,COALESCE(?, source),?,opened_at,?,book,timeframe,regime
               FROM trades WHERE id=? AND status='OPEN'""",
            (child_id, fill.price, fill.price, fill.amount, gross, gross, relative, child.get("source"),
             json.dumps(child), closed, trade_id),
        )
        data.setdefault("partial_closes", []).append({
            "child_id": child_id, "qty": fill.amount, "requested_qty": manual_request or row["size"],
            "exit_price": fill.price, "pnl_usd": gross, "at": closed,
        })
        data.update(partial_close=True, partial_close_filled=fill.amount, partial_close_residual=remaining,
                    partial_close_at=closed)
    conn.execute("UPDATE trades SET signal_data=?, size=? WHERE id=?", (json.dumps(data), remaining, trade_id))


def _order_ids_agree(detail: dict, *wrappers: dict) -> bool:
    """The outer order references consumed by ledger writers must describe this same leg."""
    oid = detail.get("oid")
    for part in (detail, *wrappers):
        ids = part.get("order_ids", {})
        if not isinstance(ids, dict):
            return False
        references = [part.get(k) for k in ("oid", "orderId", "order_id", "entry_order_id", "exit_order_id")]
        references.extend((ids.get("entry"), ids.get("exit")))
        if any(value is not None and (oid is None or str(value) != str(oid)) for value in references):
            return False
    return True


def single_status(response: object, claim: dict | None = None) -> dict[str, Any] | None:
    """A definitive rejection and a missing acknowledgement are different outcomes."""
    if not isinstance(response, dict) or response.get("status") != "ok" or response.get("error"):
        return None
    raw = response.get("response")
    data = raw.get("data") if isinstance(raw, dict) else None
    statuses = data.get("statuses") if isinstance(data, dict) else None
    if not isinstance(statuses, list) or len(statuses) != 1 or not isinstance(statuses[0], dict):
        return None
    if claim and not all(matches_request(part, claim) for part in (response, raw, data)):
        return None
    status = statuses[0]
    if len(status) != 1:
        return None
    detail = status.get("filled", status.get("resting", {}))
    if not isinstance(detail, dict) or not _order_ids_agree(detail, response, raw, data):
        return None
    return status


def rejected(status: dict[str, Any] | None) -> bool:
    return bool(status and isinstance(status.get("error"), str) and status["error"].strip())


def terminal_fill(
    response: object, claim: dict[str, Any], *, fills: Callable[[], list[dict]],
) -> Confirmation | None:
    """Prove the order, side, original and remaining lot. Ignore an unknown or still-open order."""
    if not isinstance(response, dict) or response.get("status") != "order":
        return None
    wrapper = response.get("order")
    if not isinstance(wrapper, dict) or wrapper.get("status") not in ("filled", "canceled", "rejected"):
        return None
    row = wrapper.get("order")
    if (not isinstance(row, dict) or not _order_ids_agree(row, response, wrapper)
            or not all(matches_request(part, claim) for part in (response, wrapper, row))):
        return None
    oid = row.get("oid")
    if (type(oid) is not int or oid <= 0 or row.get("coin") != claim["asset"]
            or row.get("side") != ("B" if claim["buy"] else "A")
            or not isinstance(row.get("reduceOnly"), bool)
            or row.get("reduceOnly") is not claim.get("reduce_only", True)
            or (claim.get("oid") is not None and oid != claim["oid"])
            or (not claim.get("oid") and row.get("cloid") != claim["client_id"])
            or row.get("cloid") not in (None, claim["client_id"])):
        return None
    try:
        original, remaining = positive(row["origSz"]), decimal(row["sz"])
        if (original != positive(claim["units"]) or not 0 <= remaining <= original
                or (wrapper["status"] == "filled" and remaining != 0)
                or (wrapper["status"] == "rejected" and remaining != original)):
            return None
        amount = original - remaining
        if not amount:
            return Confirmation()
        if row.get("avgPx") is not None:
            return _leg(claim, oid, amount, row["avgPx"], _fee_usd(row))
        # A resting limit price is not a fill receipt. Correlate the exact
        # order's fills and require every execution to have a distinct ID.
        rows = [f for f in fills() if isinstance(f, dict) and f.get("oid") == oid]
        if (any(not matches_request(f, claim) or not _within_limit(claim, f["px"])
                or f.get("coin") != row["coin"] or f.get("side") != row["side"]
                or type(f.get("oid")) is not int or type(f.get("tid")) is not int for f in rows)
                or len({f["tid"] for f in rows}) != len(rows)
                or sum(positive(f["sz"]) for f in rows) != amount):
            return None
        price = sum(positive(f["px"]) * positive(f["sz"]) for f in rows) / amount
        fees = [_fee_usd(f) for f in rows]
        fee = float(sum(decimal(f) for f in fees)) if None not in fees else None
        return _leg(claim, oid, amount, price, fee)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None
