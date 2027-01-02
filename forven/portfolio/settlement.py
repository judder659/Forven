"""Process authoritative simulation receipts, including late fills after a restart.

Order state and open trade state have different lifetimes. Cancelling a partially
filled order ends its unfilled obligation. It never closes the confirmed trade.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from typing import Literal

from forven.portfolio import ledger
from forven.portfolio.execution import Fill
from forven.portfolio.models import (
    Amount,
    Frozen,
    Key,
    Millis,
    Number,
    Positive,
    identity,
)
from forven.portfolio.reservations import (
    TERMINAL,
    UNCERTAIN,
    UNSENT,
    Conflict,
    Fence,
    _get,
    _log,
    _save,
    authorize,
    bump,
    writer,
)
from forven.portfolio.sizing import ZERO, decimal, fmt, positive


class Reference(Frozen):
    client_id: Key
    venue_id: Key


class Terminal(Frozen):
    """An affirmative order status plus a separate snapshot of the coin."""

    order: Reference
    status: Literal["filled", "cancelled", "refused"]
    cumulative_units: Amount
    signed_position: Number
    at_ms: Millis
    received_ms: Millis


class Protection(Frozen):
    protection_id: Key
    trade_id: Key
    units: Positive
    stop: Positive
    at_ms: Millis


@contextmanager
def _incoming(
    fence: Fence,
    intent_id: str,
    now: int,
    ref: Reference | None = None,
) -> Iterator[tuple[sqlite3.Connection, dict]]:
    """Persist an incident even when a contradictory receipt must be rolled back."""
    error = None
    with writer() as conn:
        state = authorize(conn, fence, additions=False)
        claim = _get(conn, state["scope"], intent_id)
        conn.execute("SAVEPOINT incoming")
        try:
            if (
                claim["sent_ms"] is None
                or not claim["trade_id"]
                or now < claim["sent_ms"]
            ):
                raise Conflict("no_matching_send")
            if ref and (
                claim["client_id"] != ref.client_id
                or claim["venue_id"] not in (None, ref.venue_id)
            ):
                raise Conflict("order_mismatch")
            if (
                ref
                and conn.execute(
                    "SELECT 1 FROM portfolio_reservations WHERE scope=? AND venue_id=? AND intent_id!=?",
                    (state["scope"], ref.venue_id, intent_id),
                ).fetchone()
            ):
                raise Conflict("venue_id_conflict")
            yield conn, claim
        except Conflict as exc:
            conn.execute("ROLLBACK TO incoming")
            error = exc
            bump(conn, state["scope"], incident=str(exc))
            ledger.event(
                conn,
                state["scope"],
                identity("incident", state["generation"], intent_id),
                "incident",
                claim["decision_id"],
                now,
                now,
                {"reason": str(exc)},
            )
        finally:
            conn.execute("RELEASE incoming")
    if error:
        raise error


def _trade(conn: sqlite3.Connection, row: dict) -> dict:
    trade = conn.execute(
        "SELECT * FROM portfolio_rehearsal_trades WHERE trade_id=? AND scope=? AND decision_id=?",
        (row["trade_id"], row["scope"], row["decision_id"]),
    ).fetchone()
    if not trade:
        raise Conflict("trade_missing")
    return dict(trade)


def _retire(conn: sqlite3.Connection, row: dict, status: str) -> None:
    """Keep the trade identity to recognize a late fill even after retirement."""
    if row["trade_id"] and decimal(_trade(conn, row)["open_units"]) == ZERO:
        conn.execute(
            "DELETE FROM portfolio_rehearsal_positions WHERE trade_id=?",
            (row["trade_id"],),
        )
        conn.execute(
            "UPDATE portfolio_rehearsal_trades SET status=? WHERE trade_id=?",
            (status, row["trade_id"]),
        )


def cancel_unsent(conn: sqlite3.Connection, row: dict, now: int, reason: str) -> None:
    if (
        row["sent_ms"] is not None
        or row["state"] not in UNSENT
        or decimal(row["filled"])
    ):
        raise Conflict("send_possible")
    result = "expired" if now >= row["expires_ms"] else "cancelled"
    _retire(conn, row, result)
    _save(conn, row, state=result, reserved_margin_usd="0", reserved_risk_usd="0")
    _log(conn, row, result, now, reason=reason)
    bump(conn, row["scope"])


def release(
    fence: Fence, intent_id: str, now: int, reason: str, *, version: int
) -> None:
    """Version-checked abandonment of this caller's own provably unsent attempt."""
    with writer() as conn:
        state = authorize(conn, fence, additions=False)
        row = _get(conn, state["scope"], intent_id)
        if row["version"] != version:
            raise Conflict("claim_changed")
        cancel_unsent(conn, row, now, reason)


