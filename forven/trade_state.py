import json
import logging
import math
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field

from forven.db import get_db_immediate, kv_write_scope
from forven.portfolio import maker_close
from forven.sim.clock import get_now
from forven.trade_payload import parse_trade_signal_data as parse_trade_signal_data

log = logging.getLogger(__name__)


def _coerce_optional_float(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        try:
            return float(value)
        except Exception:
            return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return float(raw)
    except Exception:
        return None


def _normalize_trade_direction(value: object) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in {"short", "sell", "s"}:
        return "short"
    return "long"


def claim_live_entry(trade: dict) -> None:
    """Claim a validated queued entry once, with its original live risk reservation."""
    trade_id = trade["id"]
    with get_db_immediate() as conn:
        row = conn.execute(
            """SELECT t.* FROM trades t JOIN portfolio_positions p ON p.trade_id = t.id
               WHERE t.id = ? AND t.status = 'OPEN' AND t.execution_type = 'live'
                 AND p.execution_type = 'live' AND p.asset = t.asset AND p.direction = t.direction
                 AND COALESCE(NULLIF(p.strategy_id, ''), p.strategy) =
                     COALESCE(NULLIF(t.strategy_id, ''), t.strategy)
                 AND COALESCE(p.book, '') = COALESCE(t.book, '')""",
            (trade_id,),
        ).fetchone()
        if not row or any(row[key] != value for key, value in trade.items()):
            raise ValueError(f"Trade {trade_id} or its risk reservation changed. Refresh before submitting.")
        signal = parse_trade_signal_data(row["signal_data"])
        if row["signal_data"] and not signal and str(row["signal_data"]).strip() != "{}":
            raise ValueError(f"Trade {trade_id} has unreadable execution details. Check Diagnostics.")
        if (row["fill_entry_price"] is not None or trade_reached_exchange(trade)
                or signal.get("entry_finalization_state") or signal.get("pending_open_reconcile")
                or signal.get("pending_close_reconcile") or signal.get("fill_persistence_failed")):
            raise ValueError(f"Trade {trade_id} is already submitted or pending reconciliation.")
        signal["entry_finalization_state"] = "order_pending"
        conn.execute("UPDATE trades SET signal_data = ? WHERE id = ?", (json.dumps(signal), trade_id))


def confirm_live_entry(trade_id: str, *, error: str | None = None) -> tuple[float, float] | None:
    """Return only a recorded fill or atomically reserve a live entry for reconciliation."""
    from forven.execution_results import parse_open_receipt

    with get_db_immediate() as conn:
        row = conn.execute(
            """SELECT fill_entry_price, size, signal_data FROM trades
               WHERE id = ? AND status = 'OPEN' AND execution_type = 'live'""", (trade_id,),
        ).fetchone()
        if not row:
            return None
        signal = parse_trade_signal_data(row["signal_data"])
        receipt = parse_open_receipt(
            {"entry_price": row["fill_entry_price"], "filled_size": row["size"]}, row["size"],
        )
        if (receipt and not signal.get("pending_open_reconcile") and not signal.get("fill_persistence_failed")
                and signal.get("entry_finalization_state") in ("finalized_direct", "finalized_reconciled", "finalized_recovered")):
            conn.execute(
                "UPDATE portfolio_positions SET entry_price = ? WHERE trade_id = ? AND execution_type = 'live'",
                (receipt[0], trade_id),
            )
            return receipt
        signal["pending_open_reconcile"] = True
        signal.setdefault("pending_open_reconcile_at", get_now().isoformat())
        signal["entry_finalization_state"] = "reconcile_required"
        if error:
            signal["open_execution_failure_reason"] = error
        conn.execute("UPDATE trades SET signal_data = ? WHERE id = ?", (json.dumps(signal), trade_id))
    return None


def trade_reached_exchange(trade: dict) -> bool:
    """True iff this trade carries an exchange correlation id — i.e. it actually
    placed an order on the exchange and is reconcilable against exchange truth."""
    signal_data = parse_trade_signal_data((trade or {}).get("signal_data"))
    for key in ("entry_exchange_order_id", "entry_exchange_client_order_id"):
        raw = signal_data.get(key)
        if raw is not None and str(raw).strip() not in {"", "None", "null", "0"}:
            return True
    return False


def is_local_only_paper_trade(trade: dict) -> bool:
    """A paper-stage trade that executed LOCALLY and never reached the exchange.

    Lead-1: such trades are 'ghosts' by construction (paper_stage_local_execution_only
    defaults True — paper trades fill against local candle prices, not the
    exchange), so the exchange-truth reconciler must NOT force-close them at a
    testnet mid price. Trades carrying an exchange correlation id DID reach the
    exchange and remain reconcilable regardless of execution_type.
    """
    exec_type = str((trade or {}).get("execution_type") or "").strip().lower()
    if exec_type not in {"paper", "paper_challenger"}:
        return False
    return not trade_reached_exchange(trade)


def mark_trade_pending_close_reconcile(
    trade_id: str,
    *,
    signal_exit_price: float | None = None,
    close_reason: str | None = None,
    close_price_source: str | None = None,
    extra_signal_data: dict | None = None,
    requested_at: str | None = None,
    only_if_open: bool = True,
) -> dict | None:
    normalized_trade_id = str(trade_id or "").strip()
    if not normalized_trade_id:
        return None

    resolved_requested_at = str(requested_at or get_now().isoformat())
    # H-D4: BEGIN IMMEDIATE upfront so a concurrent close_trade_record (or a second
    # pending-close request) can't read this row as OPEN between this read and the
    # write below — it blocks until this transaction commits, then sees the result.
    with get_db_immediate() as conn:
        row = conn.execute("SELECT * FROM trades WHERE id = ?", (normalized_trade_id,)).fetchone()
        if not row:
            return None

        trade = dict(row)
        status = str(trade.get("status") or "").strip().upper()
        signal_data = parse_trade_signal_data(trade.get("signal_data"))
        # A late timeout on the original order cannot take back the account
        # flatten's pending marker. Its own follow-up may still record details.
        if (only_if_open and status != "OPEN") or (
            maker_close.KEY in signal_data and maker_close.emergency_pending(signal_data)
            and close_reason != "kill_switch"
        ):
            return {
                "updated": False,
                "trade": trade,
                "trade_id": normalized_trade_id,
                "pending_close_reconcile": bool(signal_data.get("pending_close_reconcile")),
                "signal_data": signal_data,
            }

        if isinstance(extra_signal_data, dict) and extra_signal_data:
            signal_data.update(extra_signal_data)

        signal_data["pending_close_reconcile"] = True
        signal_data["pending_close_reconcile_at"] = resolved_requested_at
        if close_reason is not None:
            signal_data["pending_close_reason"] = str(close_reason)
        if close_price_source is not None:
            signal_data["pending_close_price_source"] = str(close_price_source)
        normalized_signal_exit = _coerce_optional_float(signal_exit_price)
        if normalized_signal_exit is None:
            # No explicit exit price was supplied (e.g. an exchange close that
            # returned no immediate fill, only a requested/mid price). Derive a
            # usable exit from the pending-close metadata so the eventual close
            # finalizes WITH a price instead of an "unknown"/incomplete close —
            # the reconcile-sweep bug where a real price sat in signal_data but
            # was never used. Order: requested execution price → mid.
            for _fallback_key in (
                "pending_close_requested_execution_price",
                "pending_close_mid_price",
            ):
                _fallback_exit = _coerce_optional_float(signal_data.get(_fallback_key))
                if _fallback_exit is not None:
                    normalized_signal_exit = _fallback_exit
                    break

        if normalized_signal_exit is not None:
            signal_data["pending_close_requested_exit_price"] = float(normalized_signal_exit)
        else:
            signal_data.pop("pending_close_requested_exit_price", None)

        persisted_signal_exit = (
            round(float(normalized_signal_exit), 8)
            if normalized_signal_exit is not None
            else trade.get("signal_exit_price")
        )
        if signal_data.get("exit_reference_unavailable"):
            # The requested price remains available for reconciliation. It
            # cannot supply a missing decision benchmark.
            persisted_signal_exit = None
        conn.execute(
            """
            UPDATE trades
            SET signal_exit_price = ?,
                signal_data = ?
            WHERE id = ?
            """,
            (
                persisted_signal_exit,
                json.dumps(signal_data),
                normalized_trade_id,
            ),
        )

    return {
        "updated": True,
        "trade": trade,
        "trade_id": normalized_trade_id,
        "pending_close_reconcile": True,
        "signal_exit_price": persisted_signal_exit,
        "requested_at": resolved_requested_at,
        "signal_data": signal_data,
    }


@dataclass
class TradeCloseBatch:
    connection: sqlite3.Connection
    results: list[dict] = field(default_factory=list)


@contextmanager
def trade_close_batch() -> Iterator[TradeCloseBatch]:
    """Settle one exchange fill spanning several trades or roll back every row."""
    with kv_write_scope() as conn:
        batch = TradeCloseBatch(conn)
        yield batch
    # Never send a close notification or credit a bot for a rolled-back row.
    for result in batch.results:
        _after_trade_close(result)


def close_trade_record(
    trade_id: str,
    *,
    signal_exit_price: float | None = None,
    exit_price: float | None = None,
    fill_exit_price: float | None = None,
    close_reason: str | None = None,
    close_incomplete: bool | None = None,
    close_price_source: str | None = None,
    extra_signal_data: dict | None = None,
    closed_at: str | None = None,
    only_if_open: bool = True,
    pnl_override: dict | None = None,
    expected_open_fields: dict[str, object] | None = None,
    reconcile_guard: Callable[[sqlite3.Connection, dict], bool] | None = None,
    expected_close_client_id: str | None = None,
    close_receipt: maker_close.Confirmation | None = None,
    batch: TradeCloseBatch | None = None,
) -> dict | None:
    normalized_trade_id = str(trade_id or "").strip()
    if not normalized_trade_id:
        return None

    resolved_closed_at = str(closed_at or get_now().isoformat())
    # H-D4: BEGIN IMMEDIATE upfront, not just on the eventual UPDATE — a manual close
    # racing a kernel/auto close on the same trade must not both pass the `status ==
    # OPEN` check below: the second caller blocks here until the first commits, then
    # its own read sees status='CLOSED' and takes the no-op branch instead of
    # clobbering the first close's exit_price/pnl with a stale recomputation.
    if batch is not None and not batch.connection.in_transaction:
        raise RuntimeError("The trade settlement transaction is no longer active")
    with (get_db_immediate() if batch is None else nullcontext(batch.connection)) as conn:
        row = conn.execute("SELECT * FROM trades WHERE id = ?", (normalized_trade_id,)).fetchone()
        if not row:
            return None

        trade = dict(row)
        status = str(trade.get("status") or "").strip().upper()
        # A stale-cleanup snapshot can predate a fill, a resize or a new
        # reconciliation claim on this same OPEN row. Compare under the
        # writer lock so it cannot change between verification and close.
        if expected_open_fields and any(
            trade.get(key) != expected for key, expected in expected_open_fields.items()
        ):
            return None
        if only_if_open and status != "OPEN":
            return {
                "updated": False,
                "trade": trade,
                "trade_id": normalized_trade_id,
                "closed_at": trade.get("closed_at"),
                "entry_price": _coerce_optional_float(trade.get("fill_entry_price"))
                or _coerce_optional_float(trade.get("entry_price"))
                or _coerce_optional_float(trade.get("signal_entry_price")),
                "exit_price": _coerce_optional_float(trade.get("fill_exit_price"))
                or _coerce_optional_float(trade.get("exit_price"))
                or _coerce_optional_float(trade.get("signal_exit_price")),
                "signal_exit_price": _coerce_optional_float(trade.get("signal_exit_price")),
                "pnl_pct": _coerce_optional_float(trade.get("pnl_pct")),
                "pnl_usd": _coerce_optional_float(trade.get("pnl_usd"))
                or _coerce_optional_float(trade.get("pnl")),
                "close_incomplete": bool(parse_trade_signal_data(trade.get("signal_data")).get("close_incomplete")),
                "close_reason": parse_trade_signal_data(trade.get("signal_data")).get("close_reason"),
                "signal_data": parse_trade_signal_data(trade.get("signal_data")),
            }

        if reconcile_guard is not None and not reconcile_guard(conn, trade):
            return None
        signal_data = parse_trade_signal_data(trade.get("signal_data"))
        original_signal = dict(signal_data)
        claim = signal_data.get(maker_close.KEY)
        if expected_close_client_id is not None and (
            not isinstance(claim, dict) or claim.get("client_id") != expected_close_client_id
        ):
            return None
        # A price, a flat wallet or a reconciliation label cannot identify
        # the order that filled. Only its own receipt or an independently
        # confirmed emergency exit can consume a durable close claim.
        has_claim = maker_close.KEY in signal_data
        emergency_owner = has_claim and (close_reason, close_price_source) in {
            ("kill_switch", "kill_switch_close"), ("disaster_stop", "netting_disaster_stop"),
        }
        if emergency_owner:
            confirmed_price = _coerce_optional_float(fill_exit_price)
            if (close_incomplete or isinstance(fill_exit_price, bool) or close_receipt is not None
                    or confirmed_price is None or not math.isfinite(confirmed_price) or confirmed_price <= 0):
                return None
        elif has_claim or close_receipt is not None:
            if (not isinstance(claim, dict) or close_incomplete or maker_close.emergency_pending(signal_data)):
                return None
            try:
                if close_receipt is None:
                    # The scanner stages the matched legs and execution price
                    # before its final accounting write. Verify both again.
                    if not expected_close_client_id or close_price_source != "scanner_signal":
                        return None
                    close_receipt = maker_close.Confirmation(tuple(signal_data["maker_close_legs"]))
                    expected_price = trade.get("fill_exit_price")
                else:
                    expected_price = exit_price
                if (close_receipt.amount != trade["size"] or close_receipt.price != expected_price
                        or not close_receipt.price or fill_exit_price not in (None, close_receipt.price)):
                    return None
                maker_close.validate_fill(conn, normalized_trade_id, claim, close_receipt)
                signal_data.update(close_receipt.metadata())
                fill_exit_price = close_receipt.price
            except (KeyError, TypeError, ValueError, ArithmeticError):
                return None
        staged_exit = emergency_owner and isinstance(claim, dict) and bool(signal_data.get("maker_close_legs"))
        if staged_exit:
            # Preserve the earlier worker's evidence under its own order. The
            # emergency fill must not inherit its fees, benchmark or venue IDs.
            for key in (
                "maker_close_legs", "exit_fee_usd", "exit_exchange_client_order_id", "exit_exchange_order_id",
                "portfolio_exit_execution", "netting_close_mode", "netting_close_account",
            ):
                if key in signal_data:
                    claim[key] = signal_data.pop(key)
            for key in ("signal_exit_price", "exit_slippage_bps", "exit_lag_bps"):
                if trade.get(key) is not None:
                    claim[key] = trade[key]
            conn.execute("UPDATE trades SET exit_slippage_bps=NULL, exit_lag_bps=NULL WHERE id=?", (normalized_trade_id,))
        if isinstance(extra_signal_data, dict) and extra_signal_data:
            signal_data.update(extra_signal_data)
        # Preserve both sides of identifier changes, including manual and
        # emergency closes. This log has no settlement authority.
        if trade.get("execution_type") == "live":
            history = original_signal.get("fill_order_history")
            history = list(history) if isinstance(history, list) else []
            for source in (original_signal, signal_data):
                for kind in ("entry", "exit"):
                    identifier = source.get(kind + "_exchange_order_id")
                    client = source.get(kind + "_exchange_client_order_id")
                    if identifier or client:
                        item = {"kind": kind, "order_id": identifier, "client_id": client}
                        if item not in history:
                            history.append(item)
            if history:
                signal_data["fill_order_history"] = history
        if "pending_maker_close" in signal_data:
            signal_data["last_maker_close"] = signal_data.pop("pending_maker_close")
        for stale_key in (
            "pending_close_reconcile",
            "pending_close_reconcile_at",
            "pending_close_reason",
            "pending_close_price_source",
            "pending_close_requested_exit_price",
        ):
            signal_data.pop(stale_key, None)

        provided_signal_exit = _coerce_optional_float(signal_exit_price)
        provided_exit = _coerce_optional_float(exit_price)
        provided_fill_exit = _coerce_optional_float(fill_exit_price)
        # An ordinary worker may have staged its price before the emergency
        # pre-mark. Settle the confirmed emergency at its own execution price.
        existing_fill_exit = _coerce_optional_float(trade.get("fill_exit_price"))
        if has_claim and close_price_source != "scanner_signal":
            existing_fill_exit = None
        # The first recorded price may describe just the original partial.
        # Only a full-lot sweep receipt bound to the unchanged OPEN snapshot
        # can replace it with the aggregate execution price.
        reconciled = _coerce_optional_float((extra_signal_data or {}).get("reconcile_filled_size"))
        lot = _coerce_optional_float(trade.get("size"))
        if (expected_open_fields and {"size", "signal_data", "fill_exit_price"} <= expected_open_fields.keys()
                and provided_fill_exit and provided_fill_exit > 0 and math.isfinite(provided_fill_exit)
                and close_reason in {"reconcile_sweep_retry_close", "reconcile_sweep_exchange_flat",
                                     "pending_close_reconcile_confirmed", "reconcile_missing_on_exchange"}
                and lot and lot > 0 and reconciled and math.isclose(reconciled, lot, rel_tol=1e-12)):
            existing_fill_exit = None
        existing_exit = _coerce_optional_float(trade.get("exit_price"))
        existing_signal_exit = None if staged_exit else _coerce_optional_float(trade.get("signal_exit_price"))

        resolved_exit_price = None
        resolved_price_source = None
        if existing_fill_exit is not None:
            resolved_exit_price = existing_fill_exit
            resolved_price_source = "fill_exit_price"
        elif provided_fill_exit is not None:
            resolved_exit_price = provided_fill_exit
            resolved_price_source = close_price_source or "fill_exit_price"
        elif provided_exit is not None:
            resolved_exit_price = provided_exit
            resolved_price_source = close_price_source or "provided_exit_price"
        elif provided_signal_exit is not None:
            resolved_exit_price = provided_signal_exit
            resolved_price_source = close_price_source or "signal_exit_price"
        elif existing_exit is not None:
            resolved_exit_price = existing_exit
            resolved_price_source = "existing_exit_price"
        elif existing_signal_exit is not None:
            resolved_exit_price = existing_signal_exit
            resolved_price_source = "existing_signal_exit_price"

        incomplete = bool(close_incomplete) or resolved_exit_price is None
        if incomplete:
            resolved_price_source = close_price_source
            resolved_exit_price = None
            persisted_signal_exit_price = None
            pnl_pct = None
            pnl_usd = None
        else:
            # Expected-vs-actual instrumentation: signal_exit_price holds the
            # decision-time EXPECTED exit, staged when the close order went out
            # (_update_trade_fill / mark_trade_pending_close_reconcile). First
            # write wins — finalizers like _close_trade_db echo the REALIZED fill
            # as signal_exit_price, and letting that overwrite the expected made
            # the slippage monitor re-derive every exit skew as ~0 (fill vs fill).
            # The realized exit still lands in exit_price/fill_exit_price.
            persisted_signal_exit_price = existing_signal_exit
            if persisted_signal_exit_price is None:
                persisted_signal_exit_price = provided_signal_exit
            if persisted_signal_exit_price is None:
                persisted_signal_exit_price = provided_exit
            if persisted_signal_exit_price is None:
                persisted_signal_exit_price = resolved_exit_price
            if signal_data.get("exit_reference_unavailable"):
                persisted_signal_exit_price = None

            entry_price = (
                _coerce_optional_float(trade.get("fill_entry_price"))
                or _coerce_optional_float(trade.get("entry_price"))
                or _coerce_optional_float(trade.get("signal_entry_price"))
            )
            size = abs(_coerce_optional_float(trade.get("size")) or 0.0)

            # Fail-fast validation: cannot close trade with NULL/zero size
            if size <= 0:
                return {
                    "updated": False,
                    "error": "Cannot close: trade size is NULL/zero",
                    "trade_id": normalized_trade_id,
                    "trade": trade,
                }

            leverage = _coerce_optional_float(trade.get("leverage")) or 1.0
            direction = _normalize_trade_direction(trade.get("direction"))
            signed = 1.0 if direction == "long" else -1.0

            pnl_pct = None
            pnl_usd = None
            if entry_price is not None and entry_price > 0:
                pnl_pct = ((resolved_exit_price - entry_price) / entry_price) * signed * leverage
                # ``size`` is contract UNITS, which already embed leverage
                # (position_units = equity*leverage*size_fraction/entry). The dollar
                # P&L is therefore just price_move * units; the old code multiplied by
                # leverage AGAIN on the non-fill branch — a leverage^2 double-count
                # that overstated pnl_usd (and the promotion-gate metrics it feeds).
                pnl_usd = (resolved_exit_price - entry_price) * size * signed

        # DB-1 / SCANAPPLY-2: a caller (the kernel close) can supply the authoritative
        # NET pnl so the close + net_pnl_pct + the equity-fraction parity flag are written
        # in ONE transaction below. Previously the kernel wrote the close, then OVERRODE the
        # pnl in a second transaction — a crash in the gap left a CLOSED row at the wrong
        # (margin) scale with a NULL net and no flag. Folding it here makes the close atomic.
        net_pnl_pct_val = None
        if pnl_override and not incomplete:
            _ov_pnl_pct = _coerce_optional_float(pnl_override.get("pnl_pct"))
            _ov_pnl_usd = _coerce_optional_float(pnl_override.get("pnl_usd"))
            _ov_net = _coerce_optional_float(pnl_override.get("net_pnl_pct"))
            if _ov_pnl_pct is not None:
                pnl_pct = _ov_pnl_pct
            if _ov_pnl_usd is not None:
                pnl_usd = _ov_pnl_usd
            net_pnl_pct_val = _ov_net if _ov_net is not None else _ov_pnl_pct
            if pnl_override.get("equity_fraction"):
                signal_data["pnl_is_equity_fraction"] = True

        if close_reason is not None:
            signal_data["close_reason"] = str(close_reason)
        signal_data["close_incomplete"] = bool(incomplete)
        if resolved_price_source:
            signal_data["close_price_source"] = str(resolved_price_source)
        elif close_price_source:
            signal_data["close_price_source"] = str(close_price_source)

        persisted_fill_exit_price = (
            round(float(provided_fill_exit), 8)
            if (not incomplete and existing_fill_exit is None and provided_fill_exit is not None)
            else None
        )
        if net_pnl_pct_val is not None:
            # Atomic close WITH the caller-supplied net equity-fraction (kernel path).
            conn.execute(
                """
                UPDATE trades
                SET status='CLOSED',
                    closed_at=?,
                    exit_price=?,
                    fill_exit_price=COALESCE(?, fill_exit_price),
                    signal_exit_price=?,
                    pnl=?,
                    pnl_pct=?,
                    pnl_usd=?,
                    net_pnl_pct=?,
                    signal_data=?
                WHERE id=?
                """,
                (
                    resolved_closed_at,
                    round(float(resolved_exit_price), 8) if resolved_exit_price is not None else None,
                    persisted_fill_exit_price,
                    round(float(persisted_signal_exit_price), 8) if persisted_signal_exit_price is not None else None,
                    round(float(pnl_usd), 4) if pnl_usd is not None else None,
                    round(float(pnl_pct), 8) if pnl_pct is not None else None,
                    round(float(pnl_usd), 4) if pnl_usd is not None else None,
                    round(float(net_pnl_pct_val), 8),
                    json.dumps(signal_data),
                    normalized_trade_id,
                ),
            )
        else:
            # Ledger recovery proves gross PnL only. A prior partial fill's
            # costs cannot establish the net result for the entire lot.
            clear_costs = incomplete or close_price_source == "exchange_fill_ledger"
            conn.execute(
                """
                UPDATE trades
                SET status='CLOSED',
                    closed_at=?,
                    exit_price=?,
                    fill_exit_price=CASE WHEN ? THEN NULL ELSE COALESCE(?, fill_exit_price) END,
                    net_pnl_pct=CASE WHEN ? THEN NULL ELSE net_pnl_pct END,
                    fees_pct=CASE WHEN ? THEN NULL ELSE fees_pct END,
                    signal_exit_price=?,
                    pnl=?,
                    pnl_pct=?,
                    pnl_usd=?,
                    signal_data=?
                WHERE id=?
                """,
                (
                    resolved_closed_at,
                    round(float(resolved_exit_price), 8) if resolved_exit_price is not None else None,
                    incomplete,
                    persisted_fill_exit_price,
                    clear_costs,
                    clear_costs,
                    round(float(persisted_signal_exit_price), 8) if persisted_signal_exit_price is not None else None,
                    round(float(pnl_usd), 4) if pnl_usd is not None else None,
                    round(float(pnl_pct), 6) if pnl_pct is not None else None,
                    round(float(pnl_usd), 4) if pnl_usd is not None else None,
                    json.dumps(signal_data),
                    normalized_trade_id,
                ),
            )

    result = {
        "updated": True,
        "trade": trade,
        "trade_id": normalized_trade_id,
        "closed_at": resolved_closed_at,
        "entry_price": _coerce_optional_float(trade.get("fill_entry_price"))
        or _coerce_optional_float(trade.get("entry_price"))
        or _coerce_optional_float(trade.get("signal_entry_price")),
        "exit_price": resolved_exit_price,
        "signal_exit_price": persisted_signal_exit_price,
        "pnl_pct": pnl_pct,
        "pnl_usd": pnl_usd,
        "close_incomplete": bool(incomplete),
        "close_reason": str(close_reason) if close_reason is not None else None,
        "signal_data": signal_data,
    }
    if batch is None:
        _after_trade_close(result)
    else:
        batch.results.append(result)
    return result


def _after_trade_close(result: dict) -> None:
    # Bot Factory ledger crediting at the ONE close choke-point: a bot trade can
    # be closed by ANY path — the bot runner, the daemon's mark watcher, manual
    # UI controls, the kill switch, or exchange reconcile — and every one of
    # them lands here. Rebuild the owning bot's realized_pnl from the closed-
    # trade ledger (idempotent) so the equity driving the bot's drawdown gate
    # never drifts until its next restart. Runs AFTER the write txn commits
    # (the reconcile opens its own connection); a failure must never undo or
    # block the close itself — bot startup reconcile self-heals.
    _reconcile_bot_ledger_after_close(result["trade"])
    _notify_live_trade_closed(
        result["trade"],
        close_reason=result["close_reason"],
        closed_at=result["closed_at"],
        exit_price=result["exit_price"],
        incomplete=result["close_incomplete"],
    )


# Close reasons that mean the exchange closed the position itself (a resting stop or
# take-profit filled) and the reconciler only recorded it afterwards.
_EXCHANGE_SIDE_CLOSE_REASONS = {"reconcile_missing_on_exchange", "reconcile_sweep_exchange_flat"}


def _is_live_trade(trade: dict) -> bool:
    exec_type = str((trade or {}).get("execution_type") or "live").strip().lower()
    return not (exec_type.startswith("paper") or exec_type in {"replay", "sim", "simulation", "backtest"})


def _describe_close_reason(reason: str) -> str:
    if reason in _EXCHANGE_SIDE_CLOSE_REASONS:
        return "closed on the exchange (stop or take-profit filled)"
    return reason.replace("_", " ") if reason else "closed"


def _closed_trade_net(trade: dict, closed_at: str) -> float | None:
    """Use the committed journal measurement. A missing receipt must not delay an exit."""
    from forven.db import get_db_best_effort
    from forven.trade_accounting import install_report_clock, reported_trades_sql

    rows = reported_trades_sql(
        "id",
        """WHERE id=? AND closed_at=? AND opened_at IS ? AND asset IS ?
             AND strategy_id IS ? AND execution_type IS ? AND status='CLOSED'""",
    )
    try:
        with get_db_best_effort() as conn:
            install_report_clock(conn)
            row = conn.execute(
                f"SELECT net FROM ({rows})",
                (trade["id"], closed_at, trade.get("opened_at"), trade.get("asset"),
                 trade.get("strategy_id"), trade.get("execution_type")),
            ).fetchone()
            if row and row[0] is not None and math.isfinite(row[0]):
                return float(row[0])
    except Exception:
        log.warning("Could not measure close for %s. Sending the fill notice only.", trade.get("id"))
    return None


def _notify_live_trade_closed(
    trade: dict,
    *,
    close_reason: str | None,
    closed_at: str,
    exit_price: float | None,
    incomplete: bool,
) -> None:
    """One notification for every live close, whichever path closed it.

    2026-11-05: a live SOL stop filled on Hyperliquid and the reconciler closed the
    trade from the fill ledger, but only the scanner's own close path sent a
    notification, so a real-money stop-out reached neither the app nor Discord.
    Kernel, reconcile, mark-watcher and manual closes all land here. Paper closes
    keep their existing notification in the scanner. Never raises.
    """
    try:
        if not _is_live_trade(trade):
            return
        from forven.notifications import emit_notification
        from forven.sim.clock import is_sim_active

        trade_id = str(trade.get("id") or "")
        strategy_id = str(trade.get("strategy_id") or trade.get("strategy") or "").strip() or "manual"
        asset = str(trade.get("asset") or "").strip().upper()
        side = _normalize_trade_direction(trade.get("direction")).upper()
        reason = _describe_close_reason(str(close_reason or "").strip())
        entry = (
            _coerce_optional_float(trade.get("fill_entry_price"))
            or _coerce_optional_float(trade.get("entry_price"))
            or _coerce_optional_float(trade.get("signal_entry_price"))
        )
        net = None if incomplete else _closed_trade_net(trade, closed_at)
        if incomplete or exit_price is None:
            pnl_line = "PnL: unknown (exit price missing)"
            result = "UNKNOWN"
        elif net is None:
            # The price movement is observable even when funding or a fee is
            # still missing. Avoid turning the scanner's model into a winner.
            adverse = entry is not None and (exit_price < entry if side == "LONG" else exit_price > entry)
            result = "PRICE LOSS" if adverse else "UNKNOWN"
            pnl_line = "PnL: gross LOSS on price move, net unavailable" if adverse else "PnL: net unavailable"
        else:
            result = "WIN" if net > 0 else "LOSS" if net < 0 else "FLAT"
            sign = "+" if net > 0 else "-" if net < 0 else ""
            pnl_line = f"PnL: {sign}${abs(net):,.2f} net ({result})"
        sim_tag = "[SIMULATION] " if is_sim_active() else ""
        prices = (
            f"Entry: ${entry:,.4g} -> Exit: ${exit_price:,.4g}"
            if entry is not None and exit_price is not None
            else None
        )
        emit_notification(
            "trade_closed",
            severity="warning" if result in {"LOSS", "PRICE LOSS"} else "info",
            source="trade_state",
            title=f"{sim_tag}LIVE trade closed — {strategy_id}",
            summary=f"{side} {asset} | {reason} | {pnl_line.removeprefix('PnL: ')}",
            body="\n".join(line for line in (f"{side} {asset}", f"Reason: {reason}", prices, pnl_line) if line),
            metadata={
                "trade_id": trade_id,
                "strategy_id": strategy_id,
                "asset": asset,
                "side": side,
                "price": f"${exit_price:,.4g}" if exit_price is not None else None,
                "execution_type": "live",
                "close_reason": str(close_reason or ""),
                "pnl_line": pnl_line,
            },
            dedupe_key=f"trade_closed:{trade_id}" if trade_id else None,
        )
    except Exception as exc:  # noqa: BLE001 — a notification must never undo or block a close
        log.warning("Live close notification failed for %s: %s", (trade or {}).get("id"), exc)


def _reconcile_bot_ledger_after_close(trade: dict) -> None:
    src = str(trade.get("source") or "")
    if not src.startswith("bot:"):
        return
    try:
        from forven.db import reconcile_bot_realized_pnl

        reconcile_bot_realized_pnl(src.split(":", 1)[1])
    except Exception:
        log.debug("bot ledger reconcile failed for trade %s", trade.get("id"), exc_info=True)


def _fresh_mark_price(asset: str) -> float | None:
    """Session-free venue mid for a forced paper close. Returns None when no
    trustworthy price is available (caller should skip and retry later) —
    closing at a stale or fabricated price would book a fictional PnL."""
    normalized = str(asset or "").strip().upper()
    if not normalized:
        return None
    try:
        from forven.market_data import resolve_market_data_source

        if resolve_market_data_source() == "binance":
            from forven.market_data import fetch_binance_prices

            prices = fetch_binance_prices([normalized])
        else:
            from forven.circuit_breaker import hl_price_breaker
            from forven.exchange.hyperliquid import get_all_mids

            # get_all_mids silently serves a cached mid when the breaker is
            # open; treat that as unavailable rather than a fresh mark.
            if not hl_price_breaker.can_execute():
                return None
            prices = get_all_mids()
        price = _coerce_optional_float((prices or {}).get(normalized))
        return float(price) if price and price > 0 else None
    except Exception:
        return None


def close_open_paper_trades_for_strategy(
    strategy_id: str,
    *,
    close_reason: str = "terminal_stage_close",
    close_price_source: str = "terminal_auto_close",
    note: str | None = None,
) -> dict:
    """ARCH-1: flatten a strategy's open PAPER positions at the current mark.

    Called from brain.transition_stage right after a strategy leaves the paper
    lane — either to a terminal stage (archived/rejected/…, where exit signals
    and time-stops never run again) or on promotion into live_graduated (so
    carried-over paper rows never sit open beside or block live execution) —
    and from the pipeline-hygiene sweep as the backstop for terminal closes
    that failed (venue read down) or predate the hook.

    PAPER only — live positions must block the transition itself (real-money
    closes are never fired as a lifecycle side effect). A trade with no fresh
    venue mark is skipped, left OPEN, and picked up by the next sweep. Returns
    ``{"closed": [ids], "skipped": [ids]}``.
    """
    sid = str(strategy_id or "").strip()
    result: dict = {"closed": [], "skipped": []}
    if not sid:
        return result
    with get_db_immediate() as conn:
        rows = conn.execute(
            "SELECT * FROM trades "
            "WHERE COALESCE(NULLIF(strategy_id, ''), strategy) = ? AND status = 'OPEN' "
            "AND LOWER(COALESCE(execution_type, 'live')) IN ('paper', 'paper_challenger')",
            (sid,),
        ).fetchall()
    trades = [dict(r) for r in rows]
    if not trades:
        return result

    for trade in trades:
        trade_id = str(trade.get("id") or "").strip()
        mark = _fresh_mark_price(trade.get("asset"))
        if mark is None:
            result["skipped"].append(trade_id)
            log.warning(
                "Terminal paper close: no fresh mark for %s (trade %s) — leaving OPEN for the sweep",
                trade.get("asset"), trade_id,
            )
            continue
        pnl_override, cost_signal_data = None, None
        try:
            # Kernel-managed rows book PnL in the kernel's own net cost
            # convention; other rows fall back to close_trade_record's default.
            from forven.api_domains.paper_control import _manual_paper_close_pnl_override

            pnl_override, cost_signal_data = _manual_paper_close_pnl_override(trade, mark)
        except Exception:
            pnl_override, cost_signal_data = None, None
        closed = close_trade_record(
            trade_id,
            signal_exit_price=mark,
            exit_price=mark,
            close_reason=close_reason,
            close_price_source=close_price_source,
            closed_at=get_now().isoformat(),
            extra_signal_data={
                "source": "lifecycle",
                "terminal_close_note": note,
                **(cost_signal_data or {}),
            },
            pnl_override=pnl_override,
        )
        if closed and closed.get("updated"):
            result["closed"].append(trade_id)
            try:
                from forven.exchange.risk import release

                release(trade_id)
            except Exception:
                log.debug("Terminal paper close: release(%s) failed", trade_id, exc_info=True)
        else:
            result["skipped"].append(trade_id)
    return result


__all__ = [
    "_coerce_optional_float",
    "_normalize_trade_direction",
    "close_open_paper_trades_for_strategy",
    "close_trade_record",
    "mark_trade_pending_close_reconcile",
    "parse_trade_signal_data",
]
