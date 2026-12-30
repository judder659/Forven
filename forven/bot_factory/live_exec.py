"""Bot Factory LIVE execution — the sanctioned live path, nothing else.

A live-armed bot places REAL Hyperliquid orders through exactly the same gate
stack as the strategy scanner's kernel live path (_kernel_open_live_trade):

    direction-book routing → can_open (kill-switch / daily-halt / margin /
    one-per-asset / cooldown) → check_live_portfolio_budget (SIZE-CAP-1 /
    BOOK-BUDGET-1 / PORT-1 / CORR-1) → check_live_strategy_ceiling (the per-bot
    GO-LIVE ceiling, REQUIRED for bots) → recorded OPEN + risk registration →
    _execute_direct (halt re-assert, leverage, market order with a MANDATORY
    protective stop; LIQ-1 liquidity guard inside market_order).

Everything fails closed: no equity snapshot, no ceiling, no stop, or any gate
refusal blocks the open. Closes are real reduce-only orders finalized like the
kernel live close (fill-based P&L, protection-order retirement, risk-slot
release); the bot's realized-P&L ledger is credited at the close choke-point
in trade_state.close_trade_record.

By default this module runs in the API process: a live bot asks Forven to
place its orders (bot_writes.live → api_domains.bot_factory.api_bot_live),
which reads the bot's settings from the database and uses Forven's own
exchange keys, so the bot holds none. With FORVEN_BOT_WRITES_VIA_API=0 it runs
inside the bot subprocess instead, with credentials handed over by
manager._build_isolated_env. Scanner/risk state is all DB/KV-backed, so the
gate stack behaves identically in either process.
"""

from __future__ import annotations

import logging
import math
import sqlite3
import time

from forven.bot_factory.performance import finite_metric
from forven.position_caps import PositionCapsUnavailable

logger = logging.getLogger(__name__)

# Hyperliquid rejects perp orders below ~$10 notional. Block a doomed order
# early (with a fund-the-wallet message) instead of sending it and booking a
# FAILED trade row every cycle.
_MIN_LIVE_ORDER_NOTIONAL_USD = 10.0


def pair_to_coin(ticker: str) -> str:
    """Map a bot market-data pair ("BTC/USDT") to the exchange coin ("BTC")."""
    raw = str(ticker or "").strip().upper()
    return raw.split("/", 1)[0] if "/" in raw else raw


def _sl_tp_prices(
    entry: float, direction: str, sl_pct, tp_pct
) -> tuple[float | None, float | None]:
    """Protective stop / take-profit levels from the bot's configured pcts."""
    sgn = -1.0 if direction == "short" else 1.0
    stop = round(entry * (1.0 - sgn * float(sl_pct) / 100.0), 8) if sl_pct else None
    target = round(entry * (1.0 + sgn * float(tp_pct) / 100.0), 8) if tp_pct else None
    return stop, target


def live_ceiling(bot_id: str) -> float | None:
    """Bots require a recorded positive limit, including after a restart."""
    from forven.exchange.risk import get_live_notional_ceilings

    try:
        record = get_live_notional_ceilings().get(f"bot:{bot_id}")
    except PositionCapsUnavailable:
        return None
    value = finite_metric(record.get("ceiling_usd")) if isinstance(record, dict) else None
    return value if value and value > 0 else None


