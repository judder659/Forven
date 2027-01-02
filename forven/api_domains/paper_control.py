"""Manual position controls for paper AND live trading sessions.

A "session" is a read-only compat view synthesized from the strategies + trades
tables (see ``api_domains/paper.py``). This module adds the *write* side the UI
needs to actually control a position: close / partial-close / open / adjust-SL /
adjust-TP / flip / pause.

Each control DISPATCHES on whether the position is paper or live:

* **Paper** (``execution_type`` in {paper, paper_challenger, simulation}, no
  exchange order id): local DB writes, filled against the cached daemon mid. No
  exchange interaction.
* **Live** (deployed/graduated strategies, exchange-backed trades): places REAL
  reduce-only / market orders on Hyperliquid via the same primitives the scanner
  uses (``close_position`` / ``market_order`` / ``place_protective_stop`` /
  ``place_take_profit``), then persists the result and frees/registers the risk slot.

Safety rules (operator decisions):
* Closing / reducing is NEVER gated. Opening a NEW live position respects the
  risk gates (``can_open`` → kill-switch / daily-loss / margin); a red gate
  refuses the open with a clear error. It ALSO runs the three order-level bounds
  the automated path runs (ORDER-BOUND-1): the LIVE-CLAMP-1 loss-at-stop cap,
  the account portfolio budget, and the operator's typed GO-LIVE notional
  ceiling — a hand-opened order is not an exemption from them.
* A FLIP is a close + an open, and only its OPEN leg is gated. Every gate and
  bound that can refuse the reversal is PRE-FLIGHTED before the close leg fires
  (``_assert_live_open_bounds``), because a refusal after the close would strand
  the account FLAT — the one outcome a flip must never produce.
* Manual live SL/TP are RESTING reduce-only orders on the exchange (true
  protection), tracked by order id in ``signal_data``.
* WS-light: paper paths do one DB txn + a cached mid (no candle loads). Live
  paths are explicit operator actions (rare), so a single exchange round-trip is
  acceptable.
* Clean provenance: every manual write stamps ``signal_data["source"]="manual"``
  and a close reason free of the synthetic tokens
  (reconcile/stale/sweep/unspecified/force) the rollup flags as fabricated:
  ``manual_close`` / ``manual_partial_close`` / ``manual_flip_close``.
"""

import json
import logging
import sqlite3
import math
from contextvars import ContextVar

from fastapi import HTTPException

from forven.api_domains import paper as paper_domain
from forven.api_domains import trading as trading_domain
from forven.db import get_db, get_db_immediate, kv_get, next_container_id
from forven.execution_results import definitive_open_refusal, parse_close_receipt, parse_open_receipt
from forven.exchange import books as books_mod
from forven.exchange import risk as risk_mod
from forven.portfolio import maker_close
from forven.portfolio.stop_change import Authorization as StopAuthorization, Tightening
from forven.price_snapshot import fresh_prices
from forven.sim.clock import get_now
from forven.trade_state import (
    _coerce_optional_float,
    _normalize_trade_direction,
    close_trade_record,
    confirm_live_entry,
    is_local_only_paper_trade,
    mark_trade_pending_close_reconcile,
    parse_trade_signal_data,
    trade_reached_exchange,
)

log = logging.getLogger("forven.api")

_INITIAL_PAPER_CAPITAL = 10_000.0
_PAPER_EXECUTION_TYPES = {"paper", "paper_challenger", "simulation"}


# Set by the desk HTTP dependency and propagated into FastAPI's worker.
reviewed_account: ContextVar[str | None] = ContextVar("desk_review", default=None)
reviewed_session: ContextVar[tuple[str, ...] | None] = ContextVar("desk_session", default=None)
reviewed_position: ContextVar[str | None] = ContextVar("desk_position", default=None)


def verify_review_target(*, live: bool) -> None:
    expected = reviewed_account.get()
    if expected is not None and expected != (trading_domain.current_account_scope() if live else "paper"):
        raise HTTPException(status_code=409, detail="The account changed. Refresh and review the action again.")


def _iso_now() -> str:
    return get_now().isoformat()


# --------------------------------------------------------------------------- #
# Resolution helpers
# --------------------------------------------------------------------------- #
def _session_is_deployed(session: dict) -> bool:
    return str(session.get("compat_kind") or "").strip().lower() == "deployed"


def _resolve_session(session_id: str) -> dict:
    """Resolve a compat session (paper or deployed/live), or raise 404."""
    return paper_domain.get_paper_session(session_id)


def session_identity(session: dict) -> tuple[str, ...]:
    return tuple(str(session.get(key) or "") for key in ("id", "strategy_id", "symbol", "compat_kind", "timeframe"))


def _resolve_action_session(session_id: str) -> dict:
    """Historical links may resolve by strategy for reads. A stamped write must match exactly."""
    session = _resolve_session(session_id)
    expected = reviewed_session.get()
    stamped = session_id.startswith(paper_domain._COMPAT_SESSION_PREFIX) and session_id.count(":") >= 3
    if (stamped and session_id != session.get("id")) or (expected is not None and session_identity(session) != expected):
        raise HTTPException(status_code=409, detail="The strategy was replaced. Refresh and review the action again.")
    return session


def _recheck_open_target(session_id: str, strategy_id: str, asset: str, *, live: bool, flipping: bool = False) -> None:
    """Re-read the desk after pricing and risk checks, before changing exposure."""
    if reviewed_account.get() is None:
        return
    session = _resolve_action_session(session_id)
    symbol = str(session.get("symbol") or "").strip().upper()
    current_asset = trading_domain._normalize_asset_key(symbol) or symbol.split("/", 1)[0]
    if (session.get("strategy_id") != strategy_id or _session_is_live(session) != live
            or (not flipping and (current_asset != asset or _session_open_position(session) is not None))):
        raise HTTPException(status_code=409, detail="The strategy or position changed. Refresh and review the action again.")
    verify_review_target(live=live)


def _trade_is_live(trade: dict) -> bool:
    """A live (exchange-backed) trade: not a local-only paper row."""
    exec_type = str(trade.get("execution_type") or "").strip().lower()
    if exec_type in _PAPER_EXECUTION_TYPES:
        return False
    # A non-paper execution_type, or a paper row that carries an exchange order id,
    # is reconcilable against the exchange -> treat as live.
    return not is_local_only_paper_trade(trade)


def _session_is_live(session: dict) -> bool:
    return _session_is_deployed(session)


def _session_open_position(session: dict) -> dict | None:
    position = session.get("position")
    if isinstance(position, dict) and position:
        return position
    positions = session.get("positions")
    if isinstance(positions, list) and positions and isinstance(positions[0], dict):
        return positions[0]
    return None


def _load_open_trade_row(trade_id: str) -> dict | None:
    normalized = str(trade_id or "").strip()
    if not normalized:
        return None
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM trades WHERE id = ? AND status = 'OPEN'", (normalized,)
        ).fetchone()
    return dict(row) if row else None


def _check_position_review(trade: dict | None) -> None:
    expected = reviewed_position.get()
    if expected is not None and (not trade or paper_domain.position_review(trade) != expected):
        raise HTTPException(status_code=409, detail="The position changed. Refresh and review the action again.")


def _recheck_before_action(trade: dict) -> None:
    """Slow pricing, risk and routing calls can outlive a desk confirmation."""
    if reviewed_position.get() is not None:
        _check_position_review(_load_open_trade_row(str(trade["id"])))
    if reviewed_account.get() is not None:
        verify_review_target(live=_trade_is_live(trade))


def _resolve_open_trade(session_id: str) -> tuple[dict, dict]:
    """Return ``(session, open_trade_row)`` or raise 400 if the session is flat."""
    session = _resolve_action_session(session_id)
    position = _session_open_position(session)
    trade_id = str((position or {}).get("id") or "").strip()
    trade = _load_open_trade_row(trade_id) if trade_id else None
    _check_position_review(trade)
    if trade is None:
        raise HTTPException(status_code=400, detail="No open position for this session.")
    verify_review_target(live=_trade_is_live(trade))
    leg_symbol = str((position or {}).get("symbol") or "").strip()
    if leg_symbol and leg_symbol != str(session.get("symbol") or "").strip():
        # Another coin of a multi-coin container (forven.multi_coin): every manual
        # fill on this position is priced on its own coin, never the home coin.
        session = {**session, "symbol": leg_symbol, "current_price": (position or {}).get("current_price")}
    return session, trade


def _paper_mid(session: dict, trade: dict | None = None) -> float:
    """Light current-price lookup: cached daemon mids only (no candle fetch)."""
    daemon_state = kv_get("daemon_state", {}) or {}
    raw_prices = daemon_state.get("last_prices", {})
    price_map = raw_prices if isinstance(raw_prices, dict) else {}
    mid = paper_domain._resolve_session_current_price(price_map, session.get("symbol"))
    if mid is None or mid <= 0:
        mid = _coerce_optional_float(session.get("current_price"))
    if (mid is None or mid <= 0) and trade is not None:
        mid = (
            _coerce_optional_float(trade.get("fill_entry_price"))
            or _coerce_optional_float(trade.get("entry_price"))
            or _coerce_optional_float(trade.get("signal_entry_price"))
        )
    if mid is None or mid <= 0:
        raise HTTPException(
            status_code=503, detail="No current price available for this symbol."
        )
    return float(mid)


def _fresh_manual_mark(session: dict, trade: dict | None = None) -> float:
    """The price a MANUAL fill uses — a FRESH direct read at click time, so a hand open/close
    lands where the operator sees the price.

    NOT the cached daemon mid (_paper_mid): its updated_at is the daemon's PUBLISH time, blind to
    a stale VALUE (see paper-backstamp-vs-live-fillnow), so when price is moving a manual entry
    landed off the candle it opened on (below the low). One direct venue read per click is fine
    for a user action (unlike the hot close/refresh paths, which stay on the cached mid).
    Simulated fills may fall back to a cached venue mark that is still current."""
    symbol = str(session.get("symbol") or "").strip().upper()
    asset = (trading_domain._normalize_asset_key(symbol) or symbol.split("/", 1)[0]).strip().upper()
    fallback_reason = "no asset resolved from symbol"
    if asset:
        fallback_reason = None
        try:
            from forven.market_data import resolve_market_data_source

            if resolve_market_data_source() == "binance":
                from forven.market_data import fetch_binance_prices

                prices = fetch_binance_prices([asset])
            else:
                from forven.circuit_breaker import hl_price_breaker
                from forven.exchange.hyperliquid import get_all_mids

                # get_all_mids() itself silently serves the SAME cached daemon mid
                # _paper_mid reads whenever the breaker is open — without raising. Catch
                # that case explicitly here, else a degraded exchange would be reported
                # as a "fresh" fill instead of a fallback.
                if not hl_price_breaker.can_execute():
                    raise RuntimeError("hl_price_breaker is open — venue read unavailable")
                prices = get_all_mids()
            p = _coerce_optional_float((prices or {}).get(asset))
            if p and p > 0:
                return float(p)
            fallback_reason = f"{asset} missing from venue price read"
        except Exception as exc:  # noqa: BLE001 - any venue-read failure falls back to the cached mid
            fallback_reason = f"venue read failed: {exc}"
    if (_trade_is_live(trade) if trade is not None else _session_is_live(session)):
        log.warning(
            "manual fill: fresh venue price unavailable for %s (%s) — falling back to cached mid",
            asset or symbol, fallback_reason,
        )
        return _paper_mid(session, trade)

    mark = paper_domain._resolve_session_current_price(
        fresh_prices(kv_get("daemon_state", {}) or {}), symbol,
    )
    if mark is None:
        raise HTTPException(status_code=503, detail="Current market price unavailable. Refresh before submitting.")
    log.warning(
        "manual fill: fresh venue price unavailable for %s (%s) — falling back to cached mid",
        asset or symbol, fallback_reason,
    )
    return mark


def _refresh(session_id: str) -> dict:
    """Return the refreshed compat session so the client updates in one round-trip."""
    return paper_domain.get_paper_session(session_id)