def acknowledge(fence: Fence, intent_id: str, order: Reference, now: int) -> None:
    with _incoming(fence, intent_id, now, order) as (conn, row):
        if row["venue_id"]:
            return
        _save(
            conn,
            row,
            venue_id=order.venue_id,
            state="acknowledged" if row["state"] == "sending" else row["state"],
        )
        _log(conn, row, "acknowledged", now, venue_id=order.venue_id)
        bump(conn, row["scope"])


def unknown(fence: Fence, intent_id: str, now: int, reason: str) -> None:
    with _incoming(fence, intent_id, now) as (conn, row):
        if row["state"] in TERMINAL or row["state"] == "unknown":
            return
        _save(conn, row, state="unknown")
        _log(conn, row, "unknown", now, reason=reason)
        bump(conn, row["scope"])


def _record_fill(
    conn: sqlite3.Connection, row: dict, fill: Fill, phase: str, order: Reference
) -> bool:
    if not row["sent_ms"] <= fill.at_ms <= fill.received_ms:
        raise Conflict("fill_time_inconsistent")
    return ledger.event(
        conn,
        row["scope"],
        identity("fill", fill.fill_id),
        phase,
        row["decision_id"],
        fill.at_ms,
        fill.received_ms,
        {"order": order, **fill.model_dump(mode="json", exclude={"received_ms"})},
    )


def apply_fill(fence: Fence, intent_id: str, order: Reference, fill: Fill) -> bool:
    """Consume one execution exactly once. Report excess exposure even when unsafe."""
    with _incoming(fence, intent_id, fill.received_ms, order) as (conn, row):
        if not _record_fill(conn, row, fill, "entry_fill", order):
            return False
        trade = _trade(conn, row)
        terms = json.loads(row["terms"])
        submitted = conn.execute(
            "SELECT payload FROM portfolio_events WHERE scope=? AND subject=? AND kind='sending'",
            (row["scope"], row["decision_id"]),
        ).fetchone()
        if not submitted:
            raise Conflict("no_matching_send")
        limit = positive(json.loads(submitted[0])["limit"])
        sign = 1 if terms["side"] == "long" else -1
        stop, worst = positive(terms["stop"]), positive(terms["worst"])
        initial = positive(row["quantity"])
        total = decimal(row["filled"]) + fill.units
        remaining = max(ZERO, initial - total)
        units = decimal(trade["open_units"]) + fill.units
        value = decimal(trade["entry_value_usd"]) + fill.price * fill.units
        fees = decimal(trade["fees_usd"]) + fill.fee_usd - fill.rebate_usd
        estimated_fees = decimal(terms["fees"]) * fill.units
        extra = max(ZERO, fill.fee_usd - estimated_fees)
        additional = max(ZERO, (fill.price - worst) * sign) * fill.units + extra
        risk = (
            decimal(row["open_risk_usd"])
            + fill.units * positive(terms["loss"])
            + additional
        )
        # Reclassify filled capacity as open in this same writer. No assumed
        # release for timeout, pending IOC cancellation or a later fee rebate.
        margin = positive(terms["margin"]) / initial
        prev = conn.execute(
            "SELECT margin_usd FROM portfolio_rehearsal_positions WHERE trade_id=?",
            (row["trade_id"],),
        ).fetchone()
        committed = decimal(prev[0]) if prev else ZERO
        committed += max(margin, fill.price / positive(terms["leverage"])) * fill.units
        incident = None
        if total > initial:
            incident = "overfill"
        elif row["state"] in TERMINAL:
            incident = "late_fill"
        elif (
            (fill.price - limit) * sign > ZERO
            or (fill.price - stop) * sign <= ZERO
            or fill.price > positive(terms["upper"])
            or additional > ZERO
        ):
            incident = "fill_outside_bounds"
        elif fill.units % positive(terms["step"]) or fill.price % positive(
            terms["tick"]
        ):
            incident = "fill_precision"
        conn.execute(
            """UPDATE portfolio_rehearsal_trades SET status='open',open_units=?,entry_value_usd=?,fees_usd=?
               WHERE trade_id=?""",
            (fmt(units), fmt(value), fmt(fees), row["trade_id"]),
        )
        conn.execute(
            """INSERT INTO portfolio_rehearsal_positions(trade_id,scope,units,margin_usd,stop)
               VALUES(?,?,?,?,?) ON CONFLICT(trade_id) DO UPDATE SET units=excluded.units,
               margin_usd=excluded.margin_usd,protection_id=NULL""",
            (row["trade_id"], row["scope"], fmt(units), fmt(committed), terms["stop"]),
        )
        _save(
            conn,
            row,
            state="partial" if remaining else "filled",
            venue_id=order.venue_id,
            filled=fmt(total),
            reserved_risk_usd=fmt(remaining * positive(terms["loss"])),
            reserved_margin_usd=fmt(remaining * margin),
            open_risk_usd=fmt(risk),
            protected=0,
        )
        _log(
            conn,
            row,
            "fill_applied",
            fill.received_ms,
            open_usd=fmt(risk),
            remaining=fmt(remaining),
            incident=incident,
        )
        bump(conn, row["scope"], incident=incident)
    return True


