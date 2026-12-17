"""Canonical portfolio-status snapshot for agent tools and Brain context.

The agent tools (`get_portfolio_status`, `get_ops_overview`) and the Brain
context formatter previously read KV key ``status`` with camelCase fields
(``accountEquity``/``highWaterMark``/``dailyPnl``/``killSwitch``) — a key
NOTHING writes (there is no ``kv_set("status")`` anywhere), so every consumer
saw equity=0/HWM=0/daily_pnl=0 while the ledger accrued real losses. The risk
agents audited a null book for weeks; on 2026-07-06 this escalated to a
CRITICAL report ("hiding a daily-loss breach — kill-switch unverifiable").

The daemon's REAL snapshot lives in KV ``daemon_state``: ``account_equity``
plus the risk tick's ``risk`` block (``high_water_mark``, ``daily_pnl_pct``,
``drawdown_pct``, ``kill_switch``, ``daily_halt`` — daemon.py risk cycle).
This module is the single assembler over that source; the numbers surfaced
here are the SAME numbers the enforcement layer (kill-switch, daily-loss
guard) acts on, so an agent audit reads the truth the guards see rather than
a parallel reconstruction.
"""

from __future__ import annotations

from typing import Any

from forven.price_snapshot import finite_number, fresh_prices


def effective_risk_limits_pct() -> dict[str, float] | None:
    """Read the same live limits as the guards. Never substitute saved overrides."""
    try:
        from forven.exchange import risk

        raw = risk._get_risk_limits()
        limits = {}
        for key, field in (("max_risk_per_trade_pct", "max_risk_per_trade"),
                           ("max_daily_loss_pct", "daily_loss_limit"),
                           ("max_drawdown_pct", "max_drawdown")):
            value = finite_number(raw[field])
            if value is None:
                return None
            limits[key] = round(value * 100, 4)
        return limits
    except Exception:
        return None


def _live_capacity(equity: float) -> dict[str, Any]:
    """Read the master wallet rule without warming the order engine's slot cache."""
    from forven import live_netting
    from forven.exchange import risk

    result: dict[str, Any] = {"mode": "unknown", "available": False}
    try:
        if not live_netting.enabled():
            cap = risk._get_max_concurrent_positions(risk._load_risk_settings())
            return {"mode": "positions_per_wallet", "available": True, "limit": cap}
        result["mode"] = "netting_slots"
        plan = live_netting.slot_state(equity, store_cache=False)
        if plan:
            used = live_netting.slots_in_use(weights=plan["weights"])
            result.update(slots=plan["slots"], in_use=used, cohort_size=plan["cohort_size"], available=True)
    except Exception:
        # An unreadable slot plan is never evidence of free capacity or a count cap.
        pass
    return result


def capacity_summary(capacity: dict[str, Any]) -> str:
    """Describe the rule without treating idle slots as permission to trade."""
    if capacity["mode"] == "netting_slots":
        usage = (f"{capacity['in_use']:g} of {capacity['slots']} slots used"
                 if capacity["available"] else "slot usage unavailable")
        return (f"Master wallet uses netting, {usage}. Each trade uses its share of a slot. "
                "The fixed position count does not apply to this wallet. All risk checks still apply.")
    if capacity["mode"] == "positions_per_wallet":
        cap = capacity["limit"]
        return f"Fixed position limit per wallet is {cap}." if cap else "No fixed position count per wallet."
    return "Live capacity unavailable. Do not infer capacity from the open trade count."


def position_book(trade: dict) -> str:
    if str(trade.get("execution_type") or "paper").strip().lower() == "live":
        return "live"
    return "bot_paper" if str(trade.get("source") or "").startswith("bot:") else "paper"


def live_trade_marks(trade: dict, prices: dict[str, float]) -> dict[str, Any]:
    """Report observed movement and the local strategy stop, never a venue receipt."""
    from forven.live_netting import _armed_levels, coin_of
    from forven.trade_state import parse_trade_signal_data

    signal = parse_trade_signal_data(trade.get("signal_data"))
    mark = prices.get(coin_of(trade.get("asset")))
    entry = finite_number(trade.get("fill_entry_price")) or finite_number(trade.get("entry_price"))
    direction = str(trade.get("direction") or "").lower()
    sign = {"long": 1, "short": -1}.get(direction)
    stop, _ = _armed_levels(signal)
    if signal.get("manual_pause") or signal.get("pending_close_reconcile"):
        stop = None
    move = gap = None
    if mark and sign:
        if entry and entry > 0:
            move = finite_number(round(sign * (mark - entry) / entry * 100, 6))
        if stop:
            gap = finite_number(round(sign * (mark - stop) / mark * 100, 6))
    return {"mark_price": mark, "price_return_pct": move, "strategy_stop_price": stop,
            "distance_to_stop_pct": gap}