def _update_open_trade_signal_data(
    trade_id: str, updates: dict, removals: tuple[str, ...] = ()
) -> dict:
    with get_db_immediate() as conn:
        row = conn.execute(
            "SELECT signal_data FROM trades WHERE id = ? AND status = 'OPEN'",
            (trade_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=400, detail="Position is no longer open.")
        signal_data = parse_trade_signal_data(row["signal_data"])
        signal_data.update(updates)
        for key in removals:
            signal_data.pop(key, None)
        conn.execute(
            "UPDATE trades SET signal_data = ? WHERE id = ?",
            (json.dumps(signal_data), trade_id),
        )
    return signal_data


def _safe_release(trade_id: str) -> None:
    try:
        risk_mod.release(trade_id)
    except Exception:  # noqa: BLE001 - releasing a risk slot is best-effort
        log.warning("release() failed for %s after manual action", trade_id, exc_info=True)


def _live_testnet() -> bool:
    return trading_domain._resolve_exchange_testnet()


def _live_vault_for_trade(trade: dict) -> str | None:
    """Sub-account address an existing live trade routes to (None = master wallet).

    Resolves from the trade's stored direction book via the canonical scanner
    helper with ``strict=True`` so a routed close/adjust on a sub-account position
    fails CLOSED rather than silently downgrading to the master wallet (a
    reduce-only no-op that would strand the real position). Books-disabled trades
    carry book='main'/None and resolve to None (master) — legacy behavior.
    """
    from forven.scanner import _resolve_trade_vault_address

    try:
        return _resolve_trade_vault_address(str(trade.get("id") or ""), strict=True)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=502,
            detail=f"Could not resolve the sub-account for this position: {exc}",
        ) from exc


def _validate_protective_level(kind: str, price: float, mid: float, direction: str) -> None:
    """Reject a stop/target on the wrong side of the market (would fire instantly)."""
    is_long = direction != "short"
    if kind == "stop_loss":
        wrong = price >= mid if is_long else price <= mid
    else:  # take_profit
        wrong = price <= mid if is_long else price >= mid
    if wrong:
        side = "below" if (kind == "stop_loss") == is_long else "above"
        raise HTTPException(
            status_code=400,
            detail=f"{kind.replace('_', ' ')} must be {side} the current price ({mid}).",
        )


# --------------------------------------------------------------------------- #
# Close
# --------------------------------------------------------------------------- #
def _manual_paper_close_pnl_override(trade: dict, exit_price: float) -> tuple[dict | None, dict | None]:
    """Net PnL for a manual close of a KERNEL-managed paper trade, using the kernel's
    own cost convention ((price_return*sign*lev - round_trip_drag) * size_fraction).

    Manual closes are operator actions and stay EXCLUDED from the promotion gate (no
    pnl_is_equity_fraction flag, by design — see policy._PARITY_PNL_FILTER), but their
    pnl_usd feeds the paper sandbox equity that sizes every subsequent trade — booking
    them cost-free (the old behaviour) silently inflated the book. Returns
    ``(pnl_override, cost_signal_data)`` — the second element itemizes the drag the
    net PnL charged (for the trade's signal_data). ``(None, None)`` for non-kernel
    rows (close_trade_record's default computation stands)."""
    sd = parse_trade_signal_data(trade.get("signal_data"))
    size_frac = _coerce_optional_float(sd.get("kernel_size_fraction"))
    if not size_frac:
        return None, None
    entry = _coerce_optional_float(trade.get("fill_entry_price")) or _coerce_optional_float(trade.get("entry_price"))
    if not entry or not exit_price or exit_price <= 0:
        return None, None
    from forven.db import kv_get
    from forven.strategies.execution_kernel import cost_breakdown_usd

    lev = _coerce_optional_float(trade.get("leverage")) or 1.0
    sign = -1.0 if _normalize_trade_direction(trade.get("direction")) == "short" else 1.0
    settings = kv_get("forven:settings", {}) or {}
    try:
        fee_bps = max(float(settings.get("backtest_fee_bps", 4.5) or 4.5), 0.0)
        slip_bps = max(float(settings.get("backtest_slippage_bps", 2.0) or 2.0), 0.0)
    except (TypeError, ValueError):
        fee_bps, slip_bps = 4.5, 2.0
    drag_at_entry = 2.0 * (fee_bps + slip_bps) / 10000.0 * max(lev, 0.0)
    exit_notional_ratio = float(exit_price) / entry
    drag = drag_at_entry * 0.5 * (1.0 + exit_notional_ratio)
    pnl_eq = (((float(exit_price) - entry) / entry) * sign * lev - drag) * float(size_frac)
    equity_at_entry = _coerce_optional_float(sd.get("kernel_equity_at_entry")) or 10000.0
    pnl_usd = round(equity_at_entry * pnl_eq, 4)
    return (
        {
            "net_pnl_pct": round(pnl_eq, 8),
            "pnl_usd": pnl_usd,
        },
        cost_breakdown_usd(
            equity_at_entry=equity_at_entry, leverage=lev, size_fraction=float(size_frac),
            fee_bps=fee_bps, slippage_bps=slip_bps, net_pnl_usd=pnl_usd,
            exit_notional_ratio=exit_notional_ratio,
        ),
    )


def close_paper_position(session_id: str, reason: str | None = None) -> dict:
    """Close the session's open position (paper: at mid; live: reduce-only market)."""
    session, trade = _resolve_open_trade(session_id)
    note = (str(reason).strip() or None) if reason else None
    if _trade_is_live(trade):
        pending = _live_close_trade(trade, close_reason="manual_close", note=note)
        return {**_refresh(session_id), **(pending or {})}
    else:
        mid = _fresh_manual_mark(session, trade)
        pnl_override, cost_signal_data = _manual_paper_close_pnl_override(trade, mid)
        _recheck_before_action(trade)
        closed = close_trade_record(
            str(trade["id"]),
            signal_exit_price=mid,
            exit_price=mid,
            close_reason="manual_close",
            close_price_source="manual_market",
            closed_at=_iso_now(),
            extra_signal_data={
                "source": "manual",
                "manually_closed_at": _iso_now(),
                "manual_close_note": note,
                **(cost_signal_data or {}),
            },
            pnl_override=pnl_override,
        )
        if not closed or not closed.get("updated"):
            raise HTTPException(status_code=502, detail="Failed to close position.")
        _safe_release(str(trade["id"]))
    return _refresh(session_id)


def _pending_close_status(trade_id: str) -> dict:
    return {"pending_close_reconcile": True, "warning": paper_domain.close_reconciliation_warning(trade_id)}


def _check_exit_pending(trade: dict) -> None:
    # An unknown exit can still fill after the original request completed.
    # Pending *entry* alone must never prevent a protective reduce-only close.
    if trading_domain._trade_pending_close_reconcile(trade):
        raise HTTPException(
            status_code=409,
            detail="An exit is already pending. Verify the position and orders at the venue and wait for reconciliation.",
        )


def _uncertain_close(trade_id: str, reason: str, size: float) -> HTTPException:
    warning = paper_domain.close_reconciliation_warning(trade_id)
    mark_trade_pending_close_reconcile(
        trade_id, close_reason=reason, close_price_source="manual_live_close_requested",
        extra_signal_data={"close_execution_outcome": "unknown", "close_requested_size": size},
    )
    return HTTPException(status_code=502, detail=warning)


def _live_close_trade(trade: dict, *, close_reason: str, note: str | None = None) -> dict | None:
    """Close a live position with a reduce-only market order, then persist + release."""
    _check_exit_pending(trade)
    asset = str(trade.get("asset") or "").strip().upper()
    direction = _normalize_trade_direction(trade.get("direction"))
    size = abs(_coerce_optional_float(trade.get("size")) or 0.0)
    if not asset or not math.isfinite(size) or size <= 0:
        raise HTTPException(status_code=400, detail="Trade is missing asset/size.")
    close_side = "sell" if direction == "long" else "buy"
    testnet = _live_testnet()
    vault = _live_vault_for_trade(trade)

    from forven import live_netting
    from forven.exchange.hyperliquid import close_position

    from forven.db import get_db_best_effort
    from forven.portfolio.timeline import exit_start, exit_report

    _recheck_before_action(trade)
    exit_requested = exit_start(testnet, asset)
    try:
        netted = live_netting.active_for(vault)
        account = live_netting._stop_account(testnet) if netted else None
        if netted:
            # NETTING-1: the coin's position is shared; the engine sends the order
            # that takes THIS trade out of it.
            result = live_netting.close_position(
                asset, size, close_side, testnet=testnet, trade_id=str(trade.get("id") or "") or None,
            )
        else:
            result = close_position(
                asset, size, close_side, testnet=testnet, vault_address=vault,
                close_lot=(str(trade["id"]), size),
            )
    except Exception as exc:  # noqa: BLE001
        exit_report(get_db_best_effort, str(trade["id"]), exit_requested, None, "unknown", size)
        raise _uncertain_close(str(trade["id"]), close_reason, size) from exc
    if not isinstance(result, dict):
        result = {}
    if result.get("error"):
        exit_report(get_db_best_effort, str(trade["id"]), exit_requested, None, "unknown", size)
        if result.get("execution_mode") == "maker_unconfirmed":
            return _pending_close_status(str(trade["id"]))
        raise _uncertain_close(str(trade["id"]), close_reason, size)

    order_id = result.get("order_id") or result.get("oid")
    receipt = parse_close_receipt(result, size)
    timing = exit_report(get_db_best_effort, str(trade["id"]), exit_requested, result, receipt.outcome, size)
    fill = receipt.fill_price
    extra = {
        "source": "manual",
        "manually_closed_at": _iso_now(),
        "manual_close_note": note,
        **({"portfolio_exit_execution": timing} if timing else {}),
        "exit_exchange_order_id": str(order_id) if order_id is not None else None,
    }
    confirmed = maker_close.manual_fill(result)
    if confirmed is not None and confirmed.amount < size:
        return _confirmed_manual_partial(trade, size, confirmed)
    if receipt.outcome == "filled" and fill is not None:
        evidence = live_netting.manual_netted_evidence(result, account, testnet)
        extra.update(evidence)
        closed = close_trade_record(
            str(trade["id"]),
            fill_exit_price=fill if evidence.get("netting_close_mode") in ("reduce", "through_zero")
            and not evidence.get("netting_fill_price_estimated") else None,
            signal_exit_price=fill,
            exit_price=fill,
            close_reason=close_reason,
            close_price_source="manual_live_close",
            closed_at=_iso_now(),
            extra_signal_data=extra,
            close_receipt=confirmed,
        )
        if not closed or not closed.get("updated"):
            raise HTTPException(status_code=502, detail="Exchange closed but failed to persist close.")
        _safe_release(str(trade["id"]))
        return

    if receipt.outcome == "partial":
        extra.update(
            {
                "partial_close": True,
                "partial_close_filled": receipt.filled_size,
                "partial_close_residual": receipt.residual_size,
                "partial_close_at": _iso_now(),
            }
        )

    # Partial, unfilled, or ambiguous response: keep the residual OPEN and let
    # reconciliation confirm exchange-flat before releasing local risk state.
    pending_price = _coerce_optional_float(result.get("close_price")) or _coerce_optional_float(result.get("mid"))
    extra.update(
        {
            "close_execution_outcome": receipt.outcome,
            "close_filled_size": receipt.filled_size,
            "close_residual_size": receipt.residual_size,
        }
    )
    pending = mark_trade_pending_close_reconcile(
        str(trade["id"]),
        signal_exit_price=pending_price,
        close_reason=close_reason,
        close_price_source="manual_live_close_requested",
        requested_at=_iso_now(),
        extra_signal_data=extra,
    )
    if not pending or not pending.get("updated"):
        raise HTTPException(status_code=502, detail="Failed to mark live close pending reconciliation.")
    if receipt.outcome == "partial" and receipt.filled_size and fill is not None:
        _record_manual_reduction(trade, size, receipt.filled_size, fill)
    return _pending_close_status(str(trade["id"]))


# --------------------------------------------------------------------------- #
# Partial close
# --------------------------------------------------------------------------- #
def _manual_number(value: object, field: str, *, maximum: float | None = None) -> float | None:
    """Only an explicit null represents an omitted amount or a cleared level."""
    if value is None:
        return None
    parsed = _coerce_optional_float(value)
    if isinstance(value, bool) or parsed is None or not math.isfinite(parsed) or parsed <= 0:
        raise HTTPException(status_code=400, detail=f"{field} must be a positive, finite number.")
    if maximum is not None and parsed > maximum:
        raise HTTPException(status_code=400, detail=f"{field} must be at most {maximum:g}.")
    return parsed