def open_live(
    bot_config: dict,
    *,
    ticker: str,
    direction: str,
    qty: float,
    ref_price: float,
    reasoning: str | None = None,
    size_pct: float = 100.0,
    request_id: str | None = None,
    requested_ms: int | None = None,
) -> tuple[dict | None, str]:
    """Open a REAL position for a bot through the full live gate stack.

    Returns (position_dict, message); position_dict is None when the open was
    blocked or failed, with the reason in message. The position dict mirrors
    the runner's in-memory shape (trade_id / ticker / direction / qty /
    entry_price / stop_loss_price / take_profit_price).
    """
    from forven.bot_factory.live_gate import supports_live_execution
    from forven.db import execute_bot_trade, get_open_bot_positions
    from forven.trade_state import confirm_live_entry
    from forven.exchange import books
    from forven.exchange.risk import (
        can_open,
        check_live_portfolio_budget,
        check_live_strategy_ceiling,
        register,
    )
    from forven.scanner import (
        LiveOpenRefused,
        _book_account_equity,
        _check_order_simulation_scope,
        _execute_direct,
        _get_real_account_equity,
        _opposite_book_would_cross,
        _resolve_hyperliquid_testnet,
        _live_size_step,
        _report_execution_failure,
    )

    bot_id = str(bot_config.get("id") or "")
    sid = f"bot:{bot_id}"
    coin = pair_to_coin(ticker)
    direction = str(direction or "").strip().lower()
    qty, ref_price = finite_metric(qty), finite_metric(ref_price)
    if not coin or not qty or qty <= 0 or not ref_price or ref_price <= 0:
        return None, "blocked: unpriceable order (bad qty/price)"
    requested_pct = finite_metric(size_pct)
    if requested_pct is None or not 1 <= requested_pct <= 100:
        return None, "blocked: choose between 1% and 100% of the allowed position"
    if direction not in {"long", "short"}:
        return None, "blocked: choose a long or short direction"

    sl_pct = finite_metric(bot_config.get("stop_loss_pct"))
    if not sl_pct or not 0 < sl_pct < 100:
        return None, "blocked: live open requires stop_loss_pct above 0 and below 100"
    tp_pct = finite_metric(bot_config.get("take_profit_pct"))
    if bot_config.get("take_profit_pct") is not None and (tp_pct is None or tp_pct <= 0):
        return None, "blocked: invalid take-profit percentage. Review the bot settings."
    stop, target = _sl_tp_prices(ref_price, direction, sl_pct, tp_pct)
    if (not stop or not math.isfinite(stop) or stop <= 0
            or not (stop < ref_price if direction == "long" else stop > ref_price)):
        return None, "blocked: the protective stop rounds to an invalid price. Review stop_loss_pct."
    if target is not None and (not math.isfinite(target) or target <= 0
                               or not (target > ref_price if direction == "long" else target < ref_price)):
        return None, "blocked: the target rounds to an invalid price. Review take_profit_pct."

    # GO-LIVE-1, bot flavor: unlike strategies (where a missing ceiling falls
    # back to the account-wide budget), a bot with no recorded ceiling is
    # BLOCKED — the ceiling is set at arming and is the operator's explicit
    # per-order bound on what this LLM-driven bot may put on.
    try:
        if not live_ceiling(bot_id):
            return None, "blocked: no go-live notional ceiling recorded for this bot"
    except Exception as exc:
        return None, f"blocked: cannot verify go-live ceiling ({exc})"

    if not supports_live_execution(bot_config):
        return None, "blocked: this bot type runs on paper only"
    if str(bot_config.get("execution_mode") or "paper").strip().lower() != "live":
        return None, "blocked: this bot is not armed for live orders"
    try:
        _check_order_simulation_scope(sid)
    except LiveOpenRefused as exc:
        return None, f"blocked: {exc}"
    positions = get_open_bot_positions(bot_id)
    if any(p.get("pending_open_reconcile") for p in positions):
        return None, "blocked: wait for the previous live entry to reconcile before opening another position"
    slots = finite_metric(bot_config.get("max_concurrent_positions", 5))
    if not slots or not slots.is_integer() or not 1 <= slots <= 100 or len(positions) >= slots:
        return None, "blocked: no open position slots. Check the bot's position limit."

    # WALLET ROUTING. A bot armed with a dedicated named wallet sends EVERY
    # live order there (capital isolation from the strategy pipeline): both
    # directions live in that one sub-account, so direction-book routing,
    # long-only mode, and the cross-book guard don't apply. Without a wallet,
    # mirror the kernel live path's direction-book routing exactly.
    wallet_label = str(bot_config.get("live_wallet") or "").strip().lower() or None
    books_on = False
    open_book = None
    wallet_equity: float | None = None
    if wallet_label:
        try:
            wallet_addr = books.book_address(wallet_label)
        except Exception as exc:
            return None, f"blocked: wallet registry unavailable ({exc})"
        if not wallet_addr:
            return None, (
                f"blocked: wallet {wallet_label!r} is not registered — refusing to "
                "route a real order to the master wallet (fail closed)"
            )
        open_book = wallet_label
        # A dedicated wallet must budget against ITS OWN funded balance —
        # never the master's. Unreadable balance = no order.
        wallet_equity = finite_metric(_book_account_equity(wallet_addr))
        if not wallet_equity or wallet_equity <= 0:
            return None, (
                f"blocked: wallet {wallet_label!r} balance unavailable or zero — "
                "fund the sub-account (fail closed)"
            )
    else:
        # DIRECTION-BOOKS routing, mirroring the kernel live path: long-only
        # skips shorts, and the M7 cross-book guard defers a crossable entry.
        try:
            books_on = books.books_enabled()
        except Exception:
            return None, "blocked: cannot verify account routing. Check the live wallet settings."
        if books_on:
            open_book, skip_reason = books.resolve_open_book(direction)
            if open_book is None:
                return None, f"blocked: {skip_reason or 'long-only mode (no short book)'}"
            try:
                if books.short_book_available():
                    crosses, cross_reason = _opposite_book_would_cross(coin, open_book)
                    if crosses:
                        return None, f"blocked: {cross_reason}"
            except Exception as exc:
                return None, f"blocked: cross-book guard unavailable ({exc})"

    allowed, _alloc_risk, why = can_open(
        coin, direction, sid, execution_type="live", book=open_book, enforce_risk_caps=False
    )
    if not allowed:
        return None, f"blocked: {why}"

    # REGIME-GATE-1 (bot live lane): same direction×regime gate as the strategy
    # pipeline's kernel live path — bots must not sidestep it. Observe mode
    # shadow-logs and falls through. A failed check blocks this open only.
    try:
        from forven.regime import check_direction_regime_gate

        rg_ok, rg_why = check_direction_regime_gate(
            sid, coin, direction, ref_price=ref_price, execution_type="live",
        )
    except Exception:
        return None, "blocked: regime gate unavailable. Check Diagnostics before retrying."
    if not rg_ok:
        return None, f"blocked: {rg_why}"

    equity = finite_metric(_get_real_account_equity())
    if not equity or equity <= 0:
        return None, "blocked: real account equity unavailable (fail closed)"

    # Apply the decision's requested fraction to the real wallet budget.
    # The paper-sized quantity remains an upper bound even if that wallet
    # could fund a larger order.
    sizing_equity = wallet_equity if wallet_label else equity
    cap = finite_metric(bot_config.get("capital_allocation"))
    percent = finite_metric(bot_config.get("max_position_pct"))
    if not cap or cap <= 0 or not percent or not 0 < percent <= 100:
        return None, "blocked: review the bot's capital allocation and position limit before retrying"
    sizing_equity = min(sizing_equity, cap)
    max_pct = (percent / 100.0) * (requested_pct / 100.0)
    # FLOOR (not round) the size so notional never EXCEEDS the target fraction.
    # At max_position=100% the target equals the book-budget cap (100% of the
    # wallet's own equity); a rounded-up qty lands a hair over and the budget
    # gate refuses the open ("adding $20 would exceed 100% of $20"). Flooring
    # keeps it just under the cap.
    max_qty = sizing_equity * max_pct / ref_price
    units = min(qty, max_qty) * 1e6
    if not math.isfinite(units) or not math.isfinite(max_qty):
        return None, "blocked: the calculated size is not finite. Check price and allocation."
    requested_qty = qty
    qty = math.floor(units) / 1e6
    if qty > min(requested_qty, max_qty):
        qty = (math.floor(units) - 1) / 1e6
    # The stored quantity must already be a venue lot. Otherwise the adapter
    # would have to change a registered position after authorizing its risk.
    floor_price = ref_price
    if not _resolve_hyperliquid_testnet():
        from forven.exchange import hyperliquid as hl
        from forven.portfolio.guards import BOT_TTL_MS
        from forven.portfolio.sizing import floor_lots, positive

        if (not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 160
                or type(requested_ms) is not int
                or not requested_ms <= time.time_ns() // 1_000_000 < requested_ms + BOT_TTL_MS):
            return None, "blocked: missing or stale bot request. Wait for a fresh decision."
        try:
            url = hl.constants.MAINNET_API_URL
            step = positive(_live_size_step(coin, url))
            worst, upper = hl.entry_prices(coin, ref_price, buy=direction == "long", url=url)
            valuation_cap = positive(sizing_equity) * positive(percent) * positive(requested_pct) / 10000
            allowed_qty = min(positive(requested_qty), valuation_cap / positive(upper))
            exact = floor_lots(allowed_qty, step)
            qty = float(exact)
            if qty and positive(qty) != exact:
                raise ValueError("inexact_lot")
            floor_price = min(worst, ref_price)
        except Exception:
            return None, "blocked: cannot verify exchange size step and order limits"
    add_notional = qty * ref_price
    # Hyperliquid rejects sub-minimum orders; block early with a fundable reason
    # rather than sending a doomed order that just marks a FAILED trade row.
    if qty <= 0 or qty * floor_price < _MIN_LIVE_ORDER_NOTIONAL_USD:
        if requested_qty < max_qty:
            return None, (
                f"blocked: requested size is below the ${_MIN_LIVE_ORDER_NOTIONAL_USD:.0f} "
                "exchange minimum. Review the order size."
            )
        return None, (
            f"blocked: wallet equity ${sizing_equity:,.2f} is too small — a "
            f"{max_pct * 100:.0f}% position is only ${add_notional:,.2f} notional, "
            f"below the ${_MIN_LIVE_ORDER_NOTIONAL_USD:.0f} exchange minimum. "
            "Review the wallet balance and requested position size."
        )
    add_risk = abs(ref_price - float(stop)) * qty
    book_equity = wallet_equity
    if book_equity is None and books_on and open_book:
        try:
            addr = books.book_address(open_book)
            book_equity = _book_account_equity(addr) if addr else None
        except Exception:
            book_equity = None
        book_equity = finite_metric(book_equity)
        if not book_equity or book_equity <= 0:
            return None, "blocked: cannot verify the balance of the selected direction book"
    pb_ok, pb_why = check_live_portfolio_budget(
        coin,
        direction,
        add_risk_usd=add_risk,
        add_notional_usd=add_notional,
        equity=equity,
        book=open_book,
        book_equity_usd=book_equity,
    )
    if not pb_ok:
        return None, f"blocked: {pb_why}"
    cl_ok, cl_why = check_live_strategy_ceiling(sid, add_notional)
    if not cl_ok:
        return None, f"blocked: {cl_why}"

    # The shared strategy helper supports legacy strategies without a
    # ceiling. A bot must still have its own limit at the point of admission.
    limit = live_ceiling(bot_id)
    if not limit or add_notional > limit:
        return None, "blocked: the bot's live ceiling is missing or exceeded. Review GO LIVE settings."

    risk_pct = min(add_risk / equity, 1.0)
    from forven.exchange.risk import bind_position
    from forven.portfolio import binding

    try:
        trade_id = bind_position(
            lambda conn: execute_bot_trade(
                bot_id=bot_id, ticker=ticker, direction=direction, qty=qty,
                price=ref_price, signal_price=ref_price, stop_loss_price=stop,
                take_profit_price=target, reasoning=reasoning, execution_type="live",
                pending_live_entry=True, book=open_book, risk_pct=risk_pct,
                leverage=1.0, asset=coin, _conn=conn,
                bot_request_id=request_id, bot_requested_ms=requested_ms, requested_pct=requested_pct,
            ),
            lambda tid, conn: register(
                tid, coin, direction, sid, risk_pct, ref_price,
                execution_type="live", book=open_book, _conn=conn,
            ),
        )
    except sqlite3.IntegrityError:
        return None, f"blocked: an OPEN {coin} {direction} already exists for this bot"
    except ValueError as exc:
        return None, f"blocked: {exc}"
    except binding.RegistrationFailure as exc:
        reason = str(exc).lower()
        _report_execution_failure(sid, "open", exc.trade_id, reason)
        return None, f"blocked: {reason}"

    try:
        _execute_direct(
            "open", trade_id, sid, coin, direction, qty, ref_price,
            stop_loss=stop, take_profit=target, leverage=1.0,
        )
    except LiveOpenRefused as exc:
        _report_execution_failure(sid, "open", trade_id, str(exc))
        return None, f"blocked: {exc}"
    except Exception as exc:
        # A transport error can occur after execution. Keep the intent and
        # its risk reservation until an exchange-authoritative check.
        logger.error("Bot %s live entry %s needs reconciliation (%s)", bot_id, trade_id, type(exc).__name__)

    confirmed = confirm_live_entry(trade_id)
    if confirmed is None:
        return None, f"Live entry {trade_id} is unconfirmed. Wait for reconciliation before retrying."
    fill_price, filled_qty = confirmed
    position = {
        "trade_id": trade_id,
        "ticker": ticker,
        "direction": direction,
        "qty": filled_qty,
        "entry_price": fill_price,
        "current_price": fill_price,
        "stop_loss_price": stop,
        "take_profit_price": target,
        "entry_fee_usd": 0.0,  # real fees are the exchange's; folded into net at close
        "execution_type": "live",
    }
    return position, f"LIVE-OPEN {coin} {direction} x{filled_qty}"


def close_live(bot_config: dict, *, position: dict, reason: str) -> dict:
    """Close a bot's REAL position with a reduce-only order, kernel-close style.

    Returns {"state": "closed"|"pending"|"failed"|"noop", ...}; on "closed"
    includes fill_price / net_pnl / realized (the bot's post-close ledger
    total, credited by the close choke-point).
    """
    from forven.db import get_bot_equity_state, get_db
    from forven.exchange.risk import release
    from forven.scanner import (
        _close_trade_db,
        _execute_direct,
        _report_execution_failure,
        _retire_confirmed_protection,
        _trade_pending_close_reconcile,
    )
    from forven.trade_state import parse_trade_signal_data

    bot_id = str(bot_config.get("id") or "")
    sid = f"bot:{bot_id}"
    trade_id = str(position.get("trade_id") or "")
    if not trade_id:
        return {"state": "noop", "message": "no trade_id on position"}

    with get_db() as conn:
        row = conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
    if not row:
        return {"state": "noop", "message": f"trade {trade_id} not found"}
    trade = dict(row)
    if str(trade.get("status") or "").strip().upper() != "OPEN":
        return {"state": "noop", "message": f"trade {trade_id} already closed"}
    sd = parse_trade_signal_data(trade.get("signal_data"))
    # Require agreement with the persisted owner. Legacy rows used source
    # "bot" while still recording the full owner in strategy_id.
    if (
        not bot_id or trade.get("execution_type") != "live"
        or trade.get("source") not in (sid, "bot")
        or (trade.get("strategy_id") or trade.get("strategy")) != sid
        or (trade.get("strategy") and trade["strategy"] != sid)
        or ("bot_id" in sd and sd["bot_id"] != bot_id)
    ):
        return {"state": "noop", "message": "trade owner or execution mode changed"}
    if sd.get("manual_pause"):
        return {"state": "noop", "message": "position is manually paused (operator-owned)"}
    if _trade_pending_close_reconcile(trade):
        return {"state": "pending", "message": "close already pending exchange reconcile"}

    coin = str(trade.get("asset") or "")
    direction = "short" if str(trade.get("direction") or "long").strip().lower() == "short" else "long"
    size = abs(float(trade.get("size") or 0.0))
    entry_price = float(
        trade.get("fill_entry_price") or trade.get("entry_price") or trade.get("signal_entry_price") or 0.0
    )
    mark = finite_metric(position.get("current_price"))
    ref_price = mark if mark is not None and mark > 0 else entry_price
    if not math.isfinite(size) or size <= 0:
        return {"state": "noop", "message": "trade has no size"}

    # HL-CLOSE-1 caller side. The bot lane reaches the venue through
    # scanner._execute_direct, NOT hyperliquid.close_position directly, and that
    # is deliberate: _execute_direct is where the rejection contract is enforced.
    # HyperLiquid reports a rejected reduce-only IOC as a per-status error inside
    # a success-shaped payload, so close_position stamps payload["error"] and
    # _execute_direct raises on it BEFORE any fill is recorded; a no-fill (but
    # unrejected) response is marked pending_close_reconcile and a partial leaves
    # the residual open and protected. Only "confirmed" reaches _close_trade_db
    # below. If this ever gets inlined onto close_position, it must check
    # result["error"] and route the rest through
    # execution_results.parse_close_receipt — a close that did not fill must
    # never be booked as closed (that books close_price, the 3%-through-mid
    # limit that never traded, and retires the stop on a still-open position).
    # tests/test_finish_shims.py holds all three outcomes down end to end.
    try:
        result = _execute_direct(
            "close", trade_id, sid, coin, direction, size, ref_price, close_reason=reason
        )
    except Exception as exc:
        logger.error("Bot %s live close failed for %s trade=%s: %s", bot_id, coin, trade_id, exc)
        _report_execution_failure(sid, "close", trade_id, str(exc))
        return {"state": "failed", "message": str(exc)}
    state = (
        str(result.get("_close_reconcile_state") or "").strip().lower()
        if isinstance(result, dict)
        else ""
    )
    if state != "confirmed":
        return {"state": "pending", "message": f"close {state or 'unknown'} — reconcile sweep will finalize"}

    # Post-mortem fallbacks — close_trade_record prefers the recorded fill.
    signed = 1.0 if direction != "short" else -1.0
    pnl_pct = ((ref_price - entry_price) / entry_price) * signed if entry_price else 0.0
    pnl_usd = (ref_price - entry_price) * size * signed
    if not _close_trade_db(
        trade_id, ref_price, pnl_pct, pnl_usd, close_reason=reason,
        expected_close_client_id=result.get("maker_close_client_id"),
    ):
        return {"state": "pending", "message": "close ownership changed — reconcile before cleanup"}
    _retire_confirmed_protection(trade, result)
    try:
        release(trade_id)
    except Exception:
        pass

    with get_db() as conn:
        closed_row = conn.execute(
            "SELECT fill_exit_price, exit_price, pnl_usd FROM trades WHERE id = ?",
            (trade_id,),
        ).fetchone()
    fill = float(
        (closed_row["fill_exit_price"] if closed_row else None)
        or (closed_row["exit_price"] if closed_row else None)
        or ref_price
    )
    net_pnl = float((closed_row["pnl_usd"] if closed_row else None) or 0.0)
    equity_state = None
    try:
        equity_state = get_bot_equity_state(bot_id)
    except Exception:
        pass
    realized = (
        float(equity_state["realized_pnl"])
        if equity_state and equity_state.get("realized_pnl") is not None
        else None
    )
    return {
        "state": "closed",
        "fill_price": fill,
        "net_pnl": net_pnl,
        "realized": realized,
    }


def flatten_live_positions(bot_config: dict, *, reason: str) -> list[dict]:
    """Close every OPEN live position this bot holds (drawdown-breach flatten).

    Best-effort per position — one failed close must not strand the rest. A
    "pending" close is left for the reconcile sweep; the caller pauses the bot
    either way, and the resting exchange stop still protects the position.
    """
    from forven.db import get_open_bot_positions

    bot_id = str(bot_config.get("id") or "")
    results: list[dict] = []
    try:
        positions = get_open_bot_positions(bot_id)
    except Exception as exc:
        return [{"state": "failed", "message": f"could not list positions: {exc}"}]
    for pos in positions:
        if str(pos.get("execution_type") or "paper").lower() != "live":
            continue
        try:
            out = close_live(bot_config, position=pos, reason=reason)
        except Exception as exc:  # a single bad row must not abort the flatten
            out = {"state": "failed", "message": str(exc)}
        out["trade_id"] = pos.get("trade_id")
        results.append(out)
    return results
