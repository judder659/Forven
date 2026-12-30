"""Keep an operator's reviewed account, venue snapshot and dispatch together."""
import hashlib
import json
import math
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from fastapi import HTTPException
from filelock import Timeout
from pydantic import BaseModel, Field

from forven.control_plane.credentials import propr_connection_info
from forven.db import get_db_best_effort, kv_read_scope
from forven.propr_accounts import matches_account
from forven.propr_entries import confirmed_close_receipt
from forven.propr_mirror import mirror_lock


class ReviewedAccount(BaseModel):
    account_id: str = Field(min_length=1)
    credential_revision: str
    attempt_id: str | None = None
    snapshot: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")


@contextmanager
def exclusive_write() -> Iterator[None]:
    """Keep a key edit, a manual order and a scheduled run from crossing."""
    try:
        lock = mirror_lock()
        lock.acquire()
    except Timeout as exc:
        raise HTTPException(409, "A Propr operation is in progress. Refresh before retrying.") from exc
    except OSError as exc:
        raise HTTPException(503, "Cannot lock Propr storage. Check the profile permissions.") from exc
    try:
        yield
    finally:
        lock.release()


def write_block() -> str | None:
    from forven.portfolio.ownership import incumbent_hold
    from forven.sim.clock import is_sim_active

    if is_sim_active():
        return "Simulation is active. Manage existing exposure directly at Propr."
    if incumbent_hold():
        return "Propr order access is unavailable in the current allocation mode."
    return None


def row_snapshot(row: dict, *, position: bool) -> str:
    """Hash only the identity and execution fields. Marks and P&L move continuously."""
    keys = ("id", "asset", "coin", "base", "side", "positionSide", "quantity", "size", "szi",
            "positionId", "position_id", "status")
    if position:
        keys += ("entryPrice", "entry_price", "openedAt", "createdAt")
    else:
        keys += ("orderId", "order_id", "type", "orderType", "order_type", "price", "triggerPrice",
                 "trigger_price", "reduceOnly", "reduce_only", "cumulativeQuantity", "filled_size",
                 "cumulative_quantity", "filledQuantity", "executedQuantity")
    data = {key: row[key] for key in keys if key in row}
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


@contextmanager
def reviewed_account(adapter: Any, review: ReviewedAccount | None) -> Iterator[None]:
    """Reject stale browser confirmations without changing the existing API exit lane.

    Pin the credential reads to a WAL snapshot. Key replacement from a different
    API process cannot redirect the confirmed close/cancel while it is in flight.
    Never hold a database writer during a venue call.
    """
    if review is None:  # Existing programmatic clients without a browser review.
        yield
        return
    conflict = "The Propr account changed. Refresh positions and orders before confirming again."
    with get_db_best_effort(timeout_seconds=1.0) as conn, kv_read_scope(connection=conn):
        conn.execute("BEGIN")
        if propr_connection_info()["credential_revision"] != review.credential_revision:
            raise HTTPException(409, conflict)
        try:
            account_id, attempt_id = adapter.resolve_account(force_refresh=True)
        except Exception as exc:
            raise HTTPException(503, "Could not verify the account. Check open exposure directly at Propr.") from exc
        if account_id != review.account_id or attempt_id != review.attempt_id:
            raise HTTPException(409, conflict)
        yield


_STALE = "This position or order changed. Refresh the desk and review it again."
_UNCONFIRMED = "Propr did not confirm the outcome. Check positions and orders at Propr before retrying."


def _verify_position(adapter: Any, review: ReviewedAccount, asset: str, direction: str, quantity: float) -> None:
    rows = adapter.raw_positions()
    if not isinstance(rows, list):
        raise HTTPException(503, "Cannot read positions. Check the account at Propr.")
    matches = [
        row for row in rows if isinstance(row, dict) and matches_account(row, review.account_id)
        and row_snapshot(row, position=True) == review.snapshot
        and (row.get("asset") or row.get("coin") or row.get("base")) == asset
        and adapter.position_side(row) == direction
        and math.isclose(abs(adapter._position_quantity(row)), quantity, rel_tol=1e-12)
    ]
    if len(matches) != 1:
        raise HTTPException(409, _STALE)


def _verify_order(adapter: Any, review: ReviewedAccount, order_id: str) -> None:
    row = adapter.get_order(order_id)
    if (not isinstance(row, dict) or not matches_account(row, review.account_id)
            or row_snapshot(row, position=False) != review.snapshot
            or str(row.get("orderId") or row.get("order_id") or row.get("id")) != order_id
            or str(row.get("status") or "").lower() not in
            {"open", "pending", "new", "partially_filled", "partiallyfilled"}):
        raise HTTPException(409, _STALE)


@contextmanager
def _dispatch(adapter: Any, review: ReviewedAccount | None) -> Iterator[None]:
    from forven.propr_scorecard import invalidate_scorecard

    with exclusive_write():
        if reason := write_block():
            raise HTTPException(403, reason)
        try:
            with reviewed_account(adapter, review):
                yield
        except HTTPException:
            raise
        except RuntimeError as exc:
            raise HTTPException(403, "Cannot verify Propr order access. Check the account directly.") from exc
        except Exception as exc:
            raise HTTPException(502, _UNCONFIRMED) from exc
        finally:
            invalidate_scorecard()


@contextmanager
def reviewed_close(adapter: Any, asset: str, direction: str, quantity: float,
                   review: ReviewedAccount | None) -> Iterator[str]:
    with _dispatch(adapter, review):
        if review and review.snapshot:
            _verify_position(adapter, review, asset, direction, quantity)
        yield "sell" if direction == "long" else "buy"


def close_receipt(result: object, quantity: float, review: ReviewedAccount | None) -> dict:
    owner = review.account_id if review else None
    if not review and isinstance(result, dict):
        owner = result.get("account_id") or result.get("accountId")
    fill = confirmed_close_receipt(result, quantity, owner)
    if not fill:
        raise HTTPException(502, _UNCONFIRMED)
    receipt = {"filled_size": fill.quantity, "exit_price": fill.price, "requested_size": quantity}
    if review:
        receipt["account_id"] = review.account_id
    return {"ok": True, "result": receipt}


@contextmanager
def reviewed_cancel(adapter: Any, order_id: str, review: ReviewedAccount | None) -> Iterator[None]:
    if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.:-]{0,255}", order_id):
        raise HTTPException(400, "Invalid Propr order ID.")
    with _dispatch(adapter, review):
        if review and review.snapshot:
            _verify_order(adapter, review, order_id)
        yield


def cancellation_receipt(result: object, order_id: str, review: ReviewedAccount | None) -> dict:
    if (not isinstance(result, dict) or result.get("error") or result.get("sim")
            or result.get("cancelled") is not True or result.get("already_filled_or_cancelled")
            or str(result.get("order_id", order_id)) != order_id
            or (review and not matches_account(result, review.account_id))):
        raise HTTPException(502, _UNCONFIRMED)
    return {"ok": True, "result": {"cancelled": True, "order_id": order_id}}