def _resolve_close_qty(qty: object, pct: object, size: float) -> float:
    parsed_qty = _manual_number(qty, "Quantity")
    parsed_pct = _manual_number(pct, "Percentage", maximum=100)
    if parsed_qty is not None and parsed_qty > 0:
        return min(parsed_qty, size)
    if parsed_pct is not None and parsed_pct > 0:
        return min(size * (parsed_pct / 100.0), size)
    raise HTTPException(status_code=400, detail="Provide qty>0 or pct in (0,100].")


def partial_close_paper_position(session_id: str, qty=None, pct=None) -> dict:
    """Close part of the open position; the residual stays OPEN and strategy-managed."""
    session, trade = _resolve_open_trade(session_id)
    size = abs(_coerce_optional_float(trade.get("size")) or 0.0)
    if not math.isfinite(size) or size <= 0:
        raise HTTPException(status_code=400, detail="Position has no size to close.")
    # A kernel-managed position is modeled by the execution kernel at its FULL original
    # size; the reconciler has no knowledge of a manual partial, so it would later
    # re-close the whole parent — double-counting the units booked here. Refuse unless
    # the operator has paused (detached) management first.
    _sd = parse_trade_signal_data(trade.get("signal_data"))
    if bool(_sd.get("kernel_managed")) and not bool(_sd.get("manual_pause")):
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot partial-close a strategy-managed position: the execution kernel "
                "would re-close the full original size and double-count. Pause management "
                "for this strategy first, then partial-close."
            ),
        )
    close_qty = _resolve_close_qty(qty, pct, size)
    if close_qty >= size:
        return close_paper_position(session_id, reason="manual_partial_close (full)")

    booked_close_qty = close_qty
    confirmed = None
    if _trade_is_live(trade):
        live_fill = _live_reduce(trade, close_qty)
        if live_fill is None:
            return {**_refresh(session_id), **_pending_close_status(str(trade["id"]))}
        if isinstance(live_fill, maker_close.Confirmation):
            confirmed = live_fill
            fill, booked_close_qty = confirmed.price, confirmed.amount
        else:
            fill, booked_close_qty = live_fill
    else:
        fill = _fresh_manual_mark(session, trade)
        _recheck_before_action(trade)

    _record_manual_reduction(trade, close_qty, booked_close_qty, fill, confirmed=confirmed)
    result = {**_refresh(session_id), "requested_close_size": close_qty, "closed_size": booked_close_qty}
    if booked_close_qty < close_qty:
        warning = (
            f"Only {booked_close_qty:g} of {close_qty:g} requested units closed. "
            "Verify the remaining position at the venue before trading again."
        )
        result["warning"] = " ".join(part for part in (warning, result.get("warning")) if part)
    return result


def _confirmed_manual_partial(trade: dict, size: float, confirmed: maker_close.Confirmation) -> dict:
    """A matched IOC filled only a slice. Keep protection and never proceed with a flip."""
    from forven.portfolio.sizing import decimal

    _record_manual_reduction(trade, size, confirmed.amount, confirmed.price, confirmed=confirmed)
    return {
        "partial_close": True, "filled_size": confirmed.amount,
        "residual_size": float(decimal(size) - decimal(confirmed.amount)),
        "warning": "Only part of the position closed. Verify the remaining position before trading again.",
    }


def _record_manual_reduction(
    trade: dict, close_qty: float, booked_close_qty: float, fill: float, *,
    confirmed: maker_close.Confirmation | None = None,
) -> None:
    """Account for a netted slice until its parent and child have both committed."""
    _commit_manual_reduction(trade, close_qty, booked_close_qty, fill, confirmed=confirmed)
    if _trade_is_live(trade):
        from forven import live_netting

        live_netting.reduction_booked(str(trade["id"]), booked_close_qty)


def _commit_manual_reduction(
    trade: dict, close_qty: float, booked_close_qty: float, fill: float, *,
    confirmed: maker_close.Confirmation | None = None,
) -> None:
    """Book the confirmed slice and shrink its parent together, retaining pending state."""
    size = abs(float(trade["size"]))
    entry = (
        _coerce_optional_float(trade.get("fill_entry_price"))
        or _coerce_optional_float(trade.get("entry_price"))
        or _coerce_optional_float(trade.get("signal_entry_price"))
        or fill
    )
    direction = _normalize_trade_direction(trade.get("direction"))
    leverage = _coerce_optional_float(trade.get("leverage")) or 1.0
    signed = 1.0 if direction == "long" else -1.0
    pnl_usd = (fill - entry) * booked_close_qty * signed
    pnl_pct = ((fill - entry) / entry) * signed * leverage if entry > 0 else 0.0

    parent_id = str(trade["id"])
    closed_at = _iso_now()
    child_signal_data = {
        "source": "manual",
        "close_reason": "manual_partial_close",
        "close_price_source": "manual_live_close" if _trade_is_live(trade) else "manual_market",
        "close_incomplete": False,
        "partial_of": parent_id,
        "manually_closed_at": closed_at,
    }

    with get_db_immediate() as conn:
        parent = conn.execute(
            "SELECT size, signal_data FROM trades WHERE id=? AND status='OPEN'", (parent_id,),
        ).fetchone()
        if not parent or parent["size"] != trade.get("size"):
            raise HTTPException(
                status_code=409, detail="The position changed during the close. Check reconciliation before retrying.",
            )
        child_id = next_container_id(conn, "E")
        # Exchange-adopted trade IDs can be ahead of the local counter.
        while conn.execute("SELECT 1 FROM trades WHERE id=?", (child_id,)).fetchone():
            child_id = next_container_id(conn, "E")
        parent_sd = parse_trade_signal_data(parent["signal_data"])
        if confirmed is not None:
            claim = parent_sd.get(maker_close.KEY)
            if (not isinstance(claim, dict) or confirmed.amount != booked_close_qty or confirmed.price != fill):
                raise HTTPException(status_code=409, detail="The confirmed reduction changed. Check reconciliation.")
            try:
                maker_close.release(conn, parent_id, claim, fill=confirmed, child_id=child_id, manual_request=close_qty)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail="The close claim changed. Check reconciliation.") from exc
            return
        if maker_close.KEY in parent_sd:
            raise HTTPException(status_code=409, detail="An earlier close needs reconciliation.")
        conn.execute(
            """INSERT INTO trades
            (id, strategy, strategy_id, asset, symbol, direction, entry_price,
             signal_entry_price, exit_price, signal_exit_price, size, risk_pct, leverage,
             pnl, pnl_pct, pnl_usd, status, execution_type, source, signal_data,
             opened_at, closed_at, fill_entry_price, fill_exit_price, book)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CLOSED', ?, 'manual', ?, ?, ?, ?, ?, ?)""",
            (
                child_id,
                trade.get("strategy"),
                trade.get("strategy_id"),
                trade.get("asset"),
                trade.get("symbol"),
                direction,
                entry,
                entry,
                fill,
                fill,
                round(booked_close_qty, 8),
                trade.get("risk_pct"),
                leverage,
                round(pnl_usd, 4),
                round(pnl_pct, 6),
                round(pnl_usd, 4),
                str(trade.get("execution_type") or "paper"),
                json.dumps(child_signal_data),
                trade.get("opened_at"),
                closed_at,
                trade.get("fill_entry_price"),
                fill,
                trade.get("book"),
            ),
        )

        # Keep the full confirmed residual, even when it is below eight decimals.
        from forven.portfolio.sizing import decimal

        residual_size = float(max(decimal(size) - decimal(booked_close_qty), 0))
        # Shrink the parent and append an audit entry. The parent's `source` is left
        # untouched: a partial close does not hand the residual to the operator (use
        # Pause for that) — the strategy keeps managing what's left. A live position's
        # resting reduce-only stop is sized at-or-above the residual, so it still
        # protects the smaller position (reduce-only can't exceed it).
        audit = parent_sd.get("partial_closes")
        audit = list(audit) if isinstance(audit, list) else []
        audit.append(
            {
                "child_id": child_id,
                "qty": booked_close_qty,
                "requested_qty": close_qty,
                "exit_price": fill,
                "pnl_usd": round(pnl_usd, 4),
                "at": closed_at,
            }
        )
        parent_sd["partial_closes"] = audit
        conn.execute(
            "UPDATE trades SET size = ?, signal_data = ? WHERE id = ?",
            (residual_size, json.dumps(parent_sd), parent_id),
        )


def _live_reduce(trade: dict, close_qty: float) -> tuple[float, float] | maker_close.Confirmation | None:
    """Reduce a live position and return confirmed ``(price, filled_size)``.

    Ambiguous and unfilled responses are left for reconciliation so an operator
    retry cannot double-book an exchange outcome that was never confirmed.
    """
    _check_exit_pending(trade)
    asset = str(trade.get("asset") or "").strip().upper()
    direction = _normalize_trade_direction(trade.get("direction"))
    close_side = "sell" if direction == "long" else "buy"
    testnet = _live_testnet()
    vault = _live_vault_for_trade(trade)
    from forven import live_netting
    from forven.exchange.hyperliquid import close_position

    from forven.db import get_db_best_effort
    from forven.portfolio.timeline import exit_start, exit_report

    _recheck_before_action(trade)
    exit_requested = exit_start(testnet, asset)
    try:
        if live_netting.active_for(vault):
            result = live_netting.close_position(
                asset, close_qty, close_side, testnet=testnet, trade_id=str(trade["id"]),
                lot_size=float(trade["size"]),
            )
        else:
            result = close_position(
                asset, close_qty, close_side, testnet=testnet, vault_address=vault,
                close_lot=(str(trade["id"]), float(trade["size"])),
            )
    except Exception as exc:  # noqa: BLE001
        exit_report(get_db_best_effort, str(trade["id"]), exit_requested, None, "unknown", close_qty)
        raise _uncertain_close(str(trade["id"]), "manual_partial_close", close_qty) from exc
    if not isinstance(result, dict):
        result = {}
    if result.get("error"):
        exit_report(get_db_best_effort, str(trade["id"]), exit_requested, None, "unknown", close_qty)
        if result.get("execution_mode") == "maker_unconfirmed":
            return None
        raise _uncertain_close(str(trade["id"]), "manual_partial_close", close_qty)
    receipt = parse_close_receipt(result, close_qty)
    exit_report(get_db_best_effort, str(trade["id"]), exit_requested, result, receipt.outcome, close_qty)
    if receipt.outcome in {"unknown", "unfilled"} or receipt.fill_price is None or not receipt.filled_size:
        mark_trade_pending_close_reconcile(
            str(trade["id"]),
            signal_exit_price=_coerce_optional_float(result.get("mid")),
            close_reason="manual_partial_close",
            close_price_source="manual_partial_close_requested",
            requested_at=_iso_now(),
            extra_signal_data={
                "close_execution_outcome": receipt.outcome,
                "close_requested_size": close_qty,
                "close_filled_size": receipt.filled_size,
            },
        )
        return None
    return maker_close.manual_fill(result) or (float(receipt.fill_price), float(receipt.filled_size))