def protect(fence: Fence, intent_id: str, proof: Protection) -> None:
    """A stop receipt must cover the actual confirmed leg, including each subsequent fill."""
    with _incoming(fence, intent_id, proof.at_ms) as (conn, row):
        position = conn.execute(
            "SELECT * FROM portfolio_rehearsal_positions WHERE trade_id=?",
            (row["trade_id"],),
        ).fetchone()
        last_fill = conn.execute(
            "SELECT max(occurred_ms) FROM portfolio_events WHERE scope=? AND subject=? AND kind IN ('entry_fill','exit_fill')",
            (row["scope"], row["decision_id"]),
        ).fetchone()[0]
        if (
            not position
            or last_fill is None
            or proof.at_ms < last_fill
            or proof.trade_id != row["trade_id"]
            or proof.units != positive(position["units"])
            or proof.stop != positive(position["stop"])
        ):
            raise Conflict("protection_mismatch")
        if position["protection_id"] == proof.protection_id and row["protected"]:
            return
        if conn.execute(
            "SELECT 1 FROM portfolio_rehearsal_positions WHERE scope=? AND protection_id=? AND trade_id!=?",
            (row["scope"], proof.protection_id, row["trade_id"]),
        ).fetchone():
            raise Conflict("protection_id_conflict")
        conn.execute(
            "UPDATE portfolio_rehearsal_positions SET protection_id=? WHERE trade_id=?",
            (proof.protection_id, row["trade_id"]),
        )
        _save(conn, row, protected=1)
        _log(conn, row, "protected", proof.at_ms, **proof.model_dump(mode="json"))
        bump(conn, row["scope"])


def unprotected(fence: Fence, intent_id: str, now: int) -> None:
    with _incoming(fence, intent_id, now) as (conn, row):
        if not decimal(row["open_risk_usd"]):
            return
        conn.execute(
            "UPDATE portfolio_rehearsal_positions SET protection_id=NULL WHERE trade_id=?",
            (row["trade_id"],),
        )
        _save(conn, row, protected=0)
        _log(conn, row, "protection_missing", now)
        bump(conn, row["scope"], incident="protection_missing")


def _expected_net(conn: sqlite3.Connection, row: dict) -> Decimal:
    """Reconstruct current signed units. A proposal or a working order is never a fill."""
    terms = json.loads(row["terms"])
    asset = terms["asset"]
    origin = ledger.load(conn, terms["batch_id"]).snapshot
    external = sum(
        (
            (1 if leg.side == "long" else -1) * leg.units
            for leg in origin.exposures
            if leg.asset == asset
            and leg.kind != "pending"
            and not (leg.trade_id or "").startswith("SIM-")
        ),
        ZERO,
    )
    return external + sum(
        (
            (1 if t["side"] == "long" else -1) * decimal(t["open_units"])
            for t in conn.execute(
                "SELECT side,open_units FROM portfolio_rehearsal_trades WHERE scope=? AND asset=?",
                (row["scope"], asset),
            )
        ),
        ZERO,
    )