def risk_summary(snapshot: dict[str, Any]) -> str:
    """Keep account units, available telemetry and limits consistent across prompts."""
    dd, daily, limits = snapshot["drawdown_pct"], snapshot["daily_pnl_pct"], snapshot["risk_limits"]
    current = (f"Equity ${snapshot['account_equity']:,.2f}, high-water mark ${snapshot['high_water_mark']:,.2f}"
               if snapshot["equity_available"] else "Equity unavailable")
    current += f", drawdown {dd:.2f}%" if dd is not None else ", drawdown unavailable"
    current += f", daily PnL {daily:+.2f}%." if daily is not None else ", daily PnL unavailable."
    guard = (f"Effective limits are {limits['max_daily_loss_pct']:g}% daily loss, "
             f"{limits['max_drawdown_pct']:g}% drawdown and {limits['max_risk_per_trade_pct']:g}% per trade."
             if limits else "Effective risk limits unavailable. Verify them before reporting a breach.")
    return "\n".join((current, guard, snapshot["live_capacity"]["description"]))


def portfolio_status_snapshot() -> dict[str, Any]:
    """Assemble the portfolio/risk snapshot from the daemon's real KV state.

    The daemon stores ratios. Reports use percentage points and leave
    missing observations unset. A missing equity reading is marked explicitly.
    """
    from forven.db import kv_get

    raw = kv_get("daemon_state", {}) or {}
    state: dict[str, Any] = raw if isinstance(raw, dict) else {}
    risk_raw = state.get("risk")
    risk: dict[str, Any] = risk_raw if isinstance(risk_raw, dict) else {}

    equity = finite_number(state.get("account_equity")) or 0.0
    hwm = finite_number(risk.get("high_water_mark")) or 0.0
    # The daemon persists the risk engine’s ratios. Convert exactly once,
    # including for gains greater than 100%. Never guess units by magnitude.
    drawdown = finite_number(risk.get("drawdown_pct"))
    daily = finite_number(risk.get("daily_pnl_pct"))
    if drawdown is None and hwm > 0 and equity > 0:
        drawdown = max(0.0, (hwm - equity) / hwm)
    capacity = _live_capacity(equity)
    prices = fresh_prices(state) if state.get("running") else {}

    exch_raw = state.get("exchange_account")
    exch: dict[str, Any] = exch_raw if isinstance(exch_raw, dict) else {}
    equity_source = str(exch.get("source") or "").strip().lower() or None
    if equity_source is None and equity > 0:
        equity_source = "daemon"

    regime = None
    try:
        # Cache-only read (no fetch): this feeds agent prompts and must not
        # block on network or DB writes.
        from forven.regime import peek_cached_regime

        cached = peek_cached_regime("BTC")
        regime = getattr(cached, "regime", None) if cached else None
    except Exception:
        regime = None

    fng = state.get("fng") or state.get("fear_greed")

    return {
        "equity_available": bool(equity > 0),
        "account_equity": equity,
        "high_water_mark": hwm,
        "drawdown_pct": round(drawdown * 100, 4) if drawdown is not None else None,
        "daily_pnl_pct": round(daily * 100, 4) if daily is not None else None,
        "risk_limits": effective_risk_limits_pct(),
        "live_capacity": {**capacity, "description": capacity_summary(capacity)},
        "prices": prices,
        "mark_time_unix": state.get("last_tick_ts") if prices else None,
        "kill_switch_active": bool(risk.get("kill_switch")),
        "daily_halt": bool(risk.get("daily_halt")),
        "equity_source": equity_source,
        "regime": regime or "unknown",
        "fear_greed": fng if isinstance(fng, dict) else None,
        "synced_at": state.get("exchange_positions_synced_at") or state.get("last_scan"),
        "daemon_running": bool(state.get("running")),
    }