# --------------------------------------------------------------------------- #
# Open
# --------------------------------------------------------------------------- #
def open_manual_position(
    session_id: str,
    direction: str,
    size: float | None = None,
    risk_pct: float | None = None,
    leverage: float = 1.0,
    stop_loss_price: float | None = None,
    take_profit_price: float | None = None,
    idempotency_key: str | None = None,
) -> dict:
    """Open a brand-new position by hand (paper: local; live: real market order)."""
    session = _resolve_action_session(session_id)
    if _session_open_position(session) is not None:
        raise HTTPException(status_code=409, detail="A position is already open for this session.")

    if str(direction).strip().lower() not in {"long", "short", "buy", "sell", "b", "s"}:
        raise HTTPException(status_code=400, detail="Choose a long or short position.")
    norm_dir = _normalize_trade_direction(direction)
    strategy_id = str(session.get("strategy_id") or "").strip()
    if not strategy_id:
        raise HTTPException(status_code=400, detail="Session has no strategy id.")
    symbol = str(session.get("symbol") or "").strip().upper()
    asset = trading_domain._normalize_asset_key(symbol) or symbol.split("/", 1)[0]

    size = _manual_number(size, "Size")
    risk_pct = _manual_number(risk_pct, "Risk percentage", maximum=100)
    lev = _manual_number(leverage, "Leverage", maximum=50) or 1.0
    sl = _manual_number(stop_loss_price, "Stop loss")
    tp = _manual_number(take_profit_price, "Take profit")
    mid = _fresh_manual_mark(session)
    if sl is not None and sl > 0:
        _validate_protective_level("stop_loss", sl, mid, norm_dir)
    if tp is not None and tp > 0:
        _validate_protective_level("take_profit", tp, mid, norm_dir)

    verify_review_target(live=_session_is_live(session))
    if _session_is_live(session):
        pending = _live_open(
            session_id, strategy_id, asset, norm_dir, reference_price=mid,
            size=size, risk_pct=risk_pct, leverage=lev,
            stop_loss_price=sl, take_profit_price=tp,
            idempotency_key=idempotency_key,
        )
        return {**_refresh(session_id), **(pending or {})}

    # ── Paper open ──
    resolved_size = _coerce_optional_float(size)
    resolved_risk_pct = _coerce_optional_float(risk_pct)
    sizing_meta = None
    if resolved_size is None or resolved_size <= 0:
        if resolved_risk_pct is None or resolved_risk_pct <= 0:
            raise HTTPException(status_code=400, detail="Provide size>0 or risk_pct in (0,100].")
        # Size via the SHARED sizing mirror (forven.strategies.sizing) — the same
        # fraction math the kernel/auto path uses — so a manual open is consistent
        # with how the engine would size it: risk risk_pct of equity over the stop.
        from forven.strategies import sizing as _sizing

        equity = _coerce_optional_float(session.get("capital")) or _INITIAL_PAPER_CAPITAL
        risk_frac = resolved_risk_pct / 100.0
        stop_dist_pct = (abs(mid - sl) / mid) if (sl and sl > 0 and mid) else None
        ec = _sizing.default_controls(risk_frac)
        size_fraction = _sizing.size_fraction(ec, stop_dist_pct, leverage=lev, initial_capital=equity)
        resolved_size = round(_sizing.position_units(equity=equity, size_fraction=size_fraction, leverage=lev, entry_price=mid), 6)
        sizing_meta = {
            "method": "fraction_mirror", "size_fraction": round(float(size_fraction), 8),
            "units": resolved_size, "portfolio_equity": round(float(equity), 4),
            "leverage": lev, "stop_distance_pct": (round(float(stop_dist_pct), 8) if stop_dist_pct else None),
            "risk_pct": resolved_risk_pct, "mirror_sized": True,
        }
    if resolved_size is None or not math.isfinite(resolved_size) or resolved_size <= 0:
        raise HTTPException(status_code=400, detail="Position size must be finite and positive.")

    signal_data: dict = {"source": "manual", "opened_manually_at": _iso_now()}
    if sl is not None and sl > 0:
        signal_data["stop_loss_price"] = float(sl)
        signal_data["stop_loss_source"] = "manual"
    if tp is not None and tp > 0:
        signal_data["take_profit_price"] = float(tp)
        signal_data["take_profit_source"] = "manual"
    if sizing_meta:
        signal_data["manual_sizing"] = sizing_meta

    _recheck_open_target(session_id, strategy_id, asset, live=False)
    trade_id = _open_trade_db_safe(
        strategy_id=strategy_id, asset=asset, direction=norm_dir, entry=mid,
        size=float(resolved_size), risk_pct=float((resolved_risk_pct or 0.0) / 100.0),
        leverage=lev, signal_data=signal_data, execution_type="paper",
    )
    log.info("Manual paper open %s %s %s size=%s @ %s", trade_id, norm_dir, asset, resolved_size, mid)
    return _refresh(session_id)


def _assert_live_open_bounds(
    strategy_id: str, asset: str, direction: str, *, size: float, ref_price: float, stop_price: float,
    book: str | None, testnet: bool, exclude_trade_ids: set[str] | None = None, context: str = "",
    leverage: float | None = None, take_profit: float | None = None,
    risk_fraction: float | None = None, ticket_usd: str | None = None, request_id: str | None = None,
) -> None:
    """ORDER-BOUND-1: the three money bounds every REAL open must satisfy.

    The LIVE-CLAMP-1 loss-at-stop cap, the operator's typed GO-LIVE notional
    ceiling and the account portfolio budget — the same trio
    ``scanner._execute_direct`` runs at its order choke point, off the same
    real-equity resolver. Raises HTTPException(409) on the first refusal;
    returns None when the order is admitted. Real capital only: sim and testnet
    carry no risk (identical scoping to _execute_direct's backstop).

    Extracted so ``flip_position`` can PRE-FLIGHT these bounds BEFORE its close
    leg. Running them only inside ``_live_open`` meant a flip closed the
    position and THEN 409'd, stranding the account FLAT — the exact invariant
    flip_position's own comment says it preserves (gates block opens, never
    closes).

    ``exclude_trade_ids`` drops rows the caller is retiring in the same
    operation (the flip's outgoing position, which ``_live_close_trade`` may
    leave OPEN pending close-reconcile) so the pre-flight and the backstop
    inside ``_live_open`` evaluate the same "book + this order" figure instead
    of counting the old position against its own replacement."""
    from forven.sim.clock import is_sim_active as _is_sim_active

    if testnet or _is_sim_active():
        return

    from forven.scanner import _get_real_account_equity

    real_equity = _get_real_account_equity()
    ok, why = risk_mod.check_live_loss_at_stop(
        size=float(size), price=float(ref_price),
        stop_loss=float(stop_price), equity=real_equity,
    )
    if not ok:
        raise HTTPException(status_code=409, detail=f"{context}Blocked by risk clamp: {why}")
    add_notional = float(size) * float(ref_price)
    add_risk = abs(float(ref_price) - float(stop_price)) * float(size)
    ok, why = risk_mod.check_live_strategy_ceiling(strategy_id, add_notional)
    if not ok:
        raise HTTPException(status_code=409, detail=f"{context}Blocked by go-live ceiling: {why}")
    ok, why = risk_mod.check_live_portfolio_budget(
        asset, direction, add_risk_usd=add_risk, add_notional_usd=add_notional,
        equity=real_equity, book=book, exclude_trade_ids=exclude_trade_ids,
        leverage=leverage,
    )
    if not ok:
        raise HTTPException(status_code=409, detail=f"{context}Blocked by portfolio budget: {why}")

    from forven.db import get_db_best_effort
    from forven.portfolio.guards import entry_hold

    if hold := entry_hold(get_db_best_effort, exclude=exclude_trade_ids or ()):
        raise HTTPException(status_code=409, detail=f"{context}{hold}. Reconcile live positions first.")

    import time

    from forven import daemon, live_netting
    from forven.exchange.hyperliquid import strict_bound
    from forven.portfolio.book import current_equity
    from forven.portfolio.sizing import positive

    try:
        vault = books_mod.book_address(book)
        netted = live_netting.active_for(vault)
        scope = daemon.account_scope(testnet)
        with get_db_best_effort() as conn:
            verified = current_equity(conn, network="mainnet", account_scope=scope,
                                      now_ms=time.time_ns()//1_000_000, netted=netted)
        if verified != positive(real_equity):
            raise ValueError("equity_changed")
        bound = strict_bound(
            trade_id="preflight", strategy_id=strategy_id, asset=asset, direction=direction, units=size,
            reference=ref_price, stop=stop_price, testnet=testnet, vault=vault,
            netted=netted, manual=True, take_profit=take_profit,
        )
        if risk_fraction is not None and bound.adverse_risk > positive(risk_fraction) * verified:
            raise ValueError("allocation_exceeded")
        if ticket_usd is not None and bound.adverse_risk > positive(ticket_usd):
            raise ValueError("ticket_budget_exceeded")
        if request_id:
            from forven.portfolio.guards import entry_identity

            event = entry_identity(
                account=bound.account_tag, strategy=strategy_id, asset=asset, side=direction,
                data={"source": "manual", "manual_open_idempotency_key": request_id},
                now_ms=time.time_ns() // 1_000_000,
            )
            with get_db_best_effort() as conn:
                if conn.execute("SELECT 1 FROM portfolio_strict_intents WHERE event_key=?", (event,)).fetchone():
                    raise ValueError("entry_event_already_claimed")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=f"{context}Order bounds unavailable ({exc}).") from exc
    except Exception as exc:
        raise HTTPException(status_code=409, detail=f"{context}Cannot verify the order bounds.") from exc
    for passed, detail in (
        risk_mod.check_live_loss_at_stop(
            size=size, price=float(bound.worst_price), stop_loss=float(bound.stop), equity=real_equity,
        ),
        risk_mod.check_live_strategy_ceiling(strategy_id, float(bound.valuation)),
        risk_mod.check_live_portfolio_budget(
            asset, direction, add_risk_usd=float(bound.adverse_risk), add_notional_usd=float(bound.valuation),
            equity=real_equity, book=book, exclude_trade_ids=exclude_trade_ids, leverage=leverage, require_mainnet=True,
        ),
    ):
        if not passed:
            raise HTTPException(status_code=409, detail=f"{context}Blocked at the IOC limit: {detail}")


def _size_manual_risk(
    asset: str,
    direction: str,
    equity: float,
    risk_fraction: float,
    reference: float,
    stop: float,
    leverage: float,
) -> tuple[float, str]:
    """A percentage ticket fixes a maximum loss, never an exact number of lots."""
    from forven.exchange import hyperliquid as hl
    from forven.portfolio.sizing import bounded_units, fmt, positive
    from forven.scanner import _live_size_step

    try:
        url = hl.constants.MAINNET_API_URL
        step = positive(_live_size_step(asset, url))
        worst, upper = hl.entry_prices(asset, reference, buy=direction == "long", url=url)
        risk = positive(equity) * positive(risk_fraction)
        quantity = bounded_units(
            risk_usd=risk,
            worst=positive(worst),
            upper=positive(upper),
            stop=positive(hl.round_to_tick(stop, asset, url)),
            step=step,
            notional_usd=positive(equity) * positive(leverage),
        )
        if quantity <= 0 or positive(float(quantity)) != quantity:
            raise ValueError("lot_unavailable")
        return float(quantity), fmt(risk)
    except Exception as exc:
        raise HTTPException(
            status_code=409, detail="Cannot fit a verified lot into the requested risk."
        ) from exc