def settle(fence: Fence, intent_id: str, proof: Terminal) -> None:
    """A matched terminal report, all fills and a consistent position are required."""
    with _incoming(fence, intent_id, proof.received_ms, proof.order) as (conn, row):
        cumulative = decimal(row["filled"])
        terms = json.loads(row["terms"])
        if not row["sent_ms"] <= proof.at_ms <= proof.received_ms:
            raise Conflict("settlement_time_inconsistent")
        if not ledger.event(
            conn,
            row["scope"],
            identity("terminal", row["client_id"]),
            "terminal",
            row["decision_id"],
            proof.at_ms,
            proof.received_ms,
            proof.model_dump(mode="json", exclude={"received_ms"}),
        ):
            return
        if (
            (proof.status == "refused" and cumulative)
            or cumulative != proof.cumulative_units
            or (proof.status == "filled") != (cumulative >= positive(row["quantity"]))
        ):
            raise Conflict("cumulative_mismatch")
        last_fill = conn.execute(
            "SELECT max(occurred_ms) FROM portfolio_events WHERE scope=? AND subject=? AND kind IN ('entry_fill','exit_fill')",
            (row["scope"], row["decision_id"]),
        ).fetchone()[0]
        if (
            last_fill
            and proof.at_ms < last_fill
            or abs(proof.signed_position - _expected_net(conn, row))
            >= positive(terms["step"])
        ):
            raise Conflict("position_mismatch")
        if row["state"] not in UNCERTAIN and row["state"] not in {"filled", "closed"}:
            raise Conflict("unexpected_terminal")
        if row["state"] == "closed":
            return
        status = (
            "closed"
            if cumulative and not decimal(_trade(conn, row)["open_units"])
            else proof.status
        )
        _retire(conn, row, status)
        _save(
            conn,
            row,
            venue_id=proof.order.venue_id,
            state=status,
            reserved_risk_usd="0",
            reserved_margin_usd="0",
        )
        _log(
            conn,
            row,
            "settled",
            proof.received_ms,
            result=status,
            released_usd=row["reserved_risk_usd"],
        )
        bump(conn, row["scope"])


def reduce(fence: Fence, intent_id: str, exit_order: Reference, fill: Fill) -> bool:
    """Project a confirmed protective exit. A hold on additions never disables reductions."""
    with _incoming(fence, intent_id, fill.received_ms) as (conn, row):
        if not _record_fill(conn, row, fill, "exit_fill", exit_order):
            return False
        if conn.execute(
            "SELECT 1 FROM portfolio_reservations WHERE scope=? AND (client_id=? OR venue_id=?)",
            (row["scope"], exit_order.client_id, exit_order.venue_id),
        ).fetchone():
            raise Conflict("exit_order_mismatch")
        trade = _trade(conn, row)
        original = decimal(trade["open_units"])
        remaining = original - fill.units
        if remaining < ZERO:
            raise Conflict("exit_overfill")
        position = conn.execute(
            "SELECT * FROM portfolio_rehearsal_positions WHERE trade_id=?",
            (row["trade_id"],),
        ).fetchone()
        if not position or decimal(position["units"]) != original:
            raise Conflict("position_mismatch")
        value = decimal(trade["entry_value_usd"]) * remaining / original
        fees = decimal(trade["fees_usd"]) + fill.fee_usd - fill.rebate_usd
        risk = decimal(row["open_risk_usd"]) * remaining / original
        margin = decimal(position["margin_usd"]) * remaining / original
        conn.execute(
            """UPDATE portfolio_rehearsal_trades SET open_units=?,entry_value_usd=?,fees_usd=?,status=?
               WHERE trade_id=?""",
            (
                fmt(remaining),
                fmt(value),
                fmt(fees),
                "open" if remaining else "closed",
                row["trade_id"],
            ),
        )
        if remaining:
            conn.execute(
                """UPDATE portfolio_rehearsal_positions SET units=?,margin_usd=?,protection_id=NULL WHERE trade_id=?""",
                (fmt(remaining), fmt(margin), row["trade_id"]),
            )
        else:
            _retire(conn, row, "closed")
        state = "closed" if not remaining and row["state"] in TERMINAL else row["state"]
        _save(conn, row, open_risk_usd=fmt(risk), protected=0, state=state)
        _log(
            conn,
            row,
            "reduced",
            fill.received_ms,
            remaining=fmt(remaining),
            released_usd=fmt(decimal(row["open_risk_usd"]) - risk),
        )
        bump(conn, row["scope"])
    return True
