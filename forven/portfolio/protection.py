"""Read-only evidence for filled positions. Never cancel, close, or rewrite a fill."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from forven.portfolio.sizing import ZERO, decimal, perp_price_tick, positive


def reduces_only(order: object) -> bool:
    """Require positive proof for the whole order tree before ignoring or cancelling it."""
    remaining = [order]
    seen: set[int] = set()
    while remaining:
        current = remaining.pop()
        if not isinstance(current, dict) or id(current) in seen:
            return False
        seen.add(id(current))
        flags = [
            current[key] for key in ("reduceOnly", "reduce_only") if key in current
        ]
        children = current.get("children", [])
        if (
            not flags
            or any(flag is not True for flag in flags)
            or not isinstance(children, list)
        ):
            return False
        remaining.extend(children)
    return True


def working_order_issue(orders: object) -> dict[str, str] | None:
    """IOC entries must not rest, even on an otherwise flat account."""
    if isinstance(orders, list) and all(reduces_only(order) for order in orders):
        return None
    return {
        "type": "working_order_unverified",
        "details": "A working order could add exposure. Review all orders on the original wallet and reconcile again.",
    }


FILL_ALERTS = frozenset(
    {
        "submission_unmatched",
        "fill_exceeds_order",
        "fill_outside_limit",
        "valuation_exceeded",
        "stop_risk_exceeded",
        "fill_beyond_stop",
    }
)


def is_main(row: Mapping[str, Any]) -> bool:
    return str(row.get("book") or "").strip().lower() in {"", "main"}


def stop_price(sd: Mapping[str, Any]) -> object:
    """Use the same effective price as the mark watcher on shared books."""
    if (
        sd.get("netting")
        and sd.get("kernel_managed")
        and not sd.get("late_entry")
        and str(sd.get("stop_loss_source") or "").strip().lower() != "manual"
        and sd.get("effective_stop_price") is not None
    ):
        return sd["effective_stop_price"]
    return (
        sd.get("stop_loss_price")
        if sd.get("stop_loss_price") is not None
        else sd.get("stop_loss")
    )


def pending_charge(row: Mapping[str, Any]) -> tuple[Decimal, Decimal]:
    """Keep worst-case authorization, increasing the charge for an inconsistent larger report.

    A smaller report does not release the unconfirmed balance. A better price
    on a short still increases gross and margin when above the valuation bound.
    """
    sign = 1 if row["direction"] == "long" else -1
    worst = positive(row["claimed_worst"])
    upper = positive(row["claimed_upper"])
    stop = positive(row["claimed_stop"])
    qty = positive(row["claimed_units"])
    if row.get("reported_units") is not None:
        qty = max(qty, positive(row["reported_units"]))
    if row.get("reported_price") is not None:
        price = positive(row["reported_price"])
        if sign * (price - worst) > 0:
            worst = price
        upper = max(upper, price)
    loss = max(positive(row["claimed_risk"]), qty * sign * (worst - stop))
    return loss, qty * upper


def fill_issue(row: Mapping[str, Any], sd: Mapping[str, Any]) -> str | None:
    """Check a broker fact against the exact accepted order, including after a scale out."""
    if row.get("reported_units") is not None and row.get("submitted_units") is not None:
        try:
            if positive(row["reported_units"]) > positive(row["submitted_units"]):
                return "fill_exceeds_order"
        except ValueError:
            return "submission_unmatched"
    if row.get("claimed_units") is not None and row.get("reported_price") is not None:
        try:
            sign = 1 if row["direction"] == "long" else -1
            reported = positive(row["reported_price"])
            if sign * (reported - positive(row["submitted_limit"])) > 0:
                return "fill_outside_limit"
            if reported > positive(row["claimed_upper"]):
                return "valuation_exceeded"
            if sign * (reported - positive(row["claimed_stop"])) <= 0:
                return "fill_beyond_stop"
        except (ValueError, KeyError):
            return "submission_unmatched"
    if row.get("fill_entry_price") is None:
        return None
    strict = row.get("claimed_units") is not None
    if strict:
        try:
            if (
                row.get("submitted_side") != row.get("direction")
                or row.get("submitted_asset") != row.get("asset")
                or not row.get("leverage_confirmed_ms")
                or row.get("refused_ms") is not None
            ):
                return "submission_unmatched"
            sign = 1 if row["direction"] == "long" else -1
            price = positive(row["fill_entry_price"])
            qty = positive(row["size"])
            stop = positive(row["claimed_stop"])
            units = positive(row["submitted_units"])
            limit = positive(row["submitted_limit"])
            if (
                units > positive(row["claimed_units"])
                or sign * (limit - positive(row["claimed_worst"])) > 0
                or stop != positive(row["submitted_stop"])
            ):
                return "submission_unmatched"
            fills = {
                positive(sd[k])
                for k in ("sizing_filled_units", "filled_size")
                if sd.get(k) is not None
            }
            if qty > units or any(v > units for v in fills):
                return "fill_exceeds_order"
            if row.get("acknowledged_ms") is not None:
                fills.add(positive(row["reported_units"]))
                if price != positive(row["reported_price"]) or (
                    sd.get("entry_exchange_order_id") is not None
                    and str(sd["entry_exchange_order_id"])
                    != row.get("confirmed_order_id")
                ):
                    return "submission_unmatched"
            if "shared_order" in row and row["shared_order"] != int(
                bool(sd.get("netting"))
            ):
                return "submission_unmatched"
            if len(fills) > 1 or any(v < qty for v in fills):
                return "submission_unmatched"
            if sign * (price - limit) > 0:
                return "fill_outside_limit"
            if price > positive(row["claimed_upper"]):
                return "valuation_exceeded"
            if sign * (price - stop) <= 0:
                return "fill_beyond_stop"
            current_stop = positive(stop_price(sd))
            risk_limit = positive(row["claimed_risk"])
            if (
                row.get("edit_ms")
                and qty <= positive(row["edit_units"])
                and price == positive(row["edit_entry"])
                and sign * (current_stop - positive(row["edit_stop"])) >= 0
            ):
                risk_limit = max(risk_limit, positive(row["edit_risk"]))
            if sign * (price - current_stop) * qty > risk_limit:
                return "stop_risk_exceeded"
        except (ValueError, KeyError, TypeError):
            return "submission_unmatched"
    if (
        sd.get("manual_pause")
        or sd.get("protective_stop_unarmed")
        or sd.get("stop_loss_replace_failed")
    ):
        return "protection_unknown"
    if sd.get("protective_cancel_pending_order_ids"):
        return "protection_unknown"
    if sd.get("netting"):
        if not is_main(row):
            return "position_mismatch"
    elif strict or sd.get("exchange_stop_requested"):
        oid = sd.get("exchange_stop_order_id")
        if type(oid) not in (str, int) or str(oid).strip().lower() in {
            "",
            "0",
            "none",
            "null",
        }:
            return "protection_unknown"
    return None


def stop_book(rows: Sequence[Mapping[str, Any]]) -> str:
    """Stable identity shared by stop placement, reconciliation and admission."""
    legs = sorted((r["trade_id"], r["opened_at"], r["side"], r["size"]) for r in rows)
    return hashlib.sha256(json.dumps(legs, separators=(",", ":")).encode()).hexdigest()


def verified_stop_tick(requested: object, trigger: object, size_decimals: object) -> Decimal:
    """Only quantize the request. Never round a reported trigger into agreement."""
    if type(size_decimals) is not int or not 0 <= size_decimals <= 6:
        raise ValueError("precision_unknown")
    expected = perp_price_tick(float(positive(requested)), size_decimals)
    if positive(trigger) != expected:
        raise ValueError("trigger_mismatch")
    return expected


def shared_stops(
    conn: sqlite3.Connection,
    rows: Sequence[Mapping[str, Any]],
    *,
    sweep: Mapping[str, Any],
    network: str | None,
    fresh: bool,
    carry: Mapping[str, Any],
    expected_account: str | None = None,
) -> tuple[dict[str, Decimal], dict[str, str]]:
    """Require independent, matching position and resting-order evidence.

    A placement response alone never proves a stop is still resting. Preserve
    every mismatch until the next full sweep. A direction book never offsets
    a position owned by the master account.
    """
    from forven.trade_payload import parse_trade_signal_data

    main: dict[str, list[dict[str, Any]]] = defaultdict(list)
    shared = False
    accounts: set[str] = set()
    for row in rows:
        if not is_main(row) or not row.get("fill_entry_price"):
            continue
        sd = parse_trade_signal_data(row["signal_data"])
        if sd.get("netting"):
            shared = True
            accounts.add(str(sd.get("netting_account") or ""))
        coin = str(row["asset"]).strip().upper().split("/", 1)[0]
        main[coin].append(
            {
                "trade_id": row["id"],
                "opened_at": row["opened_at"],
                "side": 1 if row["direction"] == "long" else -1,
                "size": float(positive(row["size"])),
            }
        )
    if not shared:
        return {}, {}
    if sweep.get("read_failed"):
        return {}, dict.fromkeys(main, "netting_read_failed")
    held = sweep.get("positions")
    observed = sweep.get("resting_stops")
    wallet = sweep.get("account")
    problems: dict[str, str] = {}
    verified: dict[str, Decimal] = {}
    if not isinstance(held, dict) or not fresh:
        return {}, dict.fromkeys(main, "reconciliation_stale")
    if (
        network not in {"testnet", "mainnet"}
        or sweep.get("network") != network
        or not isinstance(wallet, str)
        or not wallet
        or accounts != {wallet}
        or (expected_account is not None and wallet != expected_account)
    ):
        return {}, dict.fromkeys(main, "netting_scope_unknown")
    tracked = {}
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='live_netting_stops'"
    ).fetchone():
        cursor = conn.execute(
            "SELECT coin,oid,placed_at,direction,size,price,error FROM live_netting_stops"
        )
        cursor.row_factory = sqlite3.Row
        tracked = {r["coin"]: dict(r) for r in cursor}
    for coin in sorted(set(main) | set(held) | set(carry)):
        legs = main.get(coin, [])
        expected = sum((r["side"] * positive(r["size"]) for r in legs), ZERO) + decimal(
            carry.get(coin, 0)
        )
        position = decimal(held.get(coin, 0))
        # Allow conversion noise, never an entire lot.
        tolerance = Decimal("1e-12") * max(Decimal(1), abs(expected))
        if abs(expected - position) > tolerance:
            problems[coin] = "position_mismatch"
            continue
        if not position:
            if tracked.get(coin, {}).get("oid"):
                problems[coin] = "protection_unknown"
            continue
        stop = tracked.get(coin)
        raw = conn.execute(
            "SELECT value FROM kv WHERE key=?", (f"forven:live_netting:stop:{coin}",)
        ).fetchone()
        try:
            receipt = json.loads(raw[0]) if raw else None
            if (
                not stop
                or not stop["oid"]
                or not stop["placed_at"]
                or stop["error"]
                or not isinstance(observed, dict)
                or observed.get(coin) != stop["oid"]
                or stop["direction"] != ("long" if position > 0 else "short")
                or abs(positive(stop["size"]) - abs(position)) > tolerance
                or not isinstance(receipt, dict)
                or receipt.get("testnet") is not (network == "testnet")
                or receipt.get("account") != wallet
                or receipt.get("book") != stop_book(legs)
                or any(
                    receipt.get(k) != stop[k]
                    for k in ("coin", "oid", "placed_at", "direction", "size", "price")
                )
            ):
                problems[coin] = "protection_unknown"
                continue
            if network == "mainnet":
                # The persisted placement request is deliberately unrounded.
                # Recheck the evidence without issuing a network request from a
                # database transaction. A pre-upgrade sweep needs refreshing.
                ticks = sweep.get("resting_stop_ticks")
                tick = ticks.get(coin) if isinstance(ticks, dict) else None
                if not isinstance(tick, dict) or tick.get("oid") != stop["oid"]:
                    problems[coin] = "protection_unknown"
                    continue
                verified[coin] = verified_stop_tick(
                    stop["price"], tick.get("price"), tick.get("size_decimals")
                )
            else:
                verified[coin] = positive(stop["price"])
        except (ValueError, TypeError):
            problems[coin] = "protection_unknown"
    return verified, problems