def _live_open(
    session_id: str, strategy_id: str, asset: str, direction: str, *, size: float | None,
    risk_pct: float | None, leverage: float, stop_loss_price: float | None,
    take_profit_price: float | None, reference_price: float, idempotency_key: str | None = None,
    exclude_trade_ids: set[str] | None = None,
) -> dict | None:
    """Reserve a manual live order and its risk before submitting to the routed account."""
    risk_fraction = None
    parsed_risk = _coerce_optional_float(risk_pct)
    if parsed_risk is not None and parsed_risk > 0:
        risk_fraction = parsed_risk / 100.0

    # Route the new position to its direction book (Approach C sub-account). With
    # books disabled this is ("main", None) -> master wallet (legacy). In long-only
    # mode a short open is skipped with an operator-facing reason.
    book, skip_reason = books_mod.resolve_open_book(direction)
    if skip_reason:
        raise HTTPException(status_code=409, detail=skip_reason)
    vault = books_mod.book_address(book)

    # Gate: opening a NEW live position respects the risk gates (kill-switch / daily
    # loss / margin), scoped to the routed book. Closing/reducing is never gated.
    allowed, allocated_risk, reason = risk_mod.can_open(
        asset, direction, strategy_id, risk_fraction, execution_type="live", book=book
    )
    if not allowed:
        raise HTTPException(status_code=409, detail=f"Blocked by risk gate: {reason}")

    # RISK-3: a real live position MUST carry a protective stop. The automated
    # engine refuses a stopless open (_execute_direct raises "refusing to open
    # without a protective stop"); a hand-opened naked live position is an
    # unbounded-loss hole, so refuse it here too instead of placing a bare
    # market_order with stop_loss_price=None. (Checked after the risk gate so the
    # kill-switch / long-only / halt blocks still take precedence.)
    _parsed_stop = _coerce_optional_float(stop_loss_price)
    if _parsed_stop is None or not math.isfinite(_parsed_stop) or _parsed_stop <= 0:
        raise HTTPException(status_code=400, detail="A live position requires a protective stop_loss_price.")
    allocation = _coerce_optional_float(allocated_risk)
    if (isinstance(allocated_risk, bool) or allocation is None
            or not math.isfinite(allocation) or allocation <= 0):
        raise HTTPException(status_code=409, detail="No risk budget is available for this position.")

    testnet = _live_testnet()
    from forven.exchange.hyperliquid import get_account_value, market_order, set_leverage

    from forven.sim.clock import is_sim_active as _is_sim_active

    ticket_usd = None
    normalized_idempotency_key = str(idempotency_key or "").strip() or None
    reserved_risk = min(allocation, risk_fraction) if risk_fraction else allocation
    resolved_size = _coerce_optional_float(size)
    if resolved_size is None or resolved_size <= 0:
        if risk_fraction is None:
            raise HTTPException(status_code=400, detail="Provide size>0 or risk_pct in (0,100].")
        # can_open can reduce the requested risk. A zero allocation cannot
        # authorize a fallback to the larger value entered on the ticket.
        try:
            account = get_account_value(testnet=testnet, require_connection=True, account_address=vault)
        except Exception:
            raise HTTPException(status_code=502, detail="Unable to verify the selected wallet balance.") from None
        raw = account.get("accountValue") if isinstance(account, dict) else None
        equity = _coerce_optional_float(raw)
        if (isinstance(raw, bool) or equity is None or not math.isfinite(equity) or equity <= 0
                or account.get("source") != "exchange" or account.get("degraded", False) is not False):
            raise HTTPException(status_code=502, detail="Percentage sizing needs a current, positive wallet balance.")
        verify_review_target(live=True)
        reference_price = _fresh_manual_mark(_resolve_session(session_id))
        if not testnet and not _is_sim_active():
            if reserved_risk < risk_fraction:
                raise HTTPException(status_code=409, detail="Available risk has changed. Review a smaller ticket.")
            resolved_size, ticket_usd = _size_manual_risk(
                asset, direction, equity, reserved_risk, reference_price, _parsed_stop, leverage,
            )
        else:
            resolved_size, _ = risk_mod.calculate_position_size(
                asset=asset, direction=direction, entry_price=reference_price,
                stop_loss_price=stop_loss_price, account_equity=equity,
                risk_pct=reserved_risk, leverage=leverage,
            )
    if resolved_size is None or not math.isfinite(resolved_size) or resolved_size <= 0:
        raise HTTPException(status_code=400, detail="Position size must be finite and positive.")

    # H8 (RISK-3): re-assert the trading halt at EXECUTION time. can_open checked it
    # above, but the kill-switch / daily-loss halt may have fired in the window
    # since — the automated _execute_direct path does the same re-assert.
    _halt_ok, _halt_reason = risk_mod.is_trading_allowed()
    if not _halt_ok:
        raise HTTPException(status_code=409, detail=f"Trading halted — {_halt_reason}")

    # ORDER-BOUND-1: this function places its own hyperliquid.market_order and so
    # never passes through scanner._execute_direct — which means LIVE-CLAMP-1, the
    # account portfolio budget and the operator's typed GO-LIVE ceiling ALL used to
    # be skipped for a hand-opened live position. Worse, an explicit `size` leaves
    # risk_fraction None, so can_open above substituted per_strategy_max and never
    # saw the submitted size at all: a manual open was the one unbounded real order
    # in the system. Run the same three bounds the automated path runs, off the same
    # real-equity resolver, before any exchange call. flip_position PRE-FLIGHTS the
    # same helper before its close leg, so this call is the backstop for it, not the
    # first look. The sim/testnet skip is repeated here purely so the exempt paths
    # do not pay for a mark fetch the bounds would discard.

    if not testnet and not _is_sim_active():
        reference_price = _fresh_manual_mark(_resolve_session(session_id))
        _assert_live_open_bounds(
            strategy_id, asset, direction,
            size=float(resolved_size), ref_price=reference_price,
            stop_price=float(_parsed_stop), book=book, testnet=testnet,
            exclude_trade_ids=exclude_trade_ids, leverage=leverage, take_profit=take_profit_price,
            risk_fraction=reserved_risk, ticket_usd=ticket_usd, request_id=normalized_idempotency_key,
        )

    if not math.isfinite(reference_price) or reference_price <= 0:
        raise HTTPException(status_code=409, detail="Check the current market price before opening a live position.")
    _validate_protective_level("stop_loss", _parsed_stop, reference_price, direction)
    if take_profit_price is not None:
        _validate_protective_level("take_profit", take_profit_price, reference_price, direction)
    _recheck_open_target(session_id, strategy_id, asset, live=True, flipping=bool(exclude_trade_ids))
    side = "buy" if direction == "long" else "sell"
    if not normalized_idempotency_key and not testnet and not _is_sim_active():
        raise HTTPException(status_code=422, detail="A mainnet opening order requires an Idempotency-Key.")
    if normalized_idempotency_key and len(normalized_idempotency_key) > 160:
        raise HTTPException(status_code=422, detail="The request ID exceeds 160 characters.")
    # NETTING-1: through the engine the entry carries no stop/target order of its
    # own. Forven enforces the levels and the coin keeps one disaster stop.
    from forven import live_netting

    netted = live_netting.active_for(vault)
    _recheck_open_target(session_id, strategy_id, asset, live=True, flipping=bool(exclude_trade_ids))
    from forven.scanner import (
        _fail_unfilled_open_trade, _pause_after_live_fill_persistence_failure, _persist_live_entry_fill,
    )

    signal = {
        "source": "manual", "opened_manually_at": _iso_now(),
        "entry_finalization_state": "order_pending", "requested_size": float(resolved_size),
        "stop_loss_price": _parsed_stop, "stop_loss_source": "manual",
        "exchange_stop_requested": not netted,
    }
    if normalized_idempotency_key:
        signal["manual_open_idempotency_key"] = normalized_idempotency_key
    if netted:
        signal["netting"] = True
        signal["netting_account"] = live_netting._stop_account(testnet)
    if take_profit_price is not None:
        signal.update(take_profit_price=take_profit_price, take_profit_source="manual")
    if ticket_usd is not None:
        signal["manual_risk_budget_usd"] = ticket_usd
    from forven.portfolio import binding

    try:
        trade_id = risk_mod.bind_position(
            lambda conn: _open_trade_db_safe(
                strategy_id=strategy_id, asset=asset, direction=direction, entry=reference_price,
                size=float(resolved_size), risk_pct=reserved_risk, leverage=leverage,
                signal_data=signal, execution_type="live", book=book, _conn=conn,
            ),
            lambda tid, conn: risk_mod.register(
                tid, asset, direction, strategy_id, reserved_risk, reference_price,
                execution_type="live", book=book, _conn=conn,
            ),
        )
    except binding.RegistrationFailure as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    entry_options = {}
    try:
        # An operator can halt trading or switch the account while the local
        # reservation is being written. Recheck before the first order attempt.
        verify_review_target(live=True)
        if reviewed_session.get() is not None:
            _resolve_action_session(session_id)
        allowed, reason = risk_mod.is_trading_allowed()
        if not allowed:
            raise HTTPException(status_code=409, detail=f"Trading halted — {reason}")
        if not testnet and not _is_sim_active():
            from forven.exchange.hyperliquid import strict_bound
            from forven.exchange.risk import recheck_entry as recheck

            entry_options["entry_bound"] = strict_bound(
                trade_id=trade_id, strategy_id=strategy_id, asset=asset, direction=direction,
                units=resolved_size, reference=reference_price, stop=_parsed_stop, testnet=testnet,
                vault=vault, netted=netted, manual=True, take_profit=take_profit_price,
                manual_request=normalized_idempotency_key,
            )
            try:
                recheck(entry_options["entry_bound"], (
                    f"manual-open:{normalized_idempotency_key}" if normalized_idempotency_key else f"{trade_id}:open"
                ))
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=f"Entry authorization changed ({exc}).") from exc
        try:
            leverage_result = set_leverage(
                asset, float(leverage), testnet=testnet, vault_address=vault, **entry_options,
            )
        except risk_mod.SubmissionPending:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"Could not set exchange leverage: {exc}") from exc
        if entry_options and (not isinstance(leverage_result, dict) or leverage_result.get("status") != "ok"):
            raise HTTPException(status_code=502, detail="The exchange did not confirm leverage.")
        if isinstance(leverage_result, dict) and leverage_result.get("error"):
            raise HTTPException(
                status_code=502,
                detail=f"Could not set exchange leverage: {leverage_result.get('error')}",
            )
        verify_review_target(live=True)
        if reviewed_account.get() is not None or reviewed_session.get() is not None:
            # Our provisional row is already visible. Re-read the reviewed
            # identity here without treating that row as a second position.
            fresh_session = _resolve_action_session(session_id)
            symbol = str(fresh_session.get("symbol") or "").strip().upper()
            if (fresh_session.get("strategy_id") != strategy_id or not _session_is_live(fresh_session)
                    or (trading_domain._normalize_asset_key(symbol) or symbol.split("/", 1)[0]) != asset):
                raise HTTPException(status_code=409, detail="The strategy changed. Refresh and review the action again.")
        allowed, reason = risk_mod.is_trading_allowed()
        if not allowed:
            raise HTTPException(status_code=409, detail=f"Trading halted — {reason}")
    except risk_mod.SubmissionPending as exc:
        raise HTTPException(status_code=409, detail="Entry already claimed. Reconcile the original order.") from exc
    except Exception as exc:
        reason = "Live risk registration failed. Check Diagnostics before retrying."
        if entry_options:
            risk_mod.confirm_entry_refusal(entry_options["entry_bound"])
        _fail_unfilled_open_trade(trade_id, str(exc.detail) if isinstance(exc, HTTPException) else reason)
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(status_code=502, detail=reason) from exc

    warning = f"Entry {trade_id} is unconfirmed. Wait for reconciliation before retrying."
    try:
        if netted:
            result = live_netting.market_order(
                asset, side, float(resolved_size), testnet=testnet,
                idempotency_key=(
                    f"manual-open:{normalized_idempotency_key}"
                    if normalized_idempotency_key
                    else f"{trade_id}:open"
                ),
                **entry_options,
            )
        else:
            result = market_order(
                asset, side, float(resolved_size),
                stop_loss_price=stop_loss_price, take_profit_price=take_profit_price,
                testnet=testnet, vault_address=vault,
                idempotency_key=(
                    f"manual-open:{normalized_idempotency_key}"
                    if normalized_idempotency_key
                    else f"{trade_id}:open"
                ),
                **entry_options,
            )
    except Exception as exc:
        result = exc
    refusal = definitive_open_refusal(result)
    if refusal:
        if entry_options:
            risk_mod.confirm_entry_refusal(entry_options["entry_bound"])
        _fail_unfilled_open_trade(trade_id, refusal)
        raise HTTPException(status_code=502, detail=refusal)
    if not isinstance(result, dict) or result.get("error"):
        confirm_live_entry(trade_id, error=warning)
        raise HTTPException(status_code=502, detail=warning)

    receipt = parse_open_receipt(result, float(resolved_size), netting=netted)
    entry_oid = result.get("entry_order_id") or result.get("order_id")
    stop_oid = result.get("stop_order_id")
    tp_oid = result.get("take_profit_order_id")
    updates = {}
    if result.get("portfolio_execution"):
        from forven.portfolio.execution import clean_receipt

        updates["portfolio_execution"] = clean_receipt(result["portfolio_execution"])
    if entry_oid is not None:
        updates.update(entry_exchange_order_id=str(entry_oid), exchange_order_id=str(entry_oid))
    if stop_oid is not None:
        updates["exchange_stop_order_id"] = str(stop_oid)
    if tp_oid is not None:
        updates["exchange_take_profit_order_id"] = str(tp_oid)
    if netted and result.get("netting_fill_price_estimated"):
        updates["netting_fill_price_estimated"] = True
    if receipt is None:
        estimate = _coerce_optional_float(result.get("entry_price"))
        if estimate is not None and math.isfinite(estimate):
            updates["open_fill_unconfirmed_price"] = estimate
    try:
        if updates:
            _update_open_trade_signal_data(trade_id=trade_id, updates=updates)
    except Exception as exc:
        if receipt and not netted:
            _recover_unpersisted_manual_entry(
                asset=asset, direction=direction, size=receipt[1], stop_loss_price=_parsed_stop,
                entry_oid=entry_oid, stop_oid=stop_oid, testnet=testnet, vault=vault, reason=str(exc),
            )
        else:
            _pause_after_live_fill_persistence_failure(
                trade_id=trade_id, asset=asset, direction=direction, error="manual receipt could not be saved",
            )
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(status_code=502, detail=warning) from exc

    if receipt:
        fill, filled_size = receipt
        if not _persist_live_entry_fill(
            trade_id=trade_id, fill_price=fill, signal_price=reference_price,
            exchange_order_id=str(entry_oid) if entry_oid is not None else None,
            filled_size=filled_size, mark_price=result.get("mid"),
        ):
            _pause_after_live_fill_persistence_failure(
                trade_id=trade_id, asset=asset, direction=direction,
                error="manual live entry fill metadata could not be committed",
            )
            _update_open_trade_signal_data(trade_id, {"fill_persistence_failed": True})

    confirmed = confirm_live_entry(trade_id)
    failed_legs = result.get("protective_leg_failed") or []
    if receipt and failed_legs and not netted and not _is_sim_active():
        _arm_failed_protective_legs(
            trade_id, asset, direction, receipt[1], failed_legs,
            stop_loss_price=stop_loss_price, take_profit_price=take_profit_price,
            testnet=testnet, vault=vault,
        )
        state = parse_trade_signal_data((_load_open_trade_row(trade_id) or {}).get("signal_data"))
        if state.get("protective_stop_unarmed"):
            warning = f"Entry {trade_id} has no confirmed stop. Check the venue now and wait for reconciliation."
            confirmed = None
    if netted:
        live_netting.after_fill(asset, testnet=testnet)
    if confirmed is None:
        return {"pending_open_reconcile": True, "warning": warning}
    log.info("Manual LIVE open %s %s %s size=%s @ %s", trade_id, direction, asset, confirmed[1], confirmed[0])
    return None


def _recover_unpersisted_manual_entry(
    *,
    asset: str,
    direction: str,
    size: float,
    stop_loss_price: float,
    entry_oid,
    stop_oid,
    testnet: bool,
    vault: str | None,
    reason: str,
) -> None:
    """Pause new opens and best-effort protect an entry missing local ownership."""
    recovery_id = f"manual-unpersisted:{entry_oid or asset}"
    stop_detail = f"existing stop order {stop_oid}" if stop_oid is not None else "stop status unknown"
    if stop_oid is None:
        try:
            from forven.exchange.hyperliquid import place_protective_stop

            kwargs: dict = {"testnet": testnet}
            if vault:
                kwargs["vault_address"] = vault
            stop_result = place_protective_stop(
                asset, direction, size, stop_loss_price, **kwargs
            )
            if isinstance(stop_result, dict) and not stop_result.get("error") and stop_result.get("stop_order_id"):
                stop_detail = f"emergency stop order {stop_result['stop_order_id']} placed"
            else:
                stop_detail = f"emergency stop placement failed: {(stop_result or {}).get('error') if isinstance(stop_result, dict) else stop_result}"
        except Exception as exc:  # noqa: BLE001
            stop_detail = f"emergency stop placement raised: {exc}"

    try:
        from forven.system_pause import set_system_paused

        set_system_paused(True, paused_at=_iso_now())
    except Exception:  # noqa: BLE001
        log.critical("Could not pause after unpersisted manual entry", exc_info=True)

    log.critical(
        "Manual live entry %s %s may have filled but local entry metadata could not be saved; "
        "new opens paused. %s. reason=%s",
        asset,
        direction,
        stop_detail,
        reason,
    )
    try:
        from forven.notifications import emit_notification

        emit_notification(
            "trade_fill_persistence_failed",
            severity="critical",
            source="manual",
            title=f"Manual live entry requires recovery ({asset})",
            summary=(
                f"{asset} {direction} may have filled but the local entry record is incomplete; "
                "new opens were paused."
            ),
            body=f"entry_order={entry_oid}; {stop_detail}; reason={reason}",
            dedupe_key=recovery_id,
        )
    except Exception:  # noqa: BLE001
        log.error("Could not emit unpersisted manual-entry notification", exc_info=True)


def _open_trade_db_safe(
    *, strategy_id, asset, direction, entry, size, risk_pct, leverage, signal_data,
    execution_type, book=None, _conn: sqlite3.Connection | None = None,
) -> str:
    """Open a trade via the canonical path (unique-open index = one-per-asset)."""
    from forven.scanner import _open_trade_db

    try:
        # cross_strategy_dedup=False: every caller here is a MANUAL operator
        # entry (paper control / recovery). A human deliberately duplicating a
        # strategy's bet is intent, not the clone-signal race PORT-DEDUP-1
        # exists to stop — and a recovery re-entry must never be refused
        # because some strategy traded the same asset minutes earlier.
        return _open_trade_db(
            strat_id=strategy_id, asset=asset, direction=direction, entry=entry,
            size=size, risk_pct=risk_pct, leverage=leverage,
            signal_data=signal_data, execution_type=execution_type, book=book,
            cross_strategy_dedup=False, _conn=_conn,
        )
    except Exception as exc:  # noqa: BLE001
        if "idx_trades_unique_open" in str(exc):
            raise HTTPException(
                status_code=409, detail="A position is already open for this strategy/asset."
            ) from exc
        raise HTTPException(status_code=502, detail=f"Failed to open position: {exc}") from exc


# --------------------------------------------------------------------------- #
# Adjust stop-loss / take-profit
# --------------------------------------------------------------------------- #
def adjust_stop_loss(session_id: str, price) -> dict:
    """Set or clear (price=None) the stop-loss. Live: resting reduce-only stop order."""
    session, trade = _resolve_open_trade(session_id)
    return _adjust_protective(session_id, session, trade, "stop_loss", price)


def adjust_take_profit(session_id: str, price) -> dict:
    """Set or clear (price=None) the take-profit. Live: resting reduce-only TP order."""
    session, trade = _resolve_open_trade(session_id)
    return _adjust_protective(session_id, session, trade, "take_profit", price)


_PROTECTIVE_FIELDS = {
    "stop_loss": ("stop_loss_price", "stop_loss_source", "sl_adjusted_at", "exchange_stop_order_id"),
    "take_profit": ("take_profit_price", "take_profit_source", "tp_adjusted_at", "exchange_take_profit_order_id"),
}


def _check_stop_change(trade: dict, proposed: float | None) -> StopAuthorization | Tightening | None:
    """Widening a mainnet stop spends risk. Restoring or tightening one must stay possible."""
    from forven.sim.clock import is_sim_active

    if not _trade_is_live(trade) or is_sim_active() or _live_testnet():
        return
    if proposed is None:
        raise HTTPException(status_code=409, detail="A live position must retain its protective stop.")
    from forven.portfolio.sizing import positive
    from forven.portfolio.protection import stop_price
    from forven.portfolio.stop_change import same_position

    sd = parse_trade_signal_data(trade.get("signal_data"))
    side = _normalize_trade_direction(trade.get("direction"))
    sign = 1 if side == "long" else -1
    current = _coerce_optional_float(stop_price(sd))
    # Check the full replacement, excluding the old charge once. Include
    # additional loss from the current mark when giving back locked profits.
    from forven import daemon
    from forven.db import get_db_best_effort
    from forven.portfolio.book import current_equity
    from forven.portfolio.guards import entry_hold, generation
    from forven.scanner import _get_real_account_equity

    try:
        trade_id = str(trade["id"])
        strategy = str(trade.get("strategy_id") or trade.get("strategy") or "")
        scope = daemon.account_scope(False)
        stop = positive(proposed)
        if not sd.get("netting"):
            from forven.exchange import hyperliquid as hl

            stop = positive(hl.round_to_tick(float(stop), trade["asset"], hl.constants.MAINNET_API_URL))
        if not current or current <= 0 or sign * (stop - positive(current)) >= 0:
            return Tightening(trade_id, scope, stop, bool(sd.get("netting")))
        with get_db_best_effort() as conn:
            from forven.portfolio.book import kv
            from forven.price_snapshot import PRICE_MAX_AGE_SECONDS
            from forven.portfolio.book import timestamp

            conn.execute("BEGIN")
            same_position(conn, trade)
            token = generation(conn, strategy)
            now = int(get_now().timestamp() * 1000)
            equity = current_equity(
                conn, network="mainnet", account_scope=scope, now_ms=now, netted=bool(sd.get("netting"))
            )
            state = kv(conn, "daemon_state")
            checked = timestamp(state.get("last_tick_ts"))
            if not checked or not 0 <= now - checked <= PRICE_MAX_AGE_SECONDS * 1000:
                raise ValueError("stale_mark")
            mark = positive(state["last_prices"][trade["asset"]])
        if hold := entry_hold(get_db_best_effort):
            raise ValueError(hold)
        if not risk_mod.is_trading_allowed()[0]:
            raise ValueError("trading_halted")
        if positive(_get_real_account_equity()) != equity:
            raise ValueError("equity_changed")
        entry = positive(trade.get("fill_entry_price"))
        qty = positive(trade.get("size"))
        charge = qty * max(sign * (entry - stop), sign * (mark - stop))
        if (
            sign * (mark - stop) <= 0
            or charge > positive(risk_mod.resolve_live_per_trade_risk_cap()) * equity
        ):
            raise ValueError("per_trade_cap")
        ok, why = risk_mod.check_live_portfolio_budget(
            trade["asset"],
            side,
            add_risk_usd=float(charge),
            add_notional_usd=float(max(mark, entry) * qty),
            equity=float(equity),
            book=trade.get("book"),
            exclude_trade_ids={trade_id},
            leverage=sd.get("exchange_leverage", trade.get("leverage")),
        )
        if not ok:
            raise HTTPException(status_code=409, detail=f"Stop unchanged. {why}")
        return StopAuthorization(
            trade_id,
            strategy,
            token,
            scope,
            equity,
            mark,
            stop,
            charge,
            positive(current),
            bool(sd.get("netting")),
        )
    except HTTPException:
        raise
    except Exception as exc:
        reason = str(exc) if isinstance(exc, ValueError) else "risk evidence unavailable"
        raise HTTPException(
            status_code=409, detail=f"Stop unchanged. Cannot authorize a wider stop ({reason})."
        ) from exc


def _commit_protective_stop(
    approval: StopAuthorization | Tightening,
    trade: dict,
    *,
    source: str,
    vault: str | None,
) -> None:
    """Install reduce-only protection, commit its risk and only then retire the prior stop."""
    from forven import daemon, live_netting
    from forven.mark_watcher import invalidate_armed_cache
    from forven.portfolio.stop_change import note_cancellation

    sd = parse_trade_signal_data(trade["signal_data"])
    existing = sd.get("exchange_stop_order_id")
    asset = trade["asset"]
    new_oid = None
    updates = {
        "stop_loss_price": float(approval.stop),
        "stop_loss": float(approval.stop),
        "stop_loss_source": source,
        "sl_adjusted_at": _iso_now(),
    }

    def same_wallet() -> bool:
        return (
            not _live_testnet()
            and daemon.account_scope(False) == approval.account
            and _live_vault_for_trade(trade) == vault
            and (
                not approval.netted
                or isinstance(approval, Tightening)
                or live_netting._stop_account(False) == sd.get("netting_account")
            )
        )

    def cancel_or_track(oid: object) -> None:
        try:
            cleared = same_wallet() and _cancel_live_order(asset, oid, vault)
            with get_db_immediate(timeout_seconds=0.5) as conn:
                latest = conn.execute(
                    "SELECT signal_data FROM trades WHERE id=?", (approval.trade_id,)
                ).fetchone()
                if latest:
                    data = parse_trade_signal_data(latest["signal_data"])
                    note_cancellation(data, str(oid), pending=not cleared)
                    conn.execute(
                        "UPDATE trades SET signal_data=? WHERE id=?", (json.dumps(data), approval.trade_id)
                    )
        except Exception:
            log.error(
                "Unverified reduce-only stop after edit on %s. Reconcile before adding risk.",
                approval.trade_id,
                exc_info=True,
            )

    try:
        _recheck_before_action(trade)
        if not same_wallet():
            raise ValueError("account_changed")
        if approval.netted:
            updates["effective_stop_price"] = float(approval.stop)
        else:
            new_oid = _place_live_protective("stop_loss", trade, float(approval.stop), vault)
            if not new_oid or str(new_oid) == str(existing):
                new_oid = None
                raise ValueError("replacement_not_confirmed")
            updates.update(
                exchange_stop_order_id=str(new_oid),
                exchange_stop_requested=True,
                exchange_stop_price=float(approval.stop),
            )
        _recheck_before_action(trade)
        if not same_wallet() or (
            isinstance(approval, StopAuthorization) and not risk_mod.is_trading_allowed()[0]
        ):
            raise ValueError("authorization_changed")
        with get_db_immediate(timeout_seconds=0.5) as conn:
            approval.commit(conn, trade, updates, now_ms=int(get_now().timestamp() * 1000))
    except Exception as exc:
        if new_oid:
            cancel_or_track(new_oid)
        if isinstance(exc, HTTPException):
            raise
        reason = str(exc) if isinstance(exc, ValueError) else "risk evidence unavailable"
        raise HTTPException(
            status_code=409, detail=f"Stop unchanged. Refresh and review ({reason})."
        ) from exc
    if approval.netted:
        invalidate_armed_cache()
        live_netting.after_fill(asset, testnet=False)
    elif existing:
        cancel_or_track(existing)


def _adjust_protective(session_id: str, session: dict, trade: dict, kind: str, price) -> dict:
    price_key, source_key, ts_key, oid_key = _PROTECTIVE_FIELDS[kind]
    parsed = _manual_number(price, kind.replace("_", " ").capitalize())
    trade_id = str(trade["id"])
    direction = _normalize_trade_direction(trade.get("direction"))
    live = _trade_is_live(trade)
    sd = parse_trade_signal_data(trade.get("signal_data"))
    if live and sd.get("netting"):
        # NETTING-1: a netted trade has no resting order of its own. The level is
        # stored and Forven's mark watcher enforces it, as for a paper trade.
        live = False
    existing_oid = sd.get(oid_key)
    vault = _live_vault_for_trade(trade) if live else None
    _recheck_before_action(trade)

    approval = _check_stop_change(trade, parsed) if kind == "stop_loss" else None

    if parsed is None:
        # Clear the level (and cancel the resting exchange order, if live).
        if live and existing_oid and not _cancel_live_order(trade.get("asset"), existing_oid, vault):
            raise HTTPException(
                status_code=502,
                detail=f"Exchange {kind.replace('_', ' ')} cancellation failed; the existing order was kept locally.",
            )
        _update_open_trade_signal_data(
            trade_id, {source_key: "manual", ts_key: _iso_now()}, removals=(price_key, oid_key)
        )
        return _refresh(session_id)

    mid = _paper_mid(session, trade)
    _validate_protective_level(kind, parsed, mid, direction)
    if approval:
        _commit_protective_stop(approval, trade, source="manual", vault=vault)
        return _refresh(session_id)

    updates = {price_key: float(parsed), source_key: "manual", ts_key: _iso_now()}
    if live:
        # PLACE-BEFORE-CANCEL: a rejected replacement must leave the old resting
        # protection intact.  If old-order cancellation fails, retain its id in
        # signal_data so reconciliation can retire it later.
        new_oid = _place_live_protective(kind, trade, float(parsed), vault)
        if new_oid is None:
            raise HTTPException(status_code=502, detail=f"Exchange {kind.replace('_', ' ')} placement returned no order id.")
        updates[oid_key] = str(new_oid)
        if existing_oid and not _cancel_live_order(trade.get("asset"), existing_oid, vault):
            pending_ids = sd.get("protective_cancel_pending_order_ids")
            pending_ids = list(pending_ids) if isinstance(pending_ids, list) else []
            if str(existing_oid) not in pending_ids:
                pending_ids.append(str(existing_oid))
            updates["protective_cancel_pending_order_ids"] = pending_ids
        if kind == "stop_loss":
            updates["exchange_stop_requested"] = True
    _update_open_trade_signal_data(trade_id, updates)
    return _refresh(session_id)


def _cancel_live_order(asset, oid, vault_address: str | None = None) -> bool:
    try:
        from forven.exchange.hyperliquid import cancel_order

        result = cancel_order(str(asset).upper(), int(oid), testnet=_live_testnet(), vault_address=vault_address)
        if isinstance(result, dict) and result.get("error"):
            log.warning("cancel_order(%s, %s) rejected during manual adjust: %s", asset, oid, result.get("error"))
            return False
        return True
    except Exception:  # noqa: BLE001
        log.warning("cancel_order(%s, %s) failed during manual adjust", asset, oid, exc_info=True)
        return False


def _place_live_protective(kind: str, trade: dict, price: float, vault_address: str | None = None):
    asset = str(trade.get("asset") or "").strip().upper()
    direction = _normalize_trade_direction(trade.get("direction"))
    size = abs(_coerce_optional_float(trade.get("size")) or 0.0)
    if size <= 0:
        raise HTTPException(status_code=400, detail="Position has no size to protect.")
    testnet = _live_testnet()
    from forven.exchange.hyperliquid import place_protective_stop, place_take_profit

    placer = place_protective_stop if kind == "stop_loss" else place_take_profit
    try:
        result = placer(asset, direction, size, price, testnet=testnet, vault_address=vault_address)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Exchange {kind} placement failed: {exc}") from exc
    if isinstance(result, dict) and result.get("error"):
        raise HTTPException(status_code=502, detail=str(result["error"]))
    return result.get("stop_order_id") or result.get("take_profit_order_id") or result.get("order_id")


def _arm_failed_protective_legs(
    trade_id: str, asset: str, direction: str, size: float, failed_legs: list,
    *, stop_loss_price: float | None, take_profit_price: float | None,
    testnet: bool, vault: str | None,
) -> None:
    """#4: a bracket entry FILLED but a protective leg was REJECTED
    (result.protective_leg_failed) — the position is open but, for the stop, UNPROTECTED.
    Mirror the scanner's open path: re-arm the failed leg immediately; if the STOP cannot be
    armed, flag it unarmed + queue a reconcile repair and raise a CRITICAL operator alert so a
    hand-opened position is never silently recorded as protected when its stop bounced."""
    from forven.exchange.hyperliquid import place_protective_stop, place_take_profit

    kw: dict = {"testnet": testnet}
    if vault:
        kw["vault_address"] = vault

    if "stop" in failed_legs and stop_loss_price:
        try:
            ps = place_protective_stop(asset, direction, size, float(stop_loss_price), **kw)
        except Exception as exc:  # noqa: BLE001
            ps = {"error": str(exc)}
        if isinstance(ps, dict) and not ps.get("error") and ps.get("stop_order_id"):
            _update_open_trade_signal_data(trade_id, {
                "exchange_stop_order_id": str(ps["stop_order_id"]), "protective_stop_rearmed": True,
            })
        else:
            err = (ps or {}).get("error") if isinstance(ps, dict) else None
            _update_open_trade_signal_data(trade_id, {
                "protective_stop_unarmed": True,
                "pending_open_reconcile": True, "pending_open_reconcile_at": _iso_now(),
            })
            log.error(
                "manual live open %s: entry FILLED but stop leg rejected AND re-arm failed: %s — "
                "reconcile will retry", trade_id, err,
            )
            try:
                from forven.notifications import emit_notification
                emit_notification(
                    "trade_protective_unarmed", severity="critical", source="manual",
                    title=f"Live position temporarily UNPROTECTED ({asset})",
                    summary=f"{asset} {direction} manual entry filled but the protective stop could "
                            "not be armed; reconcile will retry.",
                    body=f"trade={trade_id}: {err}",
                    dedupe_key=f"protective_unarmed:{trade_id}",
                )
            except Exception:
                pass

    if "take_profit" in failed_legs and take_profit_price:
        try:
            tp = place_take_profit(asset, direction, size, float(take_profit_price), **kw)
        except Exception:  # noqa: BLE001
            tp = None
        if isinstance(tp, dict) and not tp.get("error") and tp.get("take_profit_order_id"):
            _update_open_trade_signal_data(trade_id, {
                "exchange_take_profit_order_id": str(tp["take_profit_order_id"]), "protective_tp_rearmed": True,
            })


# --------------------------------------------------------------------------- #
# Flip
# --------------------------------------------------------------------------- #
def flip_position(session_id: str) -> dict:
    """Close the open position and re-open the opposite side at the same size."""
    session, trade = _resolve_open_trade(session_id)
    old_id = str(trade["id"])
    direction = _normalize_trade_direction(trade.get("direction"))
    opposite = "short" if direction == "long" else "long"
    size = abs(_coerce_optional_float(trade.get("size")) or 0.0)
    if not math.isfinite(size) or size <= 0:
        raise HTTPException(status_code=400, detail="Position has no size to flip.")
    leverage = _coerce_optional_float(trade.get("leverage")) or 1.0
    risk_pct = _coerce_optional_float(trade.get("risk_pct")) or 0.0
    strategy_id = str(trade.get("strategy_id") or trade.get("strategy"))
    asset = str(trade.get("asset"))
    live = _trade_is_live(trade)

    if live:
        if (trading_domain._trade_pending_open_reconcile(trade)
                or trading_domain._trade_pending_close_reconcile(trade)):
            raise HTTPException(status_code=409, detail="Wait for reconciliation before reversing this position.")
        # Pre-flight BOTH the routing (long-only short-skip) and the open-side gate
        # BEFORE closing, so neither leaves the position flat (gates/skip block opens,
        # never closes).
        open_book, skip_reason = books_mod.resolve_open_book(opposite)
        if skip_reason:
            raise HTTPException(status_code=409, detail=f"Flip blocked: {skip_reason}")
        allowed, allocation, reason = risk_mod.can_open(
            asset, opposite, strategy_id, None, execution_type="live", book=open_book
        )
        if not allowed:
            raise HTTPException(status_code=409, detail=f"Flip blocked by risk gate: {reason}")
        budget = _coerce_optional_float(allocation)
        if isinstance(allocation, bool) or budget is None or not math.isfinite(budget) or budget <= 0:
            raise HTTPException(status_code=409, detail="Flip blocked. No risk budget is available for the reversal.")
        # _live_open REQUIRES a protective stop (RISK-3): a bare None stop 400s AFTER the
        # close and strands the account FLAT instead of reversing. Derive a re-anchored
        # stop/target for the REVERSED side from the strategy's execution profile at the
        # current mark, computed BEFORE closing — so a non-derivable stop refuses the flip
        # rather than closing and then failing the re-open.
        rev_mark = _fresh_manual_mark(session, trade)
        rev_levels = _profile_levels_for_trade(
            {"entry_price": rev_mark, "direction": opposite, "asset": asset,
             "entry_time": _iso_now(), "created_at": _iso_now()},
            _strategy_execution_controls(strategy_id), _strategy_timeframe(strategy_id),
        )
        rev_stop = _coerce_optional_float(rev_levels.get("stop_loss"))
        if rev_stop is None or not math.isfinite(rev_stop) or rev_stop <= 0:
            raise HTTPException(
                status_code=409,
                detail="Flip blocked: could not derive a protective stop for the reversed "
                       "position; not closing (a live position must carry a stop).",
            )
        if not math.isfinite(rev_mark) or rev_mark <= 0:
            raise HTTPException(status_code=409, detail="Flip blocked. Verify the current market price.")
        _validate_protective_level("stop_loss", rev_stop, rev_mark, opposite)
        rev_target = _manual_number(rev_levels.get("take_profit"), "Reversal target")
        if rev_target is not None:
            _validate_protective_level("take_profit", rev_target, rev_mark, opposite)
        # ORDER-BOUND-1 (same invariant as the stop derivation above): _live_open now
        # also enforces the loss-at-stop clamp, the go-live ceiling and the portfolio
        # budget. Those run AFTER the close on this path, so a refusal there would
        # strand the account FLAT — reachable when the reversed side's profile stop is
        # wider, when the ceiling is below the existing notional, or when the outgoing
        # row is still OPEN pending close-reconcile. Pre-flight them on the REVERSED
        # order here, excluding the position we are about to close so it is not
        # counted against its own replacement.
        _assert_live_open_bounds(
            strategy_id, asset, opposite,
            size=size, ref_price=rev_mark, stop_price=rev_stop,
            book=open_book, testnet=_live_testnet(),
            exclude_trade_ids={old_id}, context="Flip blocked — ", leverage=leverage, take_profit=rev_target,
            risk_fraction=budget, request_id=f"flip:{old_id}",
        )
        pending_close = _live_close_trade(trade, close_reason="manual_flip_close")
        if pending_close:
            return {**_refresh(session_id), **pending_close}
        pending = _live_open(
            session_id, strategy_id, asset, opposite, reference_price=rev_mark,
            size=size, risk_pct=None, leverage=leverage,
            stop_loss_price=rev_stop,
            take_profit_price=rev_target,
            idempotency_key=f"flip:{old_id}",
            exclude_trade_ids={old_id},
        )
        return {**_refresh(session_id), **(pending or {})}

    # ── Paper flip ──
    mid = _fresh_manual_mark(session, trade)
    _recheck_before_action(trade)
    closed = close_trade_record(
        old_id, signal_exit_price=mid, exit_price=mid,
        close_reason="manual_flip_close", close_price_source="manual_market", closed_at=_iso_now(),
        extra_signal_data={"source": "manual", "manually_closed_at": _iso_now(), "manual_flip": True},
    )
    if not closed or not closed.get("updated"):
        raise HTTPException(status_code=502, detail="Failed to close position for flip.")
    _safe_release(old_id)
    new_id = _open_trade_db_safe(
        strategy_id=strategy_id, asset=asset, direction=opposite, entry=mid,
        size=size, risk_pct=float(risk_pct), leverage=leverage,
        signal_data={"source": "manual", "opened_manually_at": _iso_now(), "flipped_from": old_id},
        execution_type="paper",
    )
    log.info("Manual paper flip %s -> %s (%s)", old_id, new_id, opposite)
    return _refresh(session_id)


# --------------------------------------------------------------------------- #
# Pause / resume auto-management (no exchange interaction)
# --------------------------------------------------------------------------- #
def set_manual_pause(session_id: str, paused: bool) -> dict:
    """Pause/resume scanner auto-management for the open position (full detach)."""
    session, trade = _resolve_open_trade(session_id)
    _update_open_trade_signal_data(
        str(trade["id"]),
        {"manual_pause": bool(paused), "manual_pause_set_at": _iso_now()},
    )
    return _refresh(session_id)


# --------------------------------------------------------------------------- #
# Propagate execution-profile edits onto an OPEN position
# When an operator changes a paper/live strategy's execution settings (Save /
# Set-default), the open position's SL/TP/trailing are recomputed from the new
# profile — anchored at the ENTRY price and derived EXACTLY as the kernel places
# them (sizing.entry_stop_dist_pct) — so the immediate apply matches what the next
# scan would refresh to (no fight with auto-management). Paper: signal_data DB
# write. Live: cancel + re-place the resting reduce-only exchange orders.
# --------------------------------------------------------------------------- #
def _strategy_timeframe(strategy_id: str) -> str:
    try:
        with get_db() as conn:
            row = conn.execute("SELECT timeframe FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
        tf = str((dict(row).get("timeframe") if row else "") or "").strip().lower()
        return tf or "1h"
    except Exception:
        return "1h"


def _strategy_execution_controls(strategy_id: str) -> dict:
    """The strategy's normalized execution controls from its stored execution_profile,
    falling back to default_controls() — which always carries DEFAULT_STOP_LOSS_PCT_FLOOR,
    so a protective stop is always derivable (used to re-anchor the reversed side on a flip)."""
    from forven.strategies import sizing as _sizing

    params: dict = {}
    try:
        with get_db() as conn:
            row = conn.execute("SELECT params FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
        raw = dict(row).get("params") if row is not None else None
        if raw:
            params = json.loads(raw) or {}
    except Exception:
        params = {}
    return _sizing.normalize_execution_controls(_sizing.extract_execution_profile(params)) or _sizing.default_controls()


def _atr_at_entry(asset: str, timeframe: str, entry_time, period: int) -> float | None:
    """Wilder ATR at the position's entry bar — matches how the kernel placed the
    stop. Falls back to the latest ATR if the entry bar is outside the fetch window."""
    import pandas as pd

    from forven.market_data import fetch_market_candles
    from forven.strategies.execution_kernel import _compute_atr_series

    try:
        df = fetch_market_candles(asset, bars=max(int(period) * 6, 300), interval=timeframe)
        if df is None or df.empty:
            return None
        atr = _compute_atr_series(df, int(period))
        if entry_time:
            try:
                ts = pd.Timestamp(str(entry_time))
                if ts.tzinfo is None:
                    ts = ts.tz_localize("UTC")
                pos = atr.index.get_indexer([ts], method="nearest")[0]
                if pos >= 0:
                    return float(atr.iloc[pos])
            except Exception:
                pass
        return float(atr.iloc[-1])
    except Exception:
        return None


def _profile_levels_for_trade(trade: dict, ec: dict, timeframe: str) -> dict:
    """The SL/TP/trailing the new execution profile implies for this OPEN position,
    anchored at its ENTRY price (exactly as the kernel places them at entry)."""
    from forven.strategies import sizing as _sizing

    entry = _coerce_optional_float(trade.get("entry_price")) or 0.0
    direction = _normalize_trade_direction(trade.get("direction"))
    sign = -1.0 if direction == "short" else 1.0
    asset = str(trade.get("asset") or "").strip().upper()

    atr_value = None
    if ec.get("sizing_mode") == "atr":
        atr_value = _atr_at_entry(asset, timeframe, trade.get("entry_time") or trade.get("created_at"), ec.get("atr_period", 14))

    stop_dist = _sizing.entry_stop_dist_pct(ec, entry_price=entry, atr_value=atr_value) if entry > 0 else None
    new_sl = None
    if stop_dist is not None and (ec.get("stop_loss_pct") is not None or ec.get("sizing_mode") == "atr"):
        new_sl = round(entry * (1.0 - sign * stop_dist), 8)
    new_tp = None
    if ec.get("take_profit_pct") is not None:
        new_tp = round(entry * (1.0 + sign * float(ec["take_profit_pct"]) / 100.0), 8)
    new_trail = float(ec["trailing_stop_pct"]) if ec.get("trailing_stop_pct") is not None else None
    return {"stop_loss": new_sl, "take_profit": new_tp, "trailing_stop_pct": new_trail}


def _apply_levels_to_open_trade(trade: dict, levels: dict) -> dict:
    """Apply recomputed SL/TP/trailing to one OPEN trade (paper DB / live exchange)."""
    trade_id = str(trade.get("id"))
    asset = str(trade.get("asset") or "").strip().upper()
    direction = _normalize_trade_direction(trade.get("direction"))
    live = _trade_is_live(trade)
    sd = parse_trade_signal_data(trade.get("signal_data"))
    if live and sd.get("netting"):
        live = False  # NETTING-1: levels are stored; Forven enforces them
    vault = _live_vault_for_trade(trade) if live else None

    new_sl = levels.get("stop_loss")
    new_tp = levels.get("take_profit")
    new_trail = levels.get("trailing_stop_pct")
    old_sl = _coerce_optional_float(sd.get("stop_loss_price") if sd.get("stop_loss_price") is not None else sd.get("stop_loss"))
    old_tp = _coerce_optional_float(sd.get("take_profit_price") if sd.get("take_profit_price") is not None else sd.get("take_profit"))

    updates: dict = {}
    if new_sl is not None and new_sl > 0:
        approval = _check_stop_change(trade, new_sl)
        if approval:
            _commit_protective_stop(approval, trade, source="execution_profile", vault=vault)
        applied = approval is None
        if live and not approval:
            old_oid = sd.get("exchange_stop_order_id")
            # PLACE-BEFORE-CANCEL: confirm the NEW resting stop on the exchange BEFORE
            # cancelling the old one. If the replacement is rejected (returns None or raises),
            # KEEP the old stop — never leave the position unprotected on a failed re-place —
            # and surface the failure instead of recording a stop the exchange doesn't have.
            new_oid = None
            try:
                new_oid = _place_live_protective("stop_loss", trade, float(new_sl), vault)
            except HTTPException as exc:
                log.warning("[%s] live stop replace rejected (%s); keeping the existing stop", trade_id, exc.detail)
            if new_oid is None:
                applied = False
                updates["stop_loss_replace_failed"] = True
                updates["stop_loss_replace_failed_at"] = _iso_now()
            else:
                if old_oid:
                    _cancel_live_order(asset, old_oid, vault)
                updates["exchange_stop_order_id"] = str(new_oid)
                updates["exchange_stop_requested"] = True
        if applied:
            updates["stop_loss"] = float(new_sl)
            updates["stop_loss_price"] = float(new_sl)
            updates["stop_loss_source"] = "execution_profile"
            updates["sl_adjusted_at"] = _iso_now()

    if new_tp is not None and new_tp > 0:
        applied_tp = True
        if live:
            old_oid = sd.get("exchange_take_profit_order_id")
            # Same place-before-cancel ordering for the take-profit leg.
            new_oid = None
            try:
                new_oid = _place_live_protective("take_profit", trade, float(new_tp), vault)
            except HTTPException as exc:
                log.warning("[%s] live take-profit replace rejected (%s); keeping the existing TP", trade_id, exc.detail)
            if new_oid is None:
                applied_tp = False
            else:
                if old_oid:
                    _cancel_live_order(asset, old_oid, vault)
                updates["exchange_take_profit_order_id"] = str(new_oid)
        if applied_tp:
            updates["take_profit"] = float(new_tp)
            updates["take_profit_price"] = float(new_tp)
            updates["take_profit_source"] = "execution_profile"
            updates["tp_adjusted_at"] = _iso_now()

    if new_trail is not None and new_trail > 0:
        updates["trailing_stop_pct"] = float(new_trail)

    if updates:
        _update_open_trade_signal_data(trade_id, updates)

    return {
        "trade_id": trade_id, "asset": asset, "direction": direction, "is_live": live,
        "entry_price": _coerce_optional_float(trade.get("entry_price")),
        "stop_loss": {"old": old_sl, "new": new_sl},
        "take_profit": {"old": old_tp, "new": new_tp},
        "trailing_stop_pct": new_trail,
    }


def open_position_summary(strategy_id: str) -> dict:
    """Lightweight 'is this strategy in a trade?' check for the pre-edit warning.
    Returns the open position(s) with current entry/SL/TP so the UI can warn before
    an execution-setting change touches them."""
    from forven.scanner import _get_open_trades

    trades = [t for t in _get_open_trades(strategy_id) if str(t.get("status") or "").upper() == "OPEN"]
    positions = []
    for trade in trades:
        sd = parse_trade_signal_data(trade.get("signal_data"))
        positions.append({
            "trade_id": str(trade.get("id")),
            "asset": str(trade.get("asset") or "").strip().upper(),
            "direction": _normalize_trade_direction(trade.get("direction")),
            "is_live": _trade_is_live(trade),
            "entry_price": _coerce_optional_float(trade.get("entry_price")),
            "stop_loss": _coerce_optional_float(sd.get("stop_loss_price") if sd.get("stop_loss_price") is not None else sd.get("stop_loss")),
            "take_profit": _coerce_optional_float(sd.get("take_profit_price") if sd.get("take_profit_price") is not None else sd.get("take_profit")),
        })
    return {"has_open_position": bool(positions), "count": len(positions), "positions": positions}


def apply_execution_profile_to_open_position(
    strategy_id: str, params: dict, *, actor: str = "ui", paper_only: bool = False,
) -> dict | None:
    """Push the new execution_profile's SL/TP/trailing onto the strategy's OPEN
    position(s). Returns an impact summary, or None if nothing is open. Best-effort:
    a per-trade failure is recorded, never raised, so the param save never fails on a
    downstream exchange hiccup. A paper execution review only authorizes local
    rows, even if a new trade appeared between saving and this follow-up."""
    from forven.scanner import _get_open_trades
    from forven.strategies import sizing as _sizing

    open_trades = [t for t in _get_open_trades(strategy_id) if str(t.get("status") or "").upper() == "OPEN"]
    if paper_only:
        open_trades = [
            trade for trade in open_trades
            if str(trade.get("execution_type") or "").strip().lower() in _PAPER_EXECUTION_TYPES
            and not trade_reached_exchange(trade)
        ]
    if not open_trades:
        return None

    ec = _sizing.normalize_execution_controls(_sizing.extract_execution_profile(params)) or _sizing.default_controls()
    timeframe = _strategy_timeframe(strategy_id)
    positions = []
    for trade in open_trades:
        try:
            levels = _profile_levels_for_trade(trade, ec, timeframe)
            positions.append(_apply_levels_to_open_trade(trade, levels))
        except Exception as exc:  # noqa: BLE001 — never fail the param save on a downstream hiccup
            log.warning("apply execution profile to open trade %s failed: %s", trade.get("id"), exc, exc_info=True)
            positions.append({"trade_id": str(trade.get("id")), "error": str(exc)})
    return {"affected": True, "count": len(positions), "positions": positions}
