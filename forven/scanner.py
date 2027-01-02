"""Multi-Strategy Scanner — runs all 10 strategies against live HyperLiquid data.

Ported from paper_monitor_v2.py. Uses SQLite for trade logs and portfolio risk gating.

Strategies:
  S012-ETH, S012-SOL, S012-BTC  — RSI momentum (cross above 40 + EMA50/200 + ADX)
  S016                           — EMA 20/50 cross (SOL)
  S018                           — EMA 20/50 cross (BTC)
  S025-KC-ETH, S025-KC-SOL      — Keltner channel breakout
  S026-BB-ETH                    — Bollinger band breakout
  S027-FUND-BTC                  — Funding rate mean reversion
  S030-MACD-ETH                  — MACD 5/13/3 cross
"""

import contextvars
import copy
import hashlib
import json
import logging
import math
import sqlite3
import threading
import time
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, nullcontext
from datetime import datetime, timezone

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    from forven.strategies.execution_kernel import KernelResult
    from forven.strategies.paper_reconcile import ReconcileAction

from forven.evidence_quality import PAPER_EXIT_OK_SQL
from forven.db import ensure_db_initialized, get_db, get_db_best_effort, kv_get, kv_read_scope, kv_set, log_activity, next_container_id
from forven.trade_payload import protection_ids as _trade_stop_oids
from forven.exchange.risk import (
    LIVE_PER_TRADE_RISK_CAP_DEFAULT as _LIVE_PER_TRADE_RISK_CAP_DEFAULT,
    bind_position,
    calculate_position_size,
    cancel_reduce_only_orders_for_asset,
    can_open,
    check_live_loss_at_stop,
    check_live_portfolio_budget,
    check_live_strategy_ceiling,
    get_risk_status,
    is_trading_allowed,
    register,
    release,
    sync_from_trades,
)
from forven import probation_rules as _probation_rules
from forven.portfolio import binding, maker_close, observation as _portfolio
from forven.portfolio.sizing import stage_ceiling
from forven.strategies import sizing as _sizing
from forven.strategies.execution_contract import EXECUTION_RUNTIME_REVISION as EXECUTION_RUNTIME_REVISION
from forven.strategies.execution_kernel import cost_breakdown_usd as _kernel_cost_breakdown_usd
from forven.market_cache import (
    MAX_SNAPSHOT_ROWS,
    load_price_snapshot,
    load_candle_snapshot,
    publish_candle_snapshot,
)
from forven.market_data import (
    INTERVAL_TO_MS,
    fetch_hyperliquid_candles,
    fetch_hyperliquid_funding_rate,  # noqa: F401 — re-exported as a test mock.patch target
    fetch_market_candles,
    fetch_market_funding_rate,
    resolve_market_data_source,
    dataframe_to_ohlcv_rows,
    ohlcv_rows_to_dataframe,
)
from forven.regime import (
    RegimeState,
    check_direction_regime_gate,
    is_strategy_allowed,
    normalize_regime_label,
    peek_cached_regime,
    resolve_regime_gate,
)
from forven.sim.clock import get_now
from forven.strategies.certification import (
    EXECUTION_CERTIFIED_FAMILIES,
    certify_execution_strategy,
)
from forven.strategies.params import canonicalize_params_with_metadata, resolve_strategy_family
from forven.strategies.base import normalize_trade_mode
from forven.trade_state import (
    claim_live_entry, close_trade_record, confirm_live_entry, mark_trade_pending_close_reconcile,
    parse_trade_signal_data,
)

log = logging.getLogger("forven.scanner")

_ACCOUNT_FALLBACK = 1004.13  # fallback if daemon/risk state is unavailable
_PRICE_CACHE_STALE_SECONDS = 120
_CANDLE_CACHE_STALE_SECONDS = 180
_CANDLE_CACHE_BARS = 360
# Single-flight direct fetches: every strategy on a coin shares ONE network fetch
# per (coin, interval). A failure is remembered briefly so the other strategies on
# that coin don't each retry it (a cold or failed key used to cost one Binance
# fetch PER STRATEGY, which scaled requests with strategy count — 2026-10-30 ban).
_FETCH_FAILURE_TTL_SECONDS = 30.0
_FETCH_MEMO: dict[tuple[str, str], tuple[float, object, int]] = {}
_FETCH_MEMO_LOCK = threading.Lock()
_FETCH_KEY_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_ENTRY_SIGNAL_STATE_KEY = "scanner_entry_signal_state"
_ASSET_ENTRY_STATE_KEY = "scanner_asset_entry_state"
_CERTIFIED_PAPER_FAMILIES = set(EXECUTION_CERTIFIED_FAMILIES)
_LAST_STRATEGY_LOAD_DIAGNOSTICS: dict[str, dict] = {}
_CONFIRMED_FILL_PERSISTENCE_ERROR = "confirmed exchange fill awaiting local persistence reconciliation"
# DATA-3: cover the FULL canonical timeframe set (data.TIMEFRAME_MS). The bar-width
# lookups for closed-bar trimming and the stale-feed gate do `.get(tf, 3600)`; an
# incomplete table silently used a 1h width for any unlisted timeframe (e.g. a 2h bar
# trimmed/aged as 1h → partial-bar trading + bogus staleness). Keep this in sync with
# data.TIMEFRAME_MS so no accepted timeframe ever falls back to 1h.
_TIMEFRAME_SECONDS = {
    "1m": 60,
    "3m": 180,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "45m": 2700,
    "1h": 3600,
    "2h": 7200,
    "4h": 14400,
    "6h": 21600,
    "8h": 28800,
    "12h": 43200,
    "1d": 86400,
    "3d": 259200,
    "1w": 604800,
}


def _coerce_positive_float(value: object) -> float | None:
    try:
        parsed = float(value)
    except Exception:
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


def _coerce_non_negative_float(value: object) -> float | None:
    try:
        parsed = float(value)
    except Exception:
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _trim_unclosed_latest_candle(
    df: pd.DataFrame,
    timeframe: str,
    *,
    now_ts: float | None = None,
) -> pd.DataFrame:
    """Return candles ending at the latest confirmed close.

    Most live feeds include the currently-forming candle. The scanner should
    not trade on that partial bar, but skipping the strategy entirely starves
    short timeframes because every scan usually sees a fresh partial candle.
    """
    if df.empty:
        return df

    bar_duration = _TIMEFRAME_SECONDS.get(str(timeframe or "1h").strip().lower(), 3600)
    try:
        last_bar_time = df.index[-1]
        if not hasattr(last_bar_time, "timestamp"):
            return df
        current_ts = float(now_ts if now_ts is not None else get_now().timestamp())
        bar_close_ts = float(last_bar_time.timestamp()) + bar_duration
    except Exception:
        return df

    if current_ts < bar_close_ts:
        return df.iloc[:-1]
    return df


def _normalize_signal_marker(value: object) -> str | None:
    if value is None:
        return None
    marker = str(value).strip()
    return marker or None


def _extract_signal_marker(signal: dict) -> str | None:
    if not isinstance(signal, dict):
        return None
    return (
        _normalize_signal_marker(signal.get("bar_time"))
        or _normalize_signal_marker(signal.get("signal_time"))
        or _normalize_signal_marker(signal.get("candle_time"))
    )


def _build_entry_signal_fingerprint(signal: dict) -> str | None:
    marker = _extract_signal_marker(signal)
    if marker is None:
        return None

    direction = str(signal.get("direction") or "long").strip().lower() or "long"
    return f"{marker}|{direction}"


def _get_entry_signal_state() -> dict[str, dict]:
    try:
        state = kv_get(_ENTRY_SIGNAL_STATE_KEY, {})
    except Exception as exc:
        log.debug("Entry signal state unavailable: %s", exc)
        return {}
    return state if isinstance(state, dict) else {}


def _get_asset_entry_state() -> dict[str, dict]:
    try:
        state = kv_get(_ASSET_ENTRY_STATE_KEY, {})
    except Exception as exc:
        log.debug("Asset entry state unavailable: %s", exc)
        return {}
    return state if isinstance(state, dict) else {}


def _persist_asset_entry_state(state: dict[str, dict]) -> None:
    if len(state) > 500:
        state = dict(list(state.items())[-500:])
    try:
        kv_set(_ASSET_ENTRY_STATE_KEY, state)
    except Exception as exc:
        log.debug("Could not persist asset entry state: %s", exc)


def _normalize_asset_entry_key(asset: object) -> str:
    return str(asset or "").strip().upper()


def _trade_signal_marker(signal_data: dict) -> str | None:
    runtime_diag = signal_data.get("runtime_diagnostics")
    if isinstance(runtime_diag, dict):
        marker = _extract_signal_marker(runtime_diag)
        if marker:
            return marker
    return _extract_signal_marker(signal_data)


def _asset_same_bar_reentry_lock_enabled() -> bool:
    try:
        settings = _scanner_settings()
    except Exception:
        settings = {}
    if not isinstance(settings, dict):
        return False
    raw = settings.get("asset_same_bar_reentry_lock_enabled")
    if raw is None:
        return True
    return str(raw).strip().lower() in {"1", "true", "yes", "on", "y"}


# Dedup TTL should cover the full candle duration to prevent re-entry on the same bar.
# For strategies with explicit timeframes, this is scaled dynamically in _has_seen_entry_signal.
_ENTRY_SIGNAL_DEDUP_TTL_SECONDS = 14400  # 4 hours default (covers up to 4h candles)


def _has_seen_entry_signal(strat_id: str, fingerprint: str | None) -> bool:
    if not strat_id or not fingerprint:
        return False

    state = _get_entry_signal_state()
    strat_state = state.get(strat_id)
    if not isinstance(strat_state, dict):
        return False
    if str(strat_state.get("fingerprint") or "") != fingerprint:
        return False
    # Expire stale fingerprints after TTL
    updated_at = strat_state.get("updated_at")
    if updated_at:
        try:
            recorded = datetime.fromisoformat(str(updated_at))
            if recorded.tzinfo is None:
                recorded = recorded.replace(tzinfo=timezone.utc)
            age = (get_now() - recorded).total_seconds()
            if age > _ENTRY_SIGNAL_DEDUP_TTL_SECONDS:
                return False
        except Exception:
            pass
    return True


def _remember_entry_signal(strat_id: str, fingerprint: str | None, outcome: str) -> None:
    if not strat_id or not fingerprint:
        return

    state = _get_entry_signal_state()
    strat_state = state.get(strat_id)
    if not isinstance(strat_state, dict):
        strat_state = {}
    strat_state["fingerprint"] = fingerprint
    strat_state["outcome"] = str(outcome or "unknown")
    strat_state["updated_at"] = get_now().isoformat()
    state[strat_id] = strat_state
    if len(state) > 500:
        state = dict(list(state.items())[-500:])
    try:
        kv_set(_ENTRY_SIGNAL_STATE_KEY, state)
    except Exception as exc:
        log.debug("Could not persist entry signal state for %s: %s", strat_id, exc)


def _remember_closed_signal_marker(strat_id: str, signal: dict | None) -> None:
    marker = _extract_signal_marker(signal or {})
    if not strat_id or not marker:
        return

    state = _get_entry_signal_state()
    strat_state = state.get(strat_id)
    if not isinstance(strat_state, dict):
        strat_state = {}
    strat_state["last_closed_marker"] = marker
    strat_state["updated_at"] = get_now().isoformat()
    state[strat_id] = strat_state
    if len(state) > 500:
        state = dict(list(state.items())[-500:])
    try:
        kv_set(_ENTRY_SIGNAL_STATE_KEY, state)
    except Exception as exc:
        log.debug("Could not persist closed signal marker for %s: %s", strat_id, exc)


def _remember_asset_closed_signal_marker(asset: str, signal: dict | None) -> None:
    marker = _extract_signal_marker(signal or {})
    asset_key = _normalize_asset_entry_key(asset)
    if not asset_key or not marker:
        return

    state = _get_asset_entry_state()
    asset_state = state.get(asset_key)
    if not isinstance(asset_state, dict):
        asset_state = {}
    asset_state["last_closed_marker"] = marker
    asset_state["updated_at"] = get_now().isoformat()
    state[asset_key] = asset_state
    _persist_asset_entry_state(state)


def _is_same_bar_reentry_locked(strat_id: str, signal: dict) -> bool:
    marker = _extract_signal_marker(signal)
    if not strat_id or not marker:
        return False

    state = _get_entry_signal_state()
    strat_state = state.get(strat_id)
    if isinstance(strat_state, dict) and str(strat_state.get("last_closed_marker") or "") == marker:
        return True
    return _recent_strategy_same_bar_close_exists(strat_id, marker)


def _recent_strategy_same_bar_close_exists(strat_id: str, marker: str | None) -> bool:
    if not strat_id or not marker:
        return False
    try:
        with get_db() as conn:
            rows = conn.execute(
                """
                SELECT signal_data
                FROM trades
                WHERE strategy_id = ? AND status = 'CLOSED'
                ORDER BY COALESCE(NULLIF(closed_at, ''), NULLIF(opened_at, ''), NULLIF(created_at, '')) DESC
                LIMIT 25
                """,
                (str(strat_id),),
            ).fetchall()
    except Exception:
        return False
    for row in rows:
        signal_data = parse_trade_signal_data((dict(row) if not isinstance(row, dict) else row).get("signal_data"))
        if _trade_signal_marker(signal_data) == marker:
            return True
    return False


def _recent_asset_same_bar_close_exists(asset: str, marker: str | None) -> bool:
    asset_key = _normalize_asset_entry_key(asset)
    if not asset_key or not marker:
        return False
    try:
        with get_db() as conn:
            rows = conn.execute(
                """
                SELECT signal_data
                FROM trades
                WHERE UPPER(asset) = ? AND status = 'CLOSED'
                ORDER BY COALESCE(NULLIF(closed_at, ''), NULLIF(opened_at, ''), NULLIF(created_at, '')) DESC
                LIMIT 25
                """,
                (asset_key,),
            ).fetchall()
    except Exception:
        return False
    for row in rows:
        signal_data = parse_trade_signal_data((dict(row) if not isinstance(row, dict) else row).get("signal_data"))
        if _trade_signal_marker(signal_data) == marker:
            return True
    return False


def _is_asset_same_bar_reentry_locked(asset: str, signal: dict) -> bool:
    marker = _extract_signal_marker(signal)
    asset_key = _normalize_asset_entry_key(asset)
    if not asset_key or not marker:
        return False

    state = _get_asset_entry_state()
    asset_state = state.get(asset_key)
    if isinstance(asset_state, dict) and str(asset_state.get("last_closed_marker") or "") == marker:
        return True
    return _recent_asset_same_bar_close_exists(asset_key, marker)


def _risk_exit_reason(
    current_price: float,
    entry_price: float,
    direction: str,
    stop_loss_pct: float | None,
    take_profit_pct: float | None,
) -> str | None:
    """Determine if price-based risk exits should trigger for a position."""
    if current_price <= 0 or entry_price <= 0:
        return None

    normalized_direction = str(direction or "long").strip().lower()
    is_long = normalized_direction != "short"

    if stop_loss_pct is not None and stop_loss_pct > 0:
        stop_level = entry_price * (1.0 - stop_loss_pct / 100.0) if is_long else entry_price * (1.0 + stop_loss_pct / 100.0)
        if (is_long and current_price <= stop_level) or (not is_long and current_price >= stop_level):
            return "stop_loss"

    if take_profit_pct is not None and take_profit_pct > 0:
        take_level = entry_price * (1.0 + take_profit_pct / 100.0) if is_long else entry_price * (1.0 - take_profit_pct / 100.0)
        if (is_long and current_price >= take_level) or (not is_long and current_price <= take_level):
            return "take_profit"

    return None


def _manual_price_exit_reason(current_price, direction: str, signal_data: dict) -> str | None:
    """Exit reason from operator-set ABSOLUTE stop-loss / take-profit levels.

    Manual-control endpoints write absolute prices into signal_data
    (``stop_loss_price`` / ``take_profit_price``); the strategy's pct-based engine
    (``_risk_exit_reason``) only reads pct levels from params and cannot see them.
    Honoring the manual levels here is what makes a manual stop actually stop the
    position out. Returns 'stop_loss' / 'take_profit' on breach, else None.
    """
    price = _coerce_positive_float(current_price)
    if price is None:
        return None
    sd = signal_data if isinstance(signal_data, dict) else {}
    stop_price = _coerce_positive_float(sd.get("stop_loss_price"))
    take_price = _coerce_positive_float(sd.get("take_profit_price"))
    is_long = str(direction or "long").strip().lower() != "short"
    if stop_price is not None:
        if (is_long and price <= stop_price) or (not is_long and price >= stop_price):
            return "stop_loss"
    if take_price is not None:
        if (is_long and price >= take_price) or (not is_long and price <= take_price):
            return "take_profit"
    return None


# Hyperliquid rejects orders below ~$10 notional. Used as a live preflight so a
# capital slice that's too thin (Approach C books) surfaces a clear alert.
_MIN_LIVE_ORDER_NOTIONAL_USD = 10.0


def _book_account_equity(account_address: str | None) -> float | None:
    """Live equity of a specific direction sub-account (Approach C).

    When direction books are enabled and orders route to a funded sub-account,
    sizing must read THAT account's balance, not the (possibly near-empty)
    master wallet. None address => master wallet => fall back to the shared
    equity read. Returns None on any failure (caller keeps the shared equity).
    """
    if not account_address:
        return None
    try:
        from forven.exchange.hyperliquid import get_account_value
        # EQ-BASIS-4: require a REAL exchange read — the paper-mode fallback in
        # get_account_value returns the daemon's own bookkeeping (ignoring the
        # address), which would size a real order off a phantom balance.
        acc = get_account_value(
            testnet=_resolve_hyperliquid_testnet(),
            require_connection=True,
            account_address=account_address,
        )
        return _coerce_positive_float(acc.get("accountValue")) if isinstance(acc, dict) else None
    except Exception as exc:
        log.debug("Could not read book sub-account equity for %s: %s", account_address, exc)
        return None


def _opposite_book_would_cross(asset: str, open_book: str) -> tuple[bool, str | None]:
    """M7: would our aggressive IOC entry into ``open_book`` self-trade against a
    genuinely-crossable resting order in the OPPOSITE direction book?

    The two books are separate sub-accounts on one wallet family. Our entry is an
    aggressive IOC: a LONG-book entry is a BUY (hits resting SELLs); a SHORT-book
    entry is a SELL (hits resting BUYs). Only a NON-reduce-only resting order on
    that crossable side can match against us. We deliberately do NOT block on:
      - a mere open POSITION in the opposite book (not a matchable order), or
      - the opposite book's reduce-only stop/TP TRIGGERS (they are SAME-SIDE as
        our entry — a short's stop/TP are BUYs, our long entry is also a BUY — so
        they physically cannot cross),
    because blocking those would defeat the intended simultaneous long+short-on-
    one-coin-across-books feature without preventing any real self-trade.

    Returns (cross, reason). Short-circuits to (False) when the opposite book
    resolves to the SAME account. Best-effort: fails OPEN on a read error (after
    the same-account check) so a transient blip can't wedge live opens.
    """
    try:
        from forven.exchange import books
        opp = books.opposite_book(open_book)
        if opp is None:
            return False, None
        opp_addr = books.book_address(opp)
        this_addr = books.book_address(open_book)
        _norm = lambda a: str(a or "").strip().lower()
        if _norm(opp_addr) == _norm(this_addr):
            return False, None  # same account: no cross-account self-trade
        asset_u = str(asset or "").strip().upper()
        # Our entry side: long book -> BUY (crosses resting SELLs); short -> SELL.
        want_sell = open_book == books.LONG_BOOK
        try:
            from forven.exchange.hyperliquid import get_open_orders
            from forven.portfolio.protection import reduces_only

            orders = get_open_orders(testnet=_resolve_hyperliquid_testnet(), account_address=opp_addr)
            for o in orders or []:
                if not isinstance(o, dict):
                    continue
                if str(o.get("coin") or "").strip().upper() != asset_u:
                    continue
                if reduces_only(o):
                    continue  # reduce-only trigger: same-side, not crossable
                side = str(o.get("side") or "").strip().lower()
                is_sell = side in ("a", "ask", "sell", "s")
                is_buy = side in ("b", "bid", "buy")
                if (want_sell and is_sell) or (not want_sell and is_buy):
                    return True, f"opposite ({opp}) book has a crossable resting {asset_u} order"
        except Exception as exc:
            log.warning("M7 cross-book check failed for %s (%s); proceeding", asset_u, exc)
            return False, None
        return False, None
    except Exception:
        return False, None


def _get_real_account_equity() -> float | None:
    """Account equity from daemon/risk/sim state, or None when none is available.

    Identical resolution order to _get_account_equity() but returns None instead of
    the hardcoded _ACCOUNT_FALLBACK sentinel when no real snapshot exists. The LIVE
    sizing path uses this so it FAILS CLOSED (skips the open) rather than sizing a
    real-money order off a fabricated $1004.13 constant when the daemon/exchange
    equity is momentarily unavailable.
    """
    from forven.sim.clock import is_sim_active, sim_kv_key

    try:
        sim_active = is_sim_active()
    except Exception:
        sim_active = False

    # During simulation, read from sim-namespaced KV keys.
    if sim_active:
        try:
            sim_state = kv_get("simulation_state", {})
            if isinstance(sim_state, dict):
                eq = _coerce_positive_float(sim_state.get("equity"))
                if eq is not None:
                    return eq
        except Exception:
            pass

    # Prefer daemon_state snapshot, which is authored by daemon's risk loop.
    try:
        daemon_state = kv_get("daemon_state", {})
        if isinstance(daemon_state, dict):
            eq = _coerce_positive_float(daemon_state.get("account_equity"))
            if eq is not None:
                return eq
    except Exception:
        pass

    # Next, derive from risk state: equity ~= HWM * (1 - drawdown).
    # Use sim-prefixed key when simulation is active.
    try:
        risk_key = sim_kv_key("risk_state") if sim_active else "risk_state"
        risk = kv_get(risk_key, {})
        if isinstance(risk, dict):
            # Prefer explicit last_equity snapshot if available.
            last_eq = _coerce_positive_float(risk.get("last_equity"))
            if last_eq is not None:
                return last_eq
            hwm = _coerce_positive_float(risk.get("high_water_mark"))
            drawdown = float(risk.get("drawdown_pct", 0.0) or 0.0)
            if hwm is not None:
                drawdown = min(max(drawdown, 0.0), 0.9999)
                return hwm * (1.0 - drawdown)
    except Exception:
        pass

    # Finally, use daily baseline.
    try:
        daily_key = sim_kv_key("daily_risk") if sim_active else "daily_risk"
        daily_risk = kv_get(daily_key, {})
        if isinstance(daily_risk, dict):
            baseline = _coerce_positive_float(daily_risk.get("start_equity"))
            if baseline is not None:
                return baseline
    except Exception:
        pass

    return None


def _get_account_equity() -> float:
    """Read account equity from daemon/risk state without direct exchange calls.

    Falls back to _ACCOUNT_FALLBACK when no real snapshot exists. Paper/sim sizing
    tolerates the fallback (an isolated sandbox), but the LIVE order path MUST use
    _get_real_account_equity() and fail closed instead — never size real money off
    the fallback constant.
    """
    real = _get_real_account_equity()
    return real if real is not None else _ACCOUNT_FALLBACK


def _live_sizing_slice(account_equity: float | None = None) -> tuple[float | None, dict]:
    """The sizing base for a REAL order: this strategy's equal share of the account.

    SLICE-1. Wraps ``risk.live_equity_slice`` so both live paths (the kernel open
    and the legacy per-bar open) resolve the base the same way. Pass
    ``account_equity`` to slice a NARROWER base — the direction-book sub-account
    balance — rather than the master wallet.

    Returns (slice_usd, meta); slice_usd is None when it cannot be resolved and
    the caller must refuse the open. Never falls back to full equity: doing so
    would silently restore the very behaviour this replaces.
    """
    from forven.exchange.risk import live_equity_slice

    base = account_equity if account_equity is not None else _get_real_account_equity()
    try:
        return live_equity_slice(base)
    except Exception as exc:  # noqa: BLE001 — fail closed; never guess a slice
        log.warning("SLICE-1: slice resolution failed (%s) — refusing to size", exc)
        return None, {"reason": f"slice resolution failed: {exc}"}


def _book_sizing_equity(open_book: str) -> float | None:
    """SLICE-BASE-1: the sizing base when direction books are on — the COMBINED
    long+short pool, not the routed book alone.

    A strategy deploys ONE direction at a time, so the capital working for the
    cohort is the whole pool; dividing each book separately by the same N halved
    every slice (the operator funds the books as one pot split across two
    wallets for order ROUTING, not as two independent allocations). The routed
    book still fronts the margin, so ITS read stays mandatory — None here means
    fail closed, exactly as before. The counterpart book is additive only: an
    unreadable counterpart degrades the base back to the routed book, which
    under-sizes rather than over-sizes. If the whole cohort ever lands
    same-side, the venue's margin check on the routed book is the backstop and
    a refused order fails closed.
    """
    from forven.exchange import books

    addr = books.book_address(open_book)
    if not addr:
        return None
    eq = _book_account_equity(addr)
    if not eq or eq <= 0:
        return None
    # Settings-page escape hatch: the operator can revert to routed-book-only
    # slicing (the pre-SLICE-BASE-1 behaviour, half-size slices).
    try:
        combined = bool(books._settings().get("live_slice_combined_books", True))
    except Exception:  # noqa: BLE001 — an unreadable toggle keeps the default
        combined = True
    if not combined:
        return eq
    other = "short" if str(open_book).strip().lower() == "long" else "long"
    try:
        other_addr = books.book_address(other)
        # A shared/misconfigured address must not double the base.
        if other_addr and str(other_addr).lower() != str(addr).lower():
            other_eq = _book_account_equity(other_addr)
            if other_eq and other_eq > 0:
                eq += other_eq
    except Exception:  # noqa: BLE001 — additive only; the routed book is the floor
        pass
    return eq


_PAPER_SANDBOX_INITIAL_CAPITAL = 10_000.0


def _get_paper_strategy_equity(strategy_id: str) -> float:
    """Current paper-sandbox equity: the accepted starting capital plus
    its realized closed-trade PnL. Mirrors the "Capital" figure on the paper card
    (``api_domains/paper.py``: initial_capital + total_pnl). Each paper strategy is
    an ISOLATED sandbox, so its position must be sized as a % of THIS balance — not
    the shared live/daemon equity (``_get_account_equity``), which is what produced
    the piddly mis-sized paper positions.
    """
    sid = str(strategy_id or "").strip()
    if not sid:
        return _PAPER_SANDBOX_INITIAL_CAPITAL
    try:
        from forven.strategies.execution_contract import paper_initial_capital

        with get_db() as conn:
            initial_capital = paper_initial_capital(conn, sid)
            # Seek both ID indexes, then apply the original identity rule
            # (blank and NULL IDs fall back to strategy). Restore rowid order
            # before SUM so merging the indexes cannot reorder floating PnL.
            row = conn.execute(
                f"""
                SELECT COALESCE(SUM(pnl_usd), 0.0) AS realized
                FROM (
                    SELECT pnl_usd FROM trades
                    WHERE (strategy_id = :sid OR strategy = :sid)
                      AND COALESCE(NULLIF(strategy_id, ''), strategy) = :sid
                      AND +status = 'CLOSED' AND ({PAPER_EXIT_OK_SQL})
                      AND LOWER(COALESCE(execution_type, '')) IN ('paper', 'paper_challenger', 'simulation')
                    ORDER BY rowid
                )
                """,
                {"sid": sid},
            ).fetchone()
        realized = float((dict(row).get("realized") if row else 0.0) or 0.0)
    except Exception:
        # Keep the historical sandbox floor when an older/minimal database does
        # not yet expose the execution-contract fields.  A telemetry/schema
        # miss must not turn every paper allocation into a zero-sized order.
        initial_capital = _PAPER_SANDBOX_INITIAL_CAPITAL
        realized = 0.0
    equity = initial_capital + realized
    return max(equity, 0.0)


def _recent_strategy_returns(strategy_id: str, lookback: int = 200) -> list[float]:
    """Recent closed-trade fractional returns for a strategy (oldest→newest), a
    best-effort proxy for the backtest's pre-size gross returns. Used ONLY for
    kelly sizing; empty history → kelly sizes to zero (matches the backtest's
    no-evidence behaviour)."""
    sid = str(strategy_id or "").strip()
    if not sid:
        return []
    try:
        with get_db() as conn:
            rows = conn.execute(
                f"""
                SELECT pnl_pct FROM trades
                WHERE COALESCE(NULLIF(strategy_id, ''), strategy) = ?
                  AND status = 'CLOSED' AND pnl_pct IS NOT NULL AND ({PAPER_EXIT_OK_SQL})
                ORDER BY COALESCE(NULLIF(closed_at, ''), created_at) ASC
                LIMIT ?
                """,
                (sid, int(max(lookback, 1))),
            ).fetchall()
        out: list[float] = []
        for r in rows:
            val = dict(r).get("pnl_pct")
            if val is not None:
                out.append(float(val))
        return out
    except Exception:
        return []


def _load_live_price_cache() -> tuple[dict[str, float], float | None]:
    """Fetch live prices directly from exchange API, fall back to daemon cache."""
    from forven.sim.clock import is_sim_active
    try:
        if is_sim_active():
            return load_price_snapshot()
    except Exception:
        pass
    # Binance source (default): the daemon's price snapshot is already Binance
    # (BinancePriceFeed) — don't make a direct HyperLiquid call for paper data.
    if resolve_market_data_source() == "binance":
        return load_price_snapshot()
    try:
        from forven.exchange.hyperliquid import get_all_mids
        prices = get_all_mids()
        if prices:
            return prices, 0.0
    except Exception as e:
        log.debug("Direct price fetch failed, falling back to cache: %s", e)
    return load_price_snapshot()


def _fill_now_mark(asset: str, last_close: float) -> float:
    """The price a FILL-NOW paper open fills at — the latest 1m candle close, i.e. the SAME
    candle feed the chart and kernel use, so a paper fill can never land off the visible candle.

    Deliberately NOT the live-price snapshot (``market:prices``). The snapshot's ``updated_at`` is
    its PUBLISH time, not when the price was observed (``market_cache.publish_price_snapshot``
    stamps ``_iso_now()``), so a feed delivering a STALE value still passes the 120s age gate — a
    ~6-min lag that filled a short ~$80 ABOVE the candle it opened on, and observed drifting tens
    of dollars off the Binance candle feed even live. The latest 1m close is current to <=1 bar
    and is exactly what the operator sees on the chart. Falls back to the strategy-timeframe last
    close when 1m candles are unavailable."""
    a = str(asset or "").strip().upper()
    try:
        # Bound the cache to one 1m bar (60s), not the shared 180s default: two
        # fill-now opens on the same asset within 180s would otherwise be able to
        # reuse the same up-to-3-candles-stale cached read.
        m1 = fetch_candles(a, bars=2, interval="1m", max_cache_age_seconds=60)
        if m1 is not None and not getattr(m1, "empty", True) and len(m1):
            close = _coerce_positive_float(m1["close"].iloc[-1])
            if close is not None:
                return float(close)
    except Exception:
        pass
    return float(last_close)


# The settings blob, memoized briefly. Each paper strategy read it ~13 times per
# execution scan through separate SQLite connections plus a JSON parse of the
# whole blob (~70% of a cache-hit strategy's time in a local profile,
# 2026-11-05), so ~350 strategies made thousands of reads per pass on a busy DB.
# A write from this process refreshes it at once; another process's write is
# picked up within the TTL.
_SCANNER_SETTINGS_TTL_SECONDS = 5.0
_SCANNER_SETTINGS_MEMO: dict = {}
_SCANNER_SETTINGS_LOCK = threading.Lock()


def _scanner_settings() -> dict:
    """The ``forven:settings`` dict (read-only: callers must not mutate it)."""
    from forven.db import kv_write_generation

    generation = kv_write_generation()
    now = time.monotonic()
    with _SCANNER_SETTINGS_LOCK:
        memo = _SCANNER_SETTINGS_MEMO.get("entry")
        if memo is not None and memo[0] == generation and (now - memo[1]) <= _SCANNER_SETTINGS_TTL_SECONDS:
            return memo[2]
    settings = kv_get("forven:settings", {})
    payload = settings if isinstance(settings, dict) else {}
    with _SCANNER_SETTINGS_LOCK:
        _SCANNER_SETTINGS_MEMO["entry"] = (generation, now, payload)
    return payload


def _clear_scanner_settings_memo() -> None:
    with _SCANNER_SETTINGS_LOCK:
        _SCANNER_SETTINGS_MEMO.clear()


def _scanner_bool_setting(name: str, default: bool) -> bool:
    try:
        settings = _scanner_settings()
    except Exception:
        return default
    payload = settings if isinstance(settings, dict) else {}
    raw = payload.get(name, default)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        normalized = raw.strip().lower()
        if normalized in {"1", "true", "yes", "on", "y"}:
            return True
        if normalized in {"0", "false", "no", "off", "n"}:
            return False
    return default


def _scanner_float_setting(name: str, default: float) -> float:
    try:
        settings = _scanner_settings()
    except Exception:
        return float(default)
    payload = settings if isinstance(settings, dict) else {}
    raw = payload.get(name, default)
    try:
        return float(raw)
    except Exception:
        return float(default)


def _scanner_execution_enabled() -> bool:
    return _scanner_bool_setting("scanner_execution_enabled", True)


def _resolve_trade_assumptions(params: dict) -> tuple[float, float, float]:
    min_risk_reward_ratio = _coerce_non_negative_float(params.get("min_risk_reward_ratio"))
    if min_risk_reward_ratio is None:
        min_risk_reward_ratio = max(_scanner_float_setting("min_risk_reward_ratio", 0.0), 0.0)

    fee_bps = _coerce_non_negative_float(params.get("risk_fee_bps"))
    if fee_bps is None:
        fee_bps = max(_scanner_float_setting("risk_fee_bps", _scanner_float_setting("backtest_fee_bps", 4.5)), 0.0)

    slippage_bps = _coerce_non_negative_float(params.get("risk_slippage_bps"))
    if slippage_bps is None:
        slippage_bps = max(_scanner_float_setting("risk_slippage_bps", _scanner_float_setting("backtest_slippage_bps", 2.0)), 0.0)

    return float(min_risk_reward_ratio or 0.0), float(fee_bps or 0.0), float(slippage_bps or 0.0)


def _resolve_exit_price_from_pct(
    entry_price: float,
    direction: str,
    pct: float | None,
    *,
    is_stop: bool,
) -> float | None:
    if entry_price <= 0 or pct is None or pct <= 0:
        return None
    normalized_direction = str(direction or "long").strip().lower()
    is_long = normalized_direction != "short"
    multiplier = pct / 100.0
    if is_stop:
        raw_price = entry_price * (1.0 - multiplier) if is_long else entry_price * (1.0 + multiplier)
    else:
        raw_price = entry_price * (1.0 + multiplier) if is_long else entry_price * (1.0 - multiplier)
    return round(raw_price, 8) if raw_price > 0 else None


def _round_trip_cost_per_unit(entry_price: float, exit_price: float, fee_bps: float, slippage_bps: float) -> float:
    entry = max(float(entry_price or 0.0), 0.0)
    exit_ = max(float(exit_price or 0.0), 0.0)
    combined_bps = max(float(fee_bps or 0.0), 0.0) + max(float(slippage_bps or 0.0), 0.0)
    if entry <= 0 or exit_ <= 0 or combined_bps <= 0:
        return 0.0
    return ((entry + exit_) * combined_bps) / 10000.0


def _build_entry_risk_plan(
    *,
    direction: str,
    entry_price: float,
    stop_loss_price: float | None,
    take_profit_price: float | None,
    size: float,
    risk_pct: float,
    account_equity: float,
    fee_bps: float,
    slippage_bps: float,
    min_risk_reward_ratio: float,
) -> dict:
    direction_name = str(direction or "long").strip().lower()
    stop_price = _coerce_positive_float(stop_loss_price)
    take_profit = _coerce_positive_float(take_profit_price)
    position_size = max(float(size or 0.0), 0.0)
    risk_budget_usd = max(float(account_equity or 0.0), 0.0) * max(float(risk_pct or 0.0), 0.0)

    if entry_price <= 0 or position_size <= 0:
        return {
            "valid": False,
            "reason": "invalid entry plan inputs",
            "risk_budget_usd": round(risk_budget_usd, 6),
            "min_risk_reward_ratio": round(float(min_risk_reward_ratio or 0.0), 6),
        }

    if stop_price is None:
        return {
            "valid": False,
            "reason": "stop loss is required to size and verify trade risk",
            "risk_budget_usd": round(risk_budget_usd, 6),
            "min_risk_reward_ratio": round(float(min_risk_reward_ratio or 0.0), 6),
        }

    stop_distance = abs(float(entry_price) - stop_price)
    if stop_distance <= 0:
        return {
            "valid": False,
            "reason": "stop loss must be away from entry price",
            "risk_budget_usd": round(risk_budget_usd, 6),
            "min_risk_reward_ratio": round(float(min_risk_reward_ratio or 0.0), 6),
        }

    stop_cost_per_unit = _round_trip_cost_per_unit(entry_price, stop_price, fee_bps, slippage_bps)
    risk_per_unit = stop_distance + stop_cost_per_unit
    expected_loss_usd = position_size * risk_per_unit

    take_profit_distance = None
    take_profit_cost_per_unit = None
    reward_per_unit = None
    expected_reward_usd = None
    rr_ratio = None
    if take_profit is not None:
        take_profit_distance = abs(float(take_profit) - float(entry_price))
        take_profit_cost_per_unit = _round_trip_cost_per_unit(entry_price, take_profit, fee_bps, slippage_bps)
        reward_per_unit = max(take_profit_distance - take_profit_cost_per_unit, 0.0)
        expected_reward_usd = position_size * reward_per_unit
        if expected_loss_usd > 0:
            rr_ratio = expected_reward_usd / expected_loss_usd

    meets_min_rr = float(min_risk_reward_ratio or 0.0) <= 0.0
    reason = None
    if not meets_min_rr:
        if take_profit is None:
            reason = f"Take profit required to satisfy minimum RR {float(min_risk_reward_ratio):.2f}"
        elif rr_ratio is None:
            reason = "Could not compute risk-to-reward ratio"
        elif rr_ratio < float(min_risk_reward_ratio):
            reason = f"Risk/reward {rr_ratio:.2f} below minimum {float(min_risk_reward_ratio):.2f}"
        else:
            meets_min_rr = True

    if meets_min_rr and reason is None:
        reason = "ok"

    return {
        "valid": True,
        "reason": reason,
        "direction": direction_name,
        "entry_price": round(float(entry_price), 8),
        "stop_loss_price": round(float(stop_price), 8),
        "take_profit_price": round(float(take_profit), 8) if take_profit is not None else None,
        "size": round(position_size, 6),
        "risk_pct": round(float(risk_pct or 0.0), 6),
        "risk_budget_usd": round(risk_budget_usd, 6),
        "stop_distance": round(stop_distance, 8),
        "stop_cost_per_unit": round(stop_cost_per_unit, 8),
        "risk_per_unit": round(risk_per_unit, 8),
        "expected_loss_usd": round(expected_loss_usd, 6),
        "take_profit_distance": round(take_profit_distance, 8) if take_profit_distance is not None else None,
        "take_profit_cost_per_unit": round(take_profit_cost_per_unit, 8) if take_profit_cost_per_unit is not None else None,
        "reward_per_unit": round(reward_per_unit, 8) if reward_per_unit is not None else None,
        "expected_reward_usd": round(expected_reward_usd, 6) if expected_reward_usd is not None else None,
        "rr_ratio": round(rr_ratio, 6) if rr_ratio is not None else None,
        "min_risk_reward_ratio": round(float(min_risk_reward_ratio or 0.0), 6),
        "meets_min_risk_reward": bool(meets_min_rr),
        "fee_bps": round(float(fee_bps or 0.0), 6),
        "slippage_bps": round(float(slippage_bps or 0.0), 6),
        "budget_delta_usd": round(risk_budget_usd - expected_loss_usd, 6),
    }


def _normalize_execution_side(value: object, fallback: str = "long") -> str:
    normalized = str(value or "").strip().lower()
    if normalized in {"buy", "b", "long"}:
        return "long"
    if normalized in {"sell", "s", "short"}:
        return "short"
    return fallback


def _get_registered_position(trade_id: str) -> dict | None:
    normalized_trade_id = str(trade_id or "").strip()
    if not normalized_trade_id:
        return None
    with get_db() as conn:
        row = conn.execute(
            """
            SELECT trade_id, asset, direction, strategy, strategy_id, risk_pct
            FROM portfolio_positions
            WHERE trade_id = ?
            """,
            (normalized_trade_id,),
        ).fetchone()
    return dict(row) if row else None


# LIVE-CLAMP-1: the conservative per-trade risk cap (used when the configured
# limits carry no max_risk_per_trade) now lives in forven.exchange.risk next to
# check_live_loss_at_stop, so the scanner and the manual live open share ONE
# definition. Re-exported under the old private name for the call sites below.


def _guard_open_trade_execution_intent(
    *,
    trade_id: str,
    strategy_id: str,
    asset: str,
    direction: str,
    size: float,
    price: float,
    stop_loss: float | None,
    take_profit: float | None,
    leverage: float,
    trade: dict,
) -> tuple[float | None, float | None]:
    allowed, reason = is_trading_allowed()
    if not allowed:
        raise ValueError(f"trading blocked for trade {trade_id}: {reason}")

    # Entry-side traded-asset assertion: a strategy may only open a position on the
    # asset recorded in its (frozen) strategies.symbol. If the open intent's asset
    # diverges — a stale in-memory mapping or a symbol flip via some unguarded path —
    # refuse it here so a strategy never opens a foreign-asset position. Complements
    # the reconcile-side cross-asset guard (9a4b780) with an entry-side check.
    try:
        with get_db() as _conn:
            _srow = _conn.execute(
                "SELECT symbol FROM strategies WHERE id = ?", (strategy_id,)
            ).fetchone()
    except Exception:
        _srow = None
    if _srow is not None:
        expected_asset = _normalize_strategy_asset(_srow["symbol"], fallback="")
        intent_asset = str(asset or "").strip().upper()
        if expected_asset and intent_asset and expected_asset != intent_asset:
            raise ValueError(
                f"trade {trade_id} cross-asset open blocked: strategy {strategy_id} "
                f"trades {expected_asset}, but the open intent is for {intent_asset} "
                f"(symbol={_srow['symbol']!r}) — refusing a foreign-asset position."
            )

    signal_data = parse_trade_signal_data(trade.get("signal_data"))
    # The scanner sizes paper/live by mirroring the backtest's execution profile
    # and stamps the result here. When present, this guard trusts that
    # authoritative size and skips the risk-budget caps (exact-parity sizing),
    # keeping only the safety gates and a tamper check.
    _sizing_meta = signal_data.get("sizing") if isinstance(signal_data.get("sizing"), dict) else {}
    _mirror_sized = bool(_sizing_meta.get("mirror_sized"))
    resolved_stop_loss = (
        _coerce_positive_float(stop_loss)
        or _coerce_positive_float(signal_data.get("stop_loss"))
        or _coerce_positive_float(signal_data.get("stop_loss_price"))
    )
    resolved_take_profit = (
        _coerce_positive_float(take_profit)
        or _coerce_positive_float(signal_data.get("take_profit"))
        or _coerce_positive_float(signal_data.get("take_profit_price"))
    )

    reference_price = _coerce_positive_float(price)
    if reference_price is None:
        reference_price = (
            _coerce_positive_float(trade.get("entry_price"))
            or _coerce_positive_float(trade.get("fill_entry_price"))
            or _coerce_positive_float(trade.get("signal_entry_price"))
        )
    if reference_price is None:
        raise ValueError(f"trade execution requires a positive reference price for trade {trade_id}")

    requested_risk_pct = (
        _coerce_positive_float(trade.get("risk_pct"))
        or _coerce_positive_float(signal_data.get("risk_pct"))
        or 0.01
    )

    limits = {}
    try:
        limits = dict(get_risk_status().get("limits") or {})
    except Exception:
        limits = {}
    max_risk_per_trade = _coerce_positive_float(limits.get("max_risk_per_trade"))
    if not _mirror_sized and max_risk_per_trade is not None and requested_risk_pct > max_risk_per_trade + 1e-9:
        raise ValueError(
            f"trade {trade_id} risk {requested_risk_pct:.2%} exceeds current per-trade limit {max_risk_per_trade:.2%}"
        )

    reserved_position = _get_registered_position(trade_id)
    if reserved_position is not None:
        reserved_asset = str(reserved_position.get("asset") or "").strip().upper()
        reserved_strategy = str(
            reserved_position.get("strategy_id") or reserved_position.get("strategy") or ""
        ).strip()
        if reserved_asset and reserved_asset != asset:
            raise ValueError(
                f"reserved risk slot mismatch for trade {trade_id}: expected asset {reserved_asset}, got {asset}"
            )
        if reserved_strategy and reserved_strategy != strategy_id:
            raise ValueError(
                f"reserved risk slot mismatch for trade {trade_id}: expected strategy {reserved_strategy}, got {strategy_id}"
            )
    else:
        allowed, alloc_risk, reason = can_open(
            asset=asset,
            direction=direction,
            strategy=strategy_id,
            risk_pct=requested_risk_pct,
            execution_type=str(trade.get("execution_type") or "") or None,
            book=str(trade.get("book") or "") or None,
        )
        if not allowed:
            raise ValueError(f"trade {trade_id} blocked by portfolio risk: {reason}")
        if alloc_risk + 1e-9 < requested_risk_pct:
            raise ValueError(
                f"trade {trade_id} requested risk {requested_risk_pct:.2%} exceeds current allocation {alloc_risk:.2%}: {reason}"
            )

    if resolved_stop_loss is None:
        raise ValueError(f"trade execution requires a protective stop for trade {trade_id}")

    account_equity = _coerce_positive_float(_sizing_meta.get("portfolio_equity")) or _get_account_equity()
    if _mirror_sized:
        # Backtest-mirror size is authoritative: don't re-clamp to a risk-budget
        # max. Guard only against tampering — the executed size must match the
        # units the scanner planned and stamped.
        planned = _coerce_positive_float(_sizing_meta.get("units"))
        if planned is not None:
            tol = max(1e-6, planned * 0.01)
            if abs(float(size) - planned) > tol:
                raise ValueError(
                    f"trade {trade_id} size {float(size):.6f} != planned {planned:.6f} (mirror-sized)"
                )
    else:
        atr_14 = _coerce_positive_float(signal_data.get("atr_14"))
        if atr_14 is None:
            atr_14 = _coerce_positive_float(signal_data.get("atr"))
        max_size, sizing_meta = calculate_position_size(
            asset=asset,
            direction=direction,
            entry_price=float(reference_price),
            stop_loss_price=resolved_stop_loss,
            account_equity=float(account_equity),
            risk_pct=float(requested_risk_pct),
            leverage=float(leverage or 1.0),
            atr_14=atr_14,
        )
        if max_size <= 0:
            raise ValueError(f"trade {trade_id} failed safe-sizing validation: {sizing_meta}")

        size_tolerance = max(1e-6, max_size * 0.001)
        if float(size) > max_size + size_tolerance:
            raise ValueError(
                f"trade {trade_id} requested size {float(size):.6f} exceeds safe max {float(max_size):.6f}"
            )

    # GO-LIVE-1: the operator's go-live per-asset notional ceiling bounds the
    # QUEUED-INTENT live path. NOTE (ORDER-BOUND-1): this guard has exactly one
    # caller — execute_trade_intent. It does NOT cover the legacy per-bar path
    # (_open_via_execution -> _execute_direct), which an earlier version of this
    # comment wrongly claimed; that path is bounded by the ceiling + portfolio
    # budget re-checked inside _execute_direct's open branch.
    if str(trade.get("execution_type") or "").strip().lower() == "live":
        from forven.exchange.risk import check_live_strategy_ceiling
        _cl_ok, _cl_why = check_live_strategy_ceiling(strategy_id, float(size) * float(reference_price))
        if not _cl_ok:
            raise ValueError(f"trade {trade_id} blocked: {_cl_why}")

    risk_plan = _build_entry_risk_plan(
        direction=direction,
        entry_price=float(reference_price),
        stop_loss_price=resolved_stop_loss,
        take_profit_price=resolved_take_profit,
        size=float(size),
        risk_pct=float(requested_risk_pct),
        account_equity=float(account_equity),
        fee_bps=0.0,
        slippage_bps=0.0,
        min_risk_reward_ratio=0.0,
    )
    if not bool(risk_plan.get("valid")):
        raise ValueError(
            f"trade {trade_id} failed trade-risk validation: {risk_plan.get('reason') or 'invalid risk plan'}"
        )
    expected_loss_usd = float(risk_plan.get("expected_loss_usd") or 0.0)
    risk_budget_usd = float(risk_plan.get("risk_budget_usd") or 0.0)
    if expected_loss_usd > risk_budget_usd + 1e-6:
        raise ValueError(
            f"trade {trade_id} risk ${expected_loss_usd:.2f} exceeds budget ${risk_budget_usd:.2f}"
        )

    return resolved_stop_loss, resolved_take_profit


def execute_trade_intent(intent: dict) -> dict[str, object]:
    """Execute a structured trade intent without involving an LLM."""
    if not isinstance(intent, dict):
        raise ValueError("trade execution task requires a structured input payload")

    action = str(intent.get("action") or "").strip().lower()
    trade_id = str(intent.get("trade_id") or "").strip()
    strategy_id = str(intent.get("strategy_id") or intent.get("strategy") or "").strip()
    asset = str(intent.get("asset") or "").strip().upper()
    side = _normalize_execution_side(intent.get("side"), "")
    source = str(intent.get("source") or "scanner").strip() or "scanner"

    if action not in {"open", "close"}:
        raise ValueError(f"unsupported trade execution action: {action or 'unknown'}")
    if not trade_id or not strategy_id or not asset:
        raise ValueError("trade execution task requires action, trade_id, strategy_id, and asset")

    for field in ("price", "size", "stop_loss", "take_profit", "leverage"):
        value = intent.get(field)
        if value is None and field not in ("price", "size"):
            continue
        if isinstance(value, bool) or _coerce_positive_float(value) is None:
            raise ValueError(f"Trade {trade_id} requires a finite positive {field}")
    price, size = float(intent["price"]), float(intent["size"])
    stop_loss = _coerce_positive_float(intent.get("stop_loss"))
    take_profit = _coerce_positive_float(intent.get("take_profit"))
    leverage = float(intent.get("leverage") or 1.0)

    with get_db() as conn:
        trade_row = conn.execute(
            """
            SELECT
                id,
                strategy,
                strategy_id,
                status,
                size,
                asset,
                direction,
                leverage,
                risk_pct,
                entry_price,
                fill_entry_price,
                signal_entry_price,
                execution_type,
                book,
                signal_data
            FROM trades
            WHERE id = ?
            """,
            (trade_id,),
        ).fetchone()

    if not trade_row:
        raise ValueError(f"trade {trade_id} not found")

    trade = dict(trade_row)
    trade_direction = _normalize_execution_side(trade.get("direction"), "")
    if (trade.get("status") != "OPEN" or (trade.get("strategy_id") or trade.get("strategy")) != strategy_id
            or trade.get("asset") != asset or trade.get("execution_type") != "live" or not trade_direction):
        raise ValueError(f"Trade {trade_id} does not match the requested live position. Refresh before submitting.")
    if action == "close" and maker_close.KEY in parse_trade_signal_data(trade.get("signal_data")):
        return {
            "ok": False, "trade_id": trade_id, "pending_close_reconcile": True,
            "error": "A previous close is unresolved. Reconcile the original order before retrying.",
        }
    trade_leverage = float(trade.get("leverage") or leverage)
    if action == "open":
        if side != trade_direction:
            raise ValueError(f"Trade {trade_id} direction does not match the requested side")
        stop_loss, take_profit = _guard_open_trade_execution_intent(
            trade_id=trade_id, strategy_id=strategy_id, asset=asset, direction=trade_direction,
            size=size, price=price, stop_loss=stop_loss, take_profit=take_profit,
            leverage=trade_leverage, trade=trade,
        )
    if (_coerce_positive_float(trade["size"]) is None or size > float(trade["size"])
            or (action == "open" and price != _coerce_positive_float(trade["entry_price"]))):
        raise ValueError(f"Trade {trade_id} price or size exceeds the approved intent. Refresh before submitting.")
    if action == "open":
        claim_live_entry(trade)
    failure = None
    try:
        result = _execute_direct(
            action=action,
            trade_id=trade_id,
            strat_id=strategy_id,
            asset=asset,
            direction=trade_direction,
            size=size,
            price=price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            leverage=trade_leverage,
        )
    except Exception as exc:
        if action == "open" and not isinstance(exc, LiveOpenRefused):
            failure = f"Entry response unavailable ({type(exc).__name__}). Wait for reconciliation."
            result = {}
        else:
            _update_trade_signal_data(
                trade_id,
                {
                    "pending_execution_action": None,
                    "pending_execution_task_id": None,
                    "pending_execution_requested_at": None,
                    "pending_execution_source": None,
                    "last_execution_error": str(exc),
                    "last_execution_error_at": get_now().isoformat(),
                },
            )
            _report_execution_failure(
                strategy_id=strategy_id,
                action=action,
                trade_id=trade_id,
                reason=str(exc),
            )
            raise

    if action == "open":
        receipt = confirm_live_entry(trade_id, error=failure)
        if receipt is None:
            return {
                "ok": False, "action": action, "trade_id": trade_id,
                "pending_open_reconcile": True,
                "error": failure or "Entry fill unconfirmed. Wait for reconciliation.",
            }
        price, size = receipt

    if action == "close":
        close_state = str((result or {}).get("_close_reconcile_state") or "").strip().lower()
        if close_state == "partial":
            # H3: residual kept open + protected (size shrunk on the trade row);
            # do NOT mark the trade closed.
            _update_trade_signal_data(
                trade_id,
                {
                    "pending_execution_action": None,
                    "pending_execution_task_id": None,
                    "pending_execution_requested_at": None,
                    "pending_execution_source": None,
                    "last_execution_completed_at": get_now().isoformat(),
                },
            )
            return {
                "ok": True,
                "action": action,
                "trade_id": trade_id,
                "strategy_id": strategy_id,
                "asset": asset,
                "partial_close": True,
                "residual_size": (result or {}).get("residual_size"),
                "exchange_result": result if isinstance(result, dict) else {"result": result},
            }
        if close_state == "pending":
            _update_trade_signal_data(
                trade_id,
                {
                    "pending_execution_action": None,
                    "pending_execution_task_id": None,
                    "pending_execution_requested_at": None,
                    "pending_execution_source": None,
                    "last_execution_error": None,
                    "last_execution_error_at": None,
                    "last_execution_completed_at": get_now().isoformat(),
                },
            )
            return {
                "ok": True,
                "action": action,
                "trade_id": trade_id,
                "strategy_id": strategy_id,
                "asset": asset,
                "side": trade_direction,
                "size": size,
                "price": price,
                "source": source,
                "pending_close_reconcile": True,
                "exchange_result": result if isinstance(result, dict) else {"result": result},
            }

        entry_price = (
            trade.get("fill_entry_price")
            or trade.get("entry_price")
            or trade.get("signal_entry_price")
            or price
        )
        signed = 1.0 if trade_direction != "short" else -1.0
        pnl_pct = ((float(price) - float(entry_price)) / float(entry_price)) * signed * trade_leverage
        trade_risk_pct = _coerce_positive_float(trade.get("risk_pct")) or 0.01
        pnl_usd = _get_account_equity() * trade_risk_pct * abs(pnl_pct)
        persisted = _close_trade_db(
            trade_id,
            float(price),
            pnl_pct,
            pnl_usd,
            close_reason=str(intent.get("close_reason") or "execution_close"),
            funding_usd=(result or {}).get("funding_since_open_usd"),
            expected_close_client_id=(result or {}).get("maker_close_client_id"),
        )
        if persisted is False:
            return {
                "ok": False, "action": action, "trade_id": trade_id, "pending_close_reconcile": True,
                "error": "Close ownership changed. Reconcile the trade before retrying.",
            }
        retired_orders = _retire_confirmed_protection(trade, result)
        if retired_orders:
            _update_trade_signal_data(
                trade_id,
                {
                    "closed_reduce_only_order_ids": [
                        item.get("oid") for item in retired_orders if item.get("oid")
                    ],
                    "closed_reduce_only_orders_retired_at": get_now().isoformat(),
                },
            )
        release(str(trade_id))

    _update_trade_signal_data(
        trade_id,
        {
            "pending_execution_action": None,
            "pending_execution_task_id": None,
            "pending_execution_requested_at": None,
            "pending_execution_source": None,
            "last_execution_error": None,
            "last_execution_error_at": None,
            "last_execution_completed_at": get_now().isoformat(),
        },
    )

    return {
        "ok": True,
        "action": action,
        "trade_id": trade_id,
        "strategy_id": strategy_id,
        "asset": asset,
        "side": trade_direction,
        "size": size,
        "price": price,
        "source": source,
        "exchange_result": result if isinstance(result, dict) else {"result": result},
    }


def _normalize_strategy_asset(value: object, fallback: str = "BTC") -> str:
    """Normalize strategy symbol/pair values into scanner asset keys."""
    raw = str(value or "").strip().upper()
    if not raw:
        return fallback

    token = raw
    for separator in ("/", ":", "-", "_", " "):
        if separator in token:
            token = token.split(separator, 1)[0]
            break

    for quote in ("USDT", "USD", "PERP"):
        if token.endswith(quote) and len(token) > len(quote):
            token = token[: -len(quote)]
            break

    token = token.strip().upper()
    return token or fallback


def _normalize_strategy_stage(value: object, fallback: str = "quick_screen") -> str:
    normalized = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not normalized:
        return fallback
    if normalized.startswith("paper"):
        return "paper"
    if normalized in {"live", "live_graduated"}:
        return "live_graduated"
    return normalized


def _paper_test_mode_enabled() -> bool:
    enabled = _scanner_bool_setting("paper_test_mode_enabled", False)
    if not enabled:
        return False

    try:
        state = kv_get("paper_service_state", {}) or {}
    except Exception as exc:
        log.debug("Paper test mode state unavailable: %s", exc)
        return enabled
    if not isinstance(state, dict) or not state.get("high_activity_test"):
        return enabled

    expires_at_raw = str(state.get("high_activity_test_expires_at") or "").strip()
    if not expires_at_raw:
        return enabled

    try:
        expires_at = datetime.fromisoformat(expires_at_raw.replace("Z", "+00:00"))
    except Exception:
        return enabled

    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at > datetime.now(timezone.utc):
        return enabled

    try:
        from forven.api_domains.paper import _expire_paper_test_settings

        _expire_paper_test_settings(expires_at_raw)
    except Exception as exc:
        log.warning("Could not auto-disable expired paper test mode: %s", exc)
    # Only a later scan may resume non-test execution. A stale timer, a
    # concurrent settings change or a write failure cannot arm this scan.
    return True


def _paper_test_bypass_gates_enabled() -> bool:
    return _paper_test_mode_enabled() and _scanner_bool_setting("paper_test_bypass_gates_enabled", False)


def _paper_test_high_activity_enabled() -> bool:
    return _paper_test_mode_enabled() and _scanner_bool_setting("paper_test_high_activity_enabled", False)


def _paper_stage_local_execution_only_enabled() -> bool:
    return _scanner_bool_setting("paper_stage_local_execution_only", True)


def _paper_test_local_execution_for(strat: dict) -> bool:
    """True when a strategy should execute LOCALLY (record a SIMULATED fill, place
    NO real order) under paper-stage-local / paper-test settings.

    This is the "no real orders while testing" contract. BOTH execution engines must
    honor it identically: the legacy per-bar manage_positions AND the parity kernel
    (manage_positions_via_kernel). Keeping it in one helper is what prevents the two
    from diverging — the exact gap that let a live-typed strategy place real orders on
    the kernel path under paper-test mode.
    """
    stage = str(strat.get("stage") or strat.get("status") or "").strip().lower()
    is_paper_stage = stage in ("paper", "paper_trading")
    if is_paper_stage and (_paper_stage_local_execution_only_enabled() or not _resolve_hyperliquid_testnet()):
        return True
    # The retired local-only toggle must never authorize a real test order.
    return bool(strat.get("paper_test_simulation")) or _paper_test_mode_enabled()


# ─── Strategy Definitions ─────────────────────────────────────────────────────

STRATEGIES = {
    "S012-ETH": {
        "name": "RSI+ADX+EMA50+EMA200 (ETH)",
        "asset": "ETH",
        "type": "rsi_momentum",
        "params": {
            "rsi_period": 14,
            "rsi_entry": 40,
            "rsi_exit": 60,
            "ema_fast": 50,
            "ema_slow": 200,
            "adx_period": 14,
            "adx_min": 0,
            "risk_pct": 0.01,
            "leverage": 3.0,
        },
        "fitness_v1": 95,
        "fitness_v2": 78.5,
    },
    "S012-SOL": {
        "name": "RSI+ADX+EMA50+EMA200 (SOL)",
        "asset": "SOL",
        "type": "rsi_momentum",
        "params": {
            "rsi_period": 14,
            "rsi_entry": 40,
            "rsi_exit": 60,
            "ema_fast": 50,
            "ema_slow": 200,
            "adx_period": 14,
            "adx_min": 0,
            "risk_pct": 0.01,
            "leverage": 3.0,
        },
        "fitness_v1": 85,
        "fitness_v2": 69.0,
    },
    "S012-BTC": {
        "name": "RSI+ADX+EMA50+EMA200 (BTC)",
        "asset": "BTC",
        "type": "rsi_momentum",
        "params": {
            "rsi_period": 14,
            "rsi_entry": 40,
            "rsi_exit": 60,
            "ema_fast": 50,
            "ema_slow": 200,
            "adx_period": 14,
            "adx_min": 0,
            "risk_pct": 0.01,
            "leverage": 3.0,
        },
        "fitness_v1": 69.2,
        "fitness_v2": 45.6,
    },
    "S016": {
        "name": "EMA20/50 Cross + EMA200 (SOL)",
        "asset": "SOL",
        "type": "ema_cross",
        "params": {
            "ema_fast": 20,
            "ema_slow": 50,
            "ema_regime": 200,
            "adx_period": 14,
            "adx_min": 0,
            "risk_pct": 0.01,
            "leverage": 3.0,
        },
        "fitness_v1": 60.51,
        "fitness_v2": None,
    },
    "S018": {
        "name": "EMA20/50 Cross + EMA200 (BTC)",
        "asset": "BTC",
        "type": "ema_cross",
        "params": {
            "ema_fast": 20,
            "ema_slow": 50,
            "ema_regime": 200,
            "adx_period": 14,
            "adx_min": 0,
            "risk_pct": 0.01,
            "leverage": 3.0,
        },
        "fitness_v1": 60.66,
        "fitness_v2": None,
    },
    "S025-KC-ETH": {
        "name": "Keltner Channel Breakout (ETH)",
        "asset": "ETH",
        "type": "keltner",
        "params": {
            "kc_period": 20,
            "kc_mult": 1.5,
            "adx_period": 14,
            "adx_min": 0,
            "risk_pct": 0.01,
            "leverage": 3.0,
        },
        "fitness_v2": 68.7,
    },
    "S025-KC-SOL": {
        "name": "Keltner Channel Breakout (SOL, tuned)",
        "asset": "SOL",
        "type": "keltner",
        "params": {
            "kc_period": 20,
            "kc_mult": 1.8,
            "adx_period": 14,
            "adx_min": 0,
            "risk_pct": 0.01,
            "leverage": 3.0,
        },
        "fitness_v2": 73.1,
    },
    "S026-BB-ETH": {
        "name": "Bollinger Band Breakout (ETH)",
        "asset": "ETH",
        "type": "bollinger",
        "params": {
            "bb_period": 20,
            "bb_std": 1.5,
            "adx_period": 14,
            "adx_min": 0,
            "risk_pct": 0.01,
            "leverage": 3.0,
        },
        "fitness_v2": 66.3,
    },
    "S027-FUND-BTC": {
        "name": "Funding Rate Mean Reversion (BTC)",
        "asset": "BTC",
        "type": "funding",
        "params": {
            "entry_threshold": 0.00001,
            "exit_threshold": 0.000005,
            "regime_ema200": True,
            "risk_pct": 0.01,
            "leverage": 3.0,
        },
        "fitness_v2": 66.9,
    },
    "S030-MACD-ETH": {
        "name": "MACD 5/13/3 + EMA200 (ETH)",
        "asset": "ETH",
        "type": "macd",
        "params": {
            "fast": 5,
            "slow": 13,
            "signal": 3,
            "ema_regime": 200,
            "adx_min": 0,
            "risk_pct": 0.01,
            "leverage": 3.0,
        },
        "fitness_v2": 61.8,
    },
    "S031-WR-ETH": {
        "name": "Williams %R Mean Reversion (ETH)",
        "asset": "ETH",
        "type": "williams_r",
        "params": {
            "wr_period": 14,
            "wr_oversold": -80,
            "wr_overbought": -20,
            "adx_period": 14,
            "adx_max": 25,
            "risk_pct": 0.01,
            "leverage": 3.0,
        },
        "fitness_v2": None,
    },
    "S031-WR-BTC": {
        "name": "Williams %R Mean Reversion (BTC)",
        "asset": "BTC",
        "type": "williams_r",
        "params": {
            "wr_period": 14,
            "wr_oversold": -80,
            "wr_overbought": -20,
            "adx_period": 14,
            "adx_max": 25,
            "risk_pct": 0.01,
            "leverage": 3.0,
        },
        "fitness_v2": None,
    },
    "S032-STOCH-ETH": {
        "name": "Stochastic Mean Reversion (ETH)",
        "asset": "ETH",
        "type": "stochastic",
        "params": {
            "k_period": 14,
            "d_period": 3,
            "k_oversold": 20,
            "k_overbought": 80,
            "adx_period": 14,
            "adx_max": 25,
            "risk_pct": 0.01,
            "leverage": 3.0,
        },
        "fitness_v2": None,
    },
    "S032-STOCH-BTC": {
        "name": "Stochastic Mean Reversion (BTC)",
        "asset": "BTC",
        "type": "stochastic",
        "params": {
            "k_period": 14,
            "d_period": 3,
            "k_oversold": 20,
            "k_overbought": 80,
            "adx_period": 14,
            "adx_max": 25,
            "risk_pct": 0.01,
            "leverage": 3.0,
        },
        "fitness_v2": None,
    },
}


# ─── Data Fetching ────────────────────────────────────────────────────────────

def fetch_candles(
    coin: str,
    bars: int = 300,
    interval: str = "1h",
    max_cache_age_seconds: float | None = None,
    venue_fallback: bool = False,
) -> pd.DataFrame:
    """Load OHLCV candles (cache-first) for strategy evaluation.

    ``max_cache_age_seconds`` overrides the shared ``_CANDLE_CACHE_STALE_SECONDS``
    threshold for callers that need a tighter freshness bound than the default
    180s (e.g. a 1m fill-now read, where the shared cache's 180s window would let
    a fill land up to 3 candles stale instead of the intended <=1 bar).

    ``venue_fallback`` (live strategies only): when the Binance fetch fails, read
    the same window from HyperLiquid — the venue the live position is actually on —
    instead of skipping the scan. A Binance outage or IP ban must not leave a
    real-money position without exit management. The HL frame is not published to
    the shared (Binance) cache, so paper never trades on it.
    """
    normalized_coin = str(coin or "").strip().upper()
    required_bars = max(int(bars), 1)
    resolved_interval = str(interval or "1h").strip().lower() or "1h"

    # Simulation mode override
    from forven.sim.clock import is_sim_active, get_now
    if is_sim_active():
        end_ms = int(get_now().timestamp() * 1000)

        # Try pre-fetch cache first — but, mirroring the live path's RESTART-1
        # coverage gate, only serve it when it actually COVERS the request. The
        # sim branch used to return ANY non-empty cache, so an under-prefetched
        # window silently truncated the sim frame (short indicator warmups,
        # kernel replays losing exit enforcement).
        from forven.sim.data_pump import get_cached_candles
        cached = get_cached_candles(normalized_coin, resolved_interval, end_ms, required_bars)
        if cached is not None and not cached.empty and len(cached) >= required_bars:
            return cached

        # Cache miss or short cache: fetch the full window at the sim's
        # virtual end time. If the venue can't serve more than the cache had,
        # fall back to the (short) cache rather than failing the scan.
        try:
            df = fetch_hyperliquid_candles(
                normalized_coin,
                bars=required_bars,
                interval=resolved_interval,
                end_time=end_ms,
                clean=True,
            )
        except Exception as exc:
            if cached is not None and not cached.empty:
                log.warning(
                    "[%s] sim cache short (%d/%d bars @ %s) and direct fetch failed (%s) — "
                    "serving the truncated cache",
                    normalized_coin, len(cached), required_bars, resolved_interval, exc,
                )
                return cached
            raise
        if cached is not None and not cached.empty and len(df) <= len(cached):
            return cached
        return df

    stale_threshold = (
        _CANDLE_CACHE_STALE_SECONDS if max_cache_age_seconds is None else max(float(max_cache_age_seconds), 0.0)
    )
    # A deep replay cannot fit in the shared snapshot. Avoid a SQLite read,
    # JSON decode and DataFrame conversion on every leg of the same replay.
    # Cache-only installations still need the snapshot, even when short.
    deep_replay = required_bars > MAX_SNAPSHOT_ROWS
    if not deep_replay or not _scanner_bool_setting("scanner_allow_direct_market_fetch", True):
        cached_rows, cache_age = load_candle_snapshot(normalized_coin, interval=resolved_interval)
        cached_df = ohlcv_rows_to_dataframe(cached_rows)
        # Require both age freshness AND no bar boundary crossed since the snapshot
        # was captured (mirrors _fetch_memo_fresh so a bar-close scan never serves
        # a stale pre-close snapshot for up to 180s).
        cache_fresh = (
            cache_age is None
            or _fetch_memo_fresh(time.time() - float(cache_age), resolved_interval, stale_threshold)
        )
        if len(cached_df) >= required_bars and cache_fresh:
            return cached_df.tail(required_bars)

        if deep_replay or not _scanner_bool_setting("scanner_allow_direct_market_fetch", True):
            # Direct fetch disabled (strict no-fallback): serve the cache even if short or
            # stale (better than a hard failure), but make a truncated kernel window VISIBLE
            # so a silently-shortened replay can't strand a long-held position unnoticed.
            if not cached_df.empty:
                if len(cached_df) < required_bars:
                    log.warning(
                        "[%s] candle cache holds %d rows < requested %d (%s) and direct fetch is "
                        "disabled — kernel replay window TRUNCATED; a long-held position can lose "
                        "exit enforcement. Raise the daemon cache window or enable direct fetch.",
                        normalized_coin, len(cached_df), required_bars, resolved_interval,
                    )
                return cached_df.tail(required_bars)
            raise RuntimeError(f"Candle cache unavailable/stale for {normalized_coin}")

    # Source-aware (Binance by default): paper trades on the SAME exchange the
    # backtest validates on, so signals/fills match. No silent HL fallback.
    try:
        df = _single_flight_market_candles(normalized_coin, resolved_interval, required_bars, stale_threshold)
    except Exception as exc:
        if not venue_fallback or resolve_market_data_source() != "binance":
            raise
        log.warning(
            "[%s] Binance candles unavailable for %s (%s) — live fallback to HyperLiquid candles",
            normalized_coin, resolved_interval, exc,
        )
        return fetch_hyperliquid_candles(
            normalized_coin, bars=required_bars, interval=resolved_interval, clean=True,
        ).tail(required_bars)
    return df.tail(required_bars)


def _fetch_memo_fresh(fetched_at: float, interval: str, max_age: float) -> bool:
    """A memoized fetch is reusable while it is younger than ``max_age`` AND no bar
    of ``interval`` has closed since it was taken (so a new closed bar is never missed)."""
    now = time.time()
    if now - fetched_at > max_age:
        return False
    interval_s = INTERVAL_TO_MS.get(interval, 0) / 1000.0
    return interval_s <= 0 or int(now // interval_s) == int(fetched_at // interval_s)


def _single_flight_market_candles(coin: str, interval: str, required_bars: int, max_age: float) -> pd.DataFrame:
    """Direct candle fetch shared by every concurrent/subsequent caller of the same
    (coin, interval): one caller fetches, the rest wait on its lock and reuse the
    result (or its failure, for ``_FETCH_FAILURE_TTL_SECONDS``)."""
    key = (coin, interval)
    with _FETCH_MEMO_LOCK:
        key_lock = _FETCH_KEY_LOCKS.setdefault(key, threading.Lock())
    with key_lock:
        memo = _FETCH_MEMO.get(key)
        if memo is not None:
            fetched_at, value, bars = memo
            if isinstance(value, Exception):
                if time.time() - fetched_at <= _FETCH_FAILURE_TTL_SECONDS:
                    raise value
            elif bars >= required_bars and _fetch_memo_fresh(fetched_at, interval, max_age):
                return value.copy()
        fetch_bars = max(required_bars, _CANDLE_CACHE_BARS)
        try:
            df = fetch_market_candles(coin, bars=fetch_bars, interval=interval, clean=True)
        except Exception as exc:
            _FETCH_MEMO[key] = (time.time(), exc, 0)
            raise
        _FETCH_MEMO[key] = (time.time(), df, fetch_bars)
        try:
            # The snapshot serves requests of up to MAX_SNAPSHOT_ROWS bars;
            # converting and storing a deeper window only cost time and space.
            snapshot_rows = min(fetch_bars, MAX_SNAPSHOT_ROWS)
            publish_candle_snapshot(
                coin,
                dataframe_to_ohlcv_rows(df, max_rows=snapshot_rows),
                "scanner_fallback",
                interval=interval,
                max_rows=snapshot_rows,
            )
        except Exception as exc:
            log.debug("Failed to publish scanner fallback candle cache for %s: %s", coin, exc)
        return df.copy()


def _enrich_scan_frame(df: pd.DataFrame, asset: str, timeframe: str) -> pd.DataFrame:
    """Join the same supplementary columns backtests see into the scan frame.

    Custom strategies gate their signals on enrichment columns (funding_rate,
    taker_buy_sell_ratio, ls_ratio, open_interest, ...). Their backtests run on
    enriched frames, but the scanner used to hand them raw OHLCV — so a
    funding/order-flow strategy could pass the whole gauntlet and then sit
    silently dead in paper, returning none-signals on every scan forever.

    Mirrors the backtest recipe exactly (see backtest.load_backtest_candles):
    funding/OI come from _enrich_with_market_data (source-aware — Binance by
    default, expressed per-hour, so backtest and paper agree on one venue);
    data_manager.enrich adds order-flow streams only.
    """
    if df is None or df.empty:
        return df
    try:
        from forven.strategies.backtest import _enrich_with_market_data

        df = _enrich_with_market_data(df, asset)
    except Exception as exc:
        log.warning("Scan funding/OI enrichment skipped for %s: %s", asset, exc)
    try:
        from forven.data_manager import data_manager

        # data_manager resolves the order-flow parquet via symbol_to_fs, which needs
        # the canonical PAIR form ("BTC/USDT" -> "BTC-USDT/"). A bare token ("BTC")
        # resolves to a nonexistent "BTC/" dir, _merge_asof_parquet silently returns
        # the frame unchanged, and taker_buy_sell_ratio / ls_ratio never join — which
        # permanently dead-ends any strategy that gates on them (taker_flow, obi_micro
        # hit their unconditional no-entry early-return on every scan forever). The
        # backtest dataset path passes the full pair, so this was a silent
        # backtest/paper data-parity gap. Pass the pair form here too.
        enrich_symbol = asset if "/" in str(asset) else f"{asset}/USDT"
        from forven.strategies.backtest import _order_flow_exclude_streams

        df = data_manager.enrich(
            df, enrich_symbol, timeframe, exclude_streams=_order_flow_exclude_streams(df)
        )
    except Exception as exc:
        log.warning("Scan order-flow enrichment skipped for %s/%s: %s", asset, timeframe, exc)
    # Same frame shape as the backtest: every enrichment column, NaN when absent.
    from forven.strategies.data_availability import ensure_enrichment_columns

    return ensure_enrichment_columns(df)


# Enriched scan frames shared across a pass. At a bar close every paper leg on the
# same coin and timeframe enriched an identical candle frame by itself: ~800 legs on
# ~20 coins, and enrichment (funding/OI and order-flow parquet joins) was ~3 s a leg,
# the largest cost of the 00:00 close pass (2026-11-06). The frame depends only on
# its candles, coin and timeframe, so the first leg enriches it and the rest get a
# copy. Entries live for one pass (TTL), and concurrent legs wait for the one
# computing instead of repeating it. Live legs keep enriching fresh.
_ENRICHED_FRAME_TTL_SECONDS = 120.0
_ENRICHED_FRAME_MAX_ENTRIES = 128
_ENRICHED_FRAME_CACHE: OrderedDict[tuple, tuple[float, tuple, pd.DataFrame]] = OrderedDict()
_ENRICHED_FRAME_LOCKS: WeakValueDictionary[tuple, threading.Lock] = WeakValueDictionary()
_ENRICHED_FRAME_GUARD = threading.Lock()


def _scan_frame_signature(df: pd.DataFrame) -> tuple:
    """Identify all closed inputs, including restatements that leave the last bar unchanged."""
    # Most scanner inputs are homogeneous OHLCV, so hash the underlying
    # numbers directly. Avoid a lossy common dtype for mixed columns.
    types = tuple(df.dtypes)
    if (
        isinstance(df.index, pd.DatetimeIndex) and types and len(set(types)) == 1
        and isinstance(types[0], np.dtype) and types[0].kind in "biuf"
    ):
        values = df.to_numpy(copy=False)
        digest = hashlib.sha256(df.index.asi8.tobytes())
        digest.update(values.tobytes())
        content = (tuple(df.columns), values.dtype.str, digest.digest())
    else:
        from forven.strategies.experiment_evidence import frame_fingerprint

        content = frame_fingerprint(df)
    return (
        df.shape, str(df.index.dtype), df.index.name, content,
        json.dumps(df.attrs.get("forven_candle_source"), sort_keys=True, default=str),
        str(_scanner_settings().get("market_data_source", "binance")),
    )


def _enriched_frame_key(df: pd.DataFrame, asset: str, timeframe: str) -> tuple | None:
    try:
        return (
            str(asset or "").strip().upper(), str(timeframe or "").strip().lower(),
            _scan_frame_signature(df),
        )
    except Exception:
        # Unhashable or transient inputs are evaluated fresh, never reused.
        return None


def _shared_enriched_scan_frame(df: pd.DataFrame, asset: str, timeframe: str) -> pd.DataFrame:
    """Compute enrichment once per market and identical input frame."""
    if df is None or df.empty:
        return _enrich_scan_frame(df, asset, timeframe)
    key = _enriched_frame_key(df, asset, timeframe)
    if key is None:
        return _enrich_scan_frame(df.copy(), asset, timeframe)
    market, signature = key[:2], key[2]
    # Only in-flight callers need a strong reference to a market lock.
    with _ENRICHED_FRAME_GUARD:
        lock = _ENRICHED_FRAME_LOCKS.setdefault(market, threading.Lock())
    with lock:
        now = time.monotonic()
        with _ENRICHED_FRAME_GUARD:
            hit = _ENRICHED_FRAME_CACHE.get(market)
            if hit is not None and (now - hit[0]) > _ENRICHED_FRAME_TTL_SECONDS:
                del _ENRICHED_FRAME_CACHE[market]
                hit = None
            if hit is not None and hit[1] == signature:
                _ENRICHED_FRAME_CACHE.move_to_end(market)
        if hit is not None and hit[1] == signature:
            return hit[2].copy()
        enriched = _enrich_scan_frame(df.copy(), asset, timeframe)
        if enriched is not None and not enriched.empty:
            stored = enriched.copy()
            with _ENRICHED_FRAME_GUARD:
                _ENRICHED_FRAME_CACHE[market] = (time.monotonic(), signature, stored)
                _ENRICHED_FRAME_CACHE.move_to_end(market)
                if len(_ENRICHED_FRAME_CACHE) > _ENRICHED_FRAME_MAX_ENTRIES:
                    _ENRICHED_FRAME_CACHE.popitem(last=False)
        return enriched


def _clear_enriched_frame_cache() -> None:
    with _ENRICHED_FRAME_GUARD:
        _ENRICHED_FRAME_CACHE.clear()


# ─── Technical Indicators ─────────────────────────────────────────────────────

def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    """Wilder's RSI (RMA-smoothed average gain/loss).

    Matches TradingView/Binance `ta.rsi` and the canonical `indicators._rsi`, so the
    scanner's builtin RSI strategies fire on the SAME bars as the chart and backtest.
    (Was an SMA basis / Cutler's RSI, which drifted the triggers.)
    """
    delta = series.diff()
    n = max(int(period), 1)
    gain = delta.clip(lower=0).ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()
    rs = gain / loss.clip(lower=1e-9)
    return 100 - (100 / (1 + rs))


def adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Average Directional Index."""
    high, low, close = df["high"], df["low"], df["close"]
    tr = pd.concat([
        high - low,
        (high - close.shift()).abs(),
        (low - close.shift()).abs(),
    ], axis=1).max(axis=1)
    dm_pos = ((high - high.shift()) > (low.shift() - low)).astype(float) * (high - high.shift()).clip(lower=0)
    dm_neg = ((low.shift() - low) > (high - high.shift())).astype(float) * (low.shift() - low).clip(lower=0)
    atr = tr.ewm(span=period, adjust=False).mean()
    di_pos = 100 * dm_pos.ewm(span=period, adjust=False).mean() / atr.clip(lower=1e-9)
    di_neg = 100 * dm_neg.ewm(span=period, adjust=False).mean() / atr.clip(lower=1e-9)
    dx = 100 * (di_pos - di_neg).abs() / (di_pos + di_neg).clip(lower=1e-9)
    return dx.ewm(span=period, adjust=False).mean()


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Average True Range."""
    high, low, close = df["high"], df["low"], df["close"]
    tr = pd.concat(
        [
            high - low,
            (high - close.shift()).abs(),
            (low - close.shift()).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.rolling(period).mean()


def stochastic(df: pd.DataFrame, k_period: int = 14, d_period: int = 3) -> pd.DataFrame:
    """Stochastic Oscillator."""
    d = df.copy()
    low_min = d["low"].rolling(window=k_period).min()
    high_max = d["high"].rolling(window=k_period).max()
    d["stoch_k"] = 100 * (d["close"] - low_min) / (high_max - low_min)
    d["stoch_d"] = d["stoch_k"].rolling(window=d_period).mean()
    return d[["stoch_k", "stoch_d"]]


def williams_r(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Williams %R oscillator. Returns values in [-100, 0] range."""
    high_max = df["high"].rolling(window=period).max()
    low_min = df["low"].rolling(window=period).min()
    return -100 * (high_max - df["close"]) / (high_max - low_min).clip(lower=1e-9)


def rsi_momentum_thresholds(
    *,
    prev_rsi: float,
    curr_rsi: float,
    curr_close: float,
    curr_ema_fast: float,
    curr_ema_slow: float,
    curr_adx: float,
    rsi_entry: float,
    rsi_exit: float,
    adx_min: float,
) -> tuple[bool, bool]:
    """Pure threshold logic for RSI-momentum entry/exit decisions."""
    trend_ok = curr_close > curr_ema_fast or curr_ema_fast > curr_ema_slow
    adx_ok = curr_adx >= adx_min
    crossed_entry = prev_rsi < rsi_entry and curr_rsi >= rsi_entry
    in_entry_zone = rsi_entry <= curr_rsi <= (rsi_entry + 25)
    entry_signal = (crossed_entry or (trend_ok and in_entry_zone)) and adx_ok
    exit_signal = curr_rsi >= rsi_exit
    return bool(entry_signal), bool(exit_signal)


def ema_cross_thresholds(
    *,
    prev_ema_fast: float,
    prev_ema_slow: float,
    curr_ema_fast: float,
    curr_ema_slow: float,
    curr_close: float,
    curr_adx: float,
    adx_min: float,
) -> tuple[bool, bool]:
    """Pure threshold logic for EMA-cross entry/exit decisions."""
    adx_ok = curr_adx >= adx_min
    cross_up = prev_ema_fast <= prev_ema_slow and curr_ema_fast > curr_ema_slow
    cross_down = prev_ema_fast >= prev_ema_slow and curr_ema_fast < curr_ema_slow
    ema_bullish = curr_ema_fast >= curr_ema_slow
    price_above_fast = curr_close >= curr_ema_fast
    entry_signal = (cross_up or ema_bullish or price_above_fast) and adx_ok
    exit_signal = cross_down
    return bool(entry_signal), bool(exit_signal)


# ─── Composite Signal Factors ─────────────────────────────────────────────────
# New factors for multi-signal composite strategies. All functions degrade
# gracefully when required columns are absent (return neutral Series).


def open_interest_change(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Rolling % change in open interest. Returns zeros if oi column absent."""
    if "open_interest" not in df.columns:
        return pd.Series(0.0, index=df.index)
    return df["open_interest"].pct_change(periods=period).fillna(0.0)


def oi_surge(df: pd.DataFrame, threshold: float = 0.05, period: int = 14) -> pd.Series:
    """Boolean Series: OI change exceeds threshold. Returns False Series if oi absent."""
    return open_interest_change(df, period=period).abs() > threshold


def oi_price_divergence(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Boolean Series: price rising while OI falling (weakening trend). Returns False if oi absent."""
    if "open_interest" not in df.columns:
        return pd.Series(False, index=df.index)
    price_up = df["close"].diff(period) > 0
    oi_down = df["open_interest"].diff(period) < 0
    return price_up & oi_down


def vwap(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """Rolling VWAP over a lookback window. Falls back to SMA if volume absent."""
    if "volume" not in df.columns or df["volume"].eq(0).all():
        return df["close"].rolling(period).mean().ffill().fillna(df["close"])
    typical = (df["high"] + df["low"] + df["close"]) / 3
    vol = df["volume"]
    return (typical * vol).rolling(period).sum() / vol.rolling(period).sum().clip(lower=1e-9)


def vwap_bands(df: pd.DataFrame, period: int = 20, multiplier: float = 2.0) -> pd.DataFrame:
    """VWAP ± std deviation bands. Returns DataFrame with columns: vwap, upper, lower."""
    vwap_line = vwap(df, period=period)
    typical = (df["high"] + df["low"] + df["close"]) / 3
    std = typical.rolling(period).std().fillna(0.0)
    return pd.DataFrame({
        "vwap": vwap_line,
        "upper": vwap_line + multiplier * std,
        "lower": vwap_line - multiplier * std,
    }, index=df.index)


def vwap_distance(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """% distance of close from VWAP. Positive = above VWAP."""
    vwap_line = vwap(df, period=period)
    return ((df["close"] - vwap_line) / vwap_line.clip(lower=1e-9)).fillna(0.0)


def vwap_slope(df: pd.DataFrame, vwap_period: int = 20, slope_period: int = 10) -> pd.Series:
    """Rolling slope of VWAP (normalised by VWAP level). Positive = rising."""
    vwap_line = vwap(df, period=vwap_period)
    return vwap_line.diff(slope_period).div(vwap_line.clip(lower=1e-9)).fillna(0.0)


def btc_correlation(df: pd.DataFrame, btc_df: "pd.DataFrame | None" = None, period: int = 24) -> pd.Series:
    """Rolling Pearson correlation of asset returns to BTC returns.
    Returns zeros if btc_df is None or has insufficient overlap."""
    if btc_df is None or btc_df.empty:
        return pd.Series(0.0, index=df.index)
    asset_ret = df["close"].pct_change()
    btc_ret = btc_df["close"].pct_change().reindex(df.index)
    return asset_ret.rolling(period).corr(btc_ret).fillna(0.0)


def btc_beta(df: pd.DataFrame, btc_df: "pd.DataFrame | None" = None, period: int = 24) -> pd.Series:
    """Rolling beta of asset vs BTC (cov / var_btc). Returns zeros if btc_df absent."""
    if btc_df is None or btc_df.empty:
        return pd.Series(0.0, index=df.index)
    asset_ret = df["close"].pct_change()
    btc_ret = btc_df["close"].pct_change().reindex(df.index)
    cov = asset_ret.rolling(period).cov(btc_ret).fillna(0.0)
    var_btc = btc_ret.rolling(period).var().clip(lower=1e-9).fillna(1.0)
    return (cov / var_btc).fillna(0.0)


def funding_rate_zscore(df: pd.DataFrame, period: int = 48) -> pd.Series:
    """Z-score of funding rate vs rolling mean. Returns zeros if funding_rate absent."""
    if "funding_rate" not in df.columns:
        return pd.Series(0.0, index=df.index)
    fr = df["funding_rate"]
    mean = fr.rolling(period).mean()
    std = fr.rolling(period).std().clip(lower=1e-9)
    return ((fr - mean) / std).fillna(0.0)


def funding_extreme(df: pd.DataFrame, threshold: float = 2.0, period: int = 48) -> pd.Series:
    """Boolean Series: funding rate z-score exceeds threshold (long or short extreme)."""
    return funding_rate_zscore(df, period=period).abs() > threshold


# ─── Signal Checkers ──────────────────────────────────────────────────────────

def check_s012_signal(df: pd.DataFrame, p: dict) -> dict:
    """S012: RSI crosses above rsi_entry AND ADX > adx_min. EMA200 filter relaxed for testnet."""
    p = p or {}
    rsi_period = int(p.get("rsi_period", 14))
    rsi_entry = float(p.get("rsi_entry", 40))
    rsi_exit = float(p.get("rsi_exit", 60))
    ema_fast_period = int(p.get("ema_fast", 50))
    ema_slow_period = int(p.get("ema_slow", 200))
    adx_period = int(p.get("adx_period", 14))
    adx_min = float(p.get("adx_min", 0))

    df = df.copy()
    price_fallback = float(df["close"].iloc[-1]) if not df.empty else 0.0
    df["rsi"] = rsi(df["close"], rsi_period)
    df["ema_fast"] = df["close"].ewm(span=ema_fast_period, adjust=False).mean()
    df["ema_slow"] = df["close"].ewm(span=ema_slow_period, adjust=False).mean()
    df["adx_val"] = adx(df, adx_period)
    df["atr_14"] = atr(df, 14)
    df = df.dropna()
    if len(df) < 2:
        return {
            "price": round(price_fallback, 4),
            "rsi": 0.0,
            "ema_fast": 0.0,
            "ema_slow": 0.0,
            "adx": 0.0,
            "atr_14": 0.0,
            "trend_ok": False,
            "entry_signal": False,
            "exit_signal": False,
            "direction": "long",
        }

    curr, prev = df.iloc[-1], df.iloc[-2]
    price = curr["close"]
    trend_ok = curr["close"] > curr["ema_fast"] or curr["ema_fast"] > curr["ema_slow"]
    entry_signal, exit_signal = rsi_momentum_thresholds(
        prev_rsi=float(prev["rsi"]),
        curr_rsi=float(curr["rsi"]),
        curr_close=float(curr["close"]),
        curr_ema_fast=float(curr["ema_fast"]),
        curr_ema_slow=float(curr["ema_slow"]),
        curr_adx=float(curr["adx_val"]),
        rsi_entry=float(rsi_entry),
        rsi_exit=float(rsi_exit),
        adx_min=float(adx_min),
    )

    return {
        "price": round(price, 4),
        "rsi": round(curr["rsi"], 1),
        "ema_fast": round(curr["ema_fast"], 4),
        "ema_slow": round(curr["ema_slow"], 4),
        "adx": round(curr["adx_val"], 1),
        "atr_14": round(curr["atr_14"], 6),
        "trend_ok": trend_ok,
        "entry_signal": entry_signal,
        "exit_signal": exit_signal,
        "direction": "long",
    }


def check_keltner_signal(df: pd.DataFrame, p: dict) -> dict:
    """KC breakout: price closes above upper Keltner band + ADX filter. EMA200 relaxed for testnet."""
    d = df.copy()
    p = p or {}
    # Support multiple naming conventions for period
    kp = p.get("keltner_period") or p.get("keltner_window") or p.get("kc_period", 20)
    d["kc_mid"] = d["close"].ewm(span=kp, adjust=False).mean()
    high_series, low_series, close_series = d["high"], d["low"], d["close"]
    tr = pd.concat(
        [
            (high_series - low_series),
            (high_series - close_series.shift()).abs(),
            (low_series - close_series.shift()).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr_kc = tr.ewm(span=kp, adjust=False).mean()
    # Support multiple naming conventions for multiplier
    km = p.get("atr_multiplier") or p.get("keltner_mult") or p.get("keltner_multiplier") or p.get("kc_mult", 2.0)
    d["kc_upper"] = d["kc_mid"] + km * atr_kc
    d["kc_lower"] = d["kc_mid"] - km * atr_kc
    d["adx_val"] = adx(d, p.get("adx_period", 14))
    d["atr_14"] = atr(d, 14)
    d = d.dropna()

    direction = str(p.get("position") or p.get("direction") or "long").strip().lower() or "long"
    if len(d) < 2:
        price_fallback = float(df["close"].iloc[-1]) if not df.empty else 0.0
        return {
            "price": round(price_fallback, 4),
            "kc_mid": 0.0,
            "kc_upper": 0.0,
            "kc_lower": 0.0,
            "adx": 0.0,
            "atr_14": 0.0,
            "entry_signal": False,
            "exit_signal": False,
            "direction": direction,
        }

    curr, prev = d.iloc[-1], d.iloc[-2]
    price = curr["close"]
    if direction == "short":
        breakout_down = prev["close"] >= prev["kc_lower"] and curr["close"] < curr["kc_lower"]
        near_lower = curr["close"] < curr["kc_mid"] and (curr["close"] - curr["kc_lower"]) / max(curr["close"], 1e-9) < 0.008
        entry_signal = (breakout_down or near_lower) and curr["adx_val"] >= float(p.get("adx_min", 0))
        exit_signal = curr["close"] > curr["kc_mid"]
    else:
        breakout_up = prev["close"] <= prev["kc_upper"] and curr["close"] > curr["kc_upper"]
        near_upper = curr["close"] > curr["kc_mid"] and (curr["kc_upper"] - curr["close"]) / curr["close"] < 0.008
        entry_signal = (breakout_up or near_upper) and curr["adx_val"] >= float(p.get("adx_min", 0))
        exit_signal = curr["close"] < curr["kc_mid"]

    return {
        "price": round(price, 4),
        "kc_mid": round(curr["kc_mid"], 4),
        "kc_upper": round(curr["kc_upper"], 4),
        "kc_lower": round(curr["kc_lower"], 4),
        "adx": round(curr["adx_val"], 1),
        "atr_14": round(curr["atr_14"], 6),
        "entry_signal": entry_signal,
        "exit_signal": exit_signal,
        "direction": direction,
    }


def check_funding_signal(df: pd.DataFrame, p: dict, coin: str = "BTC") -> dict:
    """Funding rate mean reversion: LONG when funding extremely negative, exit when neutral."""
    try:
        funding = fetch_market_funding_rate(coin)
        if funding is None:
            return {"price": df.iloc[-1]["close"], "funding": 0, "adx": 0, "entry_signal": False, "exit_signal": False, "direction": "long"}
    except Exception:
        return {"price": df.iloc[-1]["close"], "funding": 0, "adx": 0, "entry_signal": False, "exit_signal": False, "direction": "long"}

    d = df.copy()
    d["atr_14"] = atr(d, 14)
    d = d.dropna()
    curr = d.iloc[-1]
    price = curr["close"]

    entry_threshold = p.get("entry_threshold", 0.00001)
    exit_threshold = p.get("exit_threshold", 0.000005)

    direction = "short" if funding > 0 else "long"
    entry_signal = abs(funding) > entry_threshold
    exit_signal = abs(funding) < exit_threshold

    return {
        "price": round(price, 4),
        "funding": funding,
        "adx": 0,
        "atr_14": round(curr["atr_14"], 6),
        "entry_signal": entry_signal,
        "exit_signal": exit_signal,
        "direction": direction,
    }


def check_funding_direction_signal(df: pd.DataFrame, p: dict, coin: str = "BTC") -> dict:
    """Funding direction momentum: track funding rate changes and signal direction shifts.
    
    Entry: funding rate direction is reversing (moving toward zero from extreme)
    Exit: direction stalls or reaches neutral
    """
    try:
        # Get current funding rate
        funding = fetch_market_funding_rate(coin)
        if funding is None:
            return {"price": df.iloc[-1]["close"], "funding": 0, "funding_direction": 0, "adx": 0, "entry_signal": False, "exit_signal": False, "direction": "long"}
    except Exception:
        return {"price": df.iloc[-1]["close"], "funding": 0, "funding_direction": 0, "adx": 0, "entry_signal": False, "exit_signal": False, "direction": "long"}

    d = df.copy()
    d["atr_14"] = atr(d, 14)
    d = d.dropna()
    curr = d.iloc[-1]
    price = curr["close"]

    # Use historical funding to detect direction (simulated from current rate)
    # In production, this would track funding over time
    # For now, we use the sign and magnitude to infer direction
    direction_threshold = p.get("direction_threshold", 0.00003)  # Threshold for direction change
    
    # funding_direction: positive = funding becoming more positive (bearish for long)
    # negative = funding becoming more negative (bullish for long)
    funding_direction = 1 if funding > direction_threshold else (-1 if funding < -direction_threshold else 0)
    
    # Entry: funding direction is reversing toward neutral from extreme
    # Long entry: funding was very positive, now moving toward zero (direction going from + to 0)
    # Short entry: funding was very negative, now moving toward zero (direction going from - to 0)
    extreme_threshold = p.get("extreme_threshold", 0.00005)
    entry_signal = (funding > extreme_threshold and funding_direction == 0) or \
                   (funding < -extreme_threshold and funding_direction == 0)
    # Exit: when funding reaches neutral or reverses
    exit_threshold = p.get("exit_threshold", 0.00001)
    exit_signal = abs(funding) < exit_threshold

    return {
        "price": round(price, 4),
        "funding": funding,
        "funding_direction": funding_direction,
        "adx": 0,
        "atr_14": round(curr["atr_14"], 6),
        "entry_signal": entry_signal,
        "exit_signal": exit_signal,
        "direction": "long",
    }


def check_funding_reversion_signal(df: pd.DataFrame, p: dict, coin: str = "BTC") -> dict:
    """Backtestable funding rate mean-reversion using historical data.

    Unlike check_funding_signal (live-only), this reads the 'funding_rate'
    column from the enriched DataFrame — populated by market_data_history
    during backtesting, or from live API during scanning.

    Strategy: Short when funding > upper_std (longs are overcrowded, collect
    funding by being short). Long when funding < lower_std (shorts overcrowded).
    Exit when funding returns to neutral band.
    """
    d = df.copy()
    d["atr_14"] = atr(d, 14)
    d = d.dropna()
    if d.empty:
        return {"price": 0, "entry_signal": False, "exit_signal": False, "direction": "long"}

    curr = d.iloc[-1]
    price = curr["close"]

    # Get funding rate — prefer DataFrame column (backtest), fall back to live API
    funding = None
    if "funding_rate" in d.columns:
        fr_val = curr.get("funding_rate")
        if fr_val is not None and fr_val == fr_val:  # NaN check
            funding = float(fr_val)

    if funding is None:
        try:
            funding = fetch_market_funding_rate(coin)
        except Exception:
            pass

    if funding is None:
        return {
            "price": round(price, 4), "funding_rate": 0, "adx": 0,
            "entry_signal": False, "exit_signal": False, "direction": "long",
        }

    # Parameters
    lookback = int(p.get("funding_lookback", 30))
    entry_std = float(p.get("entry_std", 2.0))
    exit_std = float(p.get("exit_std", 0.5))

    # Compute rolling mean and std of funding rate
    if "funding_rate" in d.columns:
        fr_series = d["funding_rate"].dropna()
        if len(fr_series) >= lookback:
            fr_mean = float(fr_series.rolling(lookback).mean().iloc[-1])
            fr_std = float(fr_series.rolling(lookback).std().iloc[-1])
        else:
            fr_mean = float(fr_series.mean()) if len(fr_series) > 0 else 0.0
            fr_std = float(fr_series.std()) if len(fr_series) > 1 else 0.00005
    else:
        fr_mean = 0.0
        fr_std = 0.00005

    if fr_std <= 0 or fr_std != fr_std:
        fr_std = 0.00005

    upper_band = fr_mean + entry_std * fr_std
    lower_band = fr_mean - entry_std * fr_std
    exit_upper = fr_mean + exit_std * fr_std
    exit_lower = fr_mean - exit_std * fr_std

    entry_signal = funding > upper_band or funding < lower_band
    direction = "short" if funding > upper_band else "long"
    exit_signal = exit_lower <= funding <= exit_upper

    # OI divergence (optional)
    oi_change = None
    if "open_interest" in d.columns:
        oi = curr.get("open_interest")
        if oi is not None and len(d) >= 5:
            oi_prev = d["open_interest"].iloc[-5]
            if oi_prev and oi_prev > 0:
                oi_change = round((oi - oi_prev) / oi_prev, 4)

    return {
        "price": round(price, 4),
        "funding_rate": round(float(funding), 8),
        "funding_mean": round(fr_mean, 8),
        "funding_std": round(fr_std, 8),
        "oi_change": oi_change,
        "adx": 0,
        "atr_14": round(float(curr.get("atr_14", 0)), 6),
        "entry_signal": bool(entry_signal),
        "exit_signal": bool(exit_signal),
        "direction": direction,
    }


def check_bb_signal(df: pd.DataFrame, p: dict) -> dict:
    """BB breakout: price closes above upper Bollinger band + ADX filter. EMA200 relaxed for testnet."""
    d = df.copy()
    bp = p.get("bb_period", 20)
    d["bb_mid"] = d["close"].rolling(bp).mean()
    d["bb_std"] = d["close"].rolling(bp).std(ddof=0)  # population std (TradingView parity)
    d["bb_upper"] = d["bb_mid"] + p.get("bb_std", 2.0) * d["bb_std"]
    d["adx_val"] = adx(d, p.get("adx_period", 14))
    d["atr_14"] = atr(d, 14)
    d = d.dropna()

    curr, prev = d.iloc[-1], d.iloc[-2]
    price = curr["close"]
    breakout = prev["close"] <= prev["bb_upper"] and curr["close"] > curr["bb_upper"]
    # Also trigger on price near upper band
    near_upper = curr["close"] > curr["bb_mid"] and (curr["bb_upper"] - curr["close"]) / curr["close"] < 0.008
    entry_signal = (breakout or near_upper) and curr["adx_val"] >= float(p.get("adx_min", 0))
    exit_signal = curr["close"] < curr["bb_mid"]

    return {
        "price": round(price, 4),
        "bb_mid": round(curr["bb_mid"], 4),
        "bb_upper": round(curr["bb_upper"], 4),
        "adx": round(curr["adx_val"], 1),
        "atr_14": round(curr["atr_14"], 6),
        "entry_signal": entry_signal,
        "exit_signal": exit_signal,
        "direction": "long",
    }


def check_bb_reversion_signal(df: pd.DataFrame, p: dict) -> dict:
    """BB mean-reversion: LONG when close pierces lower band + RSI oversold;
    SHORT when close pierces upper band + RSI overbought. Exit at mid-band."""
    d = df.copy()
    bp = int(p.get("bb_period", 20))
    std_mult = float(p.get("bb_std", 2.0))
    d["bb_mid"] = d["close"].rolling(bp).mean()
    d["bb_std"] = d["close"].rolling(bp).std(ddof=0)  # population std (TradingView parity)
    d["bb_upper"] = d["bb_mid"] + std_mult * d["bb_std"]
    d["bb_lower"] = d["bb_mid"] - std_mult * d["bb_std"]
    d["rsi"] = rsi(d["close"], int(p.get("rsi_period", 14)))
    d["adx_val"] = adx(d, int(p.get("adx_period", 14)))
    d["atr_14"] = atr(d, 14)
    d = d.dropna()

    if len(d) < 2:
        price = float(df["close"].iloc[-1]) if not df.empty else 0.0
        return {
            "price": round(price, 4),
            "bb_mid": 0.0,
            "bb_upper": 0.0,
            "bb_lower": 0.0,
            "rsi": 0.0,
            "adx": 0.0,
            "atr_14": 0.0,
            "entry_signal": False,
            "exit_signal": False,
            "direction": "long",
        }

    curr = d.iloc[-1]
    price = float(curr["close"])
    rsi_val = float(curr["rsi"])
    adx_val = float(curr["adx_val"])

    adx_min = float(p.get("adx_min", 0))
    adx_max_raw = p.get("adx_max")
    adx_max = float(adx_max_raw) if adx_max_raw is not None else None
    adx_ok = adx_val >= adx_min and (adx_max is None or adx_val <= adx_max)

    rsi_entry_long = float(p.get("rsi_entry_long", 30))
    rsi_entry_short = float(p.get("rsi_entry_short", 70))

    long_entry = price <= float(curr["bb_lower"]) and rsi_val <= rsi_entry_long and adx_ok
    short_entry = price >= float(curr["bb_upper"]) and rsi_val >= rsi_entry_short and adx_ok

    direction = "long"
    entry_signal = bool(long_entry)
    if short_entry and not long_entry:
        direction = "short"
        entry_signal = True

    # Mean-reversion exit: return to mid-band
    if direction == "long":
        exit_signal = price >= float(curr["bb_mid"])
    else:
        exit_signal = price <= float(curr["bb_mid"])

    return {
        "price": round(price, 4),
        "bb_mid": round(float(curr["bb_mid"]), 4),
        "bb_upper": round(float(curr["bb_upper"]), 4),
        "bb_lower": round(float(curr["bb_lower"]), 4),
        "rsi": round(rsi_val, 2),
        "adx": round(adx_val, 1),
        "atr_14": round(float(curr["atr_14"]), 6),
        "entry_signal": entry_signal,
        "exit_signal": exit_signal,
        "direction": direction,
    }


def check_bb_squeeze_signal(df: pd.DataFrame, p: dict) -> dict:
    """BB Squeeze: Bollinger Bands inside Keltner Channel = squeeze.
    Entry on squeeze release breakout:
    - LONG: price breaks above BB upper while squeezing
    - SHORT: price breaks below BB lower while squeezing
    Exit on opposite signal or trend reversal."""
    d = df.copy()
    
    # Parameters with defaults
    bb_period = int(p.get("bb_period", 20))
    bb_std = float(p.get("bb_std", 2.0))
    kc_period = int(p.get("kc_period", 20))
    kc_mult = float(p.get("kc_mult", 1.5))
    adx_period = int(p.get("adx_period", 14))
    adx_min = float(p.get("adx_min", 20))
    
    # Calculate Bollinger Bands
    d["bb_mid"] = d["close"].rolling(bb_period).mean()
    d["bb_std_val"] = d["close"].rolling(bb_period).std()
    d["bb_upper"] = d["bb_mid"] + bb_std * d["bb_std_val"]
    d["bb_lower"] = d["bb_mid"] - bb_std * d["bb_std_val"]
    
    # Calculate Keltner Channel (using ATR)
    d["kc_mid"] = d["close"].ewm(span=kc_period, adjust=False).mean()
    d["atr_val"] = atr(d, kc_period)
    d["kc_upper"] = d["kc_mid"] + kc_mult * d["atr_val"]
    d["kc_lower"] = d["kc_mid"] - kc_mult * d["atr_val"]
    
    # Calculate ADX for trend confirmation
    d["adx_val"] = adx(d, adx_period)
    
    # Drop NaN rows
    d = d.dropna()
    
    if len(d) < 3:
        return {
            "price": round(float(df["close"].iloc[-1]), 4) if not df.empty else 0.0,
            "bb_upper": 0.0,
            "bb_lower": 0.0,
            "kc_upper": 0.0,
            "kc_lower": 0.0,
            "squeeze": False,
            "adx": 0.0,
            "entry_signal": False,
            "exit_signal": False,
            "direction": "long",
        }
    
    curr = d.iloc[-1]
    prev = d.iloc[-2]
    
    # Detect squeeze: BB inside KC
    # Squeeze ON: BB upper < KC upper AND BB lower > KC lower
    squeeze_on = curr["bb_upper"] < curr["kc_upper"] and curr["bb_lower"] > curr["kc_lower"]
    
    # Was in squeeze previously?
    was_squeezed = prev["bb_upper"] < prev["kc_upper"] and prev["bb_lower"] > prev["kc_lower"]
    
    # Squeeze release: was squeezed, now BB is outside KC
    squeeze_released = was_squeezed and not squeeze_on
    
    # LONG: price breaks above BB upper on squeeze release
    long_breakout = (
        squeeze_released and 
        curr["close"] > curr["bb_upper"] and 
        curr["adx_val"] >= adx_min
    )
    
    # Alternative: price broke above upper band even while still squeezed (aggressive)
    long_breakout_aggressive = (
        squeeze_on and 
        curr["close"] > curr["bb_upper"] and 
        prev["close"] <= prev["bb_upper"] and
        curr["adx_val"] >= adx_min
    )
    
    # SHORT: price breaks below BB lower on squeeze release
    short_breakout = (
        squeeze_released and 
        curr["close"] < curr["bb_lower"] and 
        curr["adx_val"] >= adx_min
    )
    
    # Alternative: price broke below lower band while squeezed
    short_breakout_aggressive = (
        squeeze_on and 
        curr["close"] < curr["bb_lower"] and 
        prev["close"] >= prev["bb_lower"] and
        curr["adx_val"] >= adx_min
    )
    
    # Determine entry signal and direction
    if long_breakout or long_breakout_aggressive:
        entry_signal = True
        direction = "long"
    elif short_breakout or short_breakout_aggressive:
        entry_signal = True
        direction = "short"
    else:
        entry_signal = False
        direction = "long"
    
    # Exit signal: opposite breakout or trend reversal
    if direction == "long":
        exit_signal = curr["close"] < curr["bb_lower"] or curr["adx_val"] < adx_min
    else:
        exit_signal = curr["close"] > curr["bb_upper"] or curr["adx_val"] < adx_min
    
    return {
        "price": round(curr["close"], 4),
        "bb_mid": round(curr["bb_mid"], 4),
        "bb_upper": round(curr["bb_upper"], 4),
        "bb_lower": round(curr["bb_lower"], 4),
        "kc_upper": round(curr["kc_upper"], 4),
        "kc_lower": round(curr["kc_lower"], 4),
        "squeeze": squeeze_on,
        "squeeze_released": squeeze_released,
        "adx": round(curr["adx_val"], 1),
        "atr": round(curr["atr_val"], 6),
        "entry_signal": entry_signal,
        "exit_signal": exit_signal,
        "direction": direction,
    }


def check_macd_signal(df: pd.DataFrame, p: dict) -> dict:
    """MACD fast/slow cross + ADX filter. EMA200 relaxed for testnet."""
    p = p or {}
    fast = max(int(p.get("fast", 12)), 1)
    slow = max(int(p.get("slow", 26)), 1)
    signal_period = max(int(p.get("signal", 9)), 1)
    d = df.copy()
    price_fallback = float(d["close"].iloc[-1]) if not d.empty else 0.0
    ema_fast = d["close"].ewm(span=fast, adjust=False).mean()
    ema_slow = d["close"].ewm(span=slow, adjust=False).mean()
    d["macd"] = ema_fast - ema_slow
    d["macd_signal"] = d["macd"].ewm(span=signal_period, adjust=False).mean()
    d["adx_val"] = adx(d, p.get("adx_period", 14))
    d["atr_14"] = atr(d, 14)
    d = d.dropna()
    if len(d) < 2:
        return {
            "price": round(price_fallback, 4),
            "macd": 0.0,
            "macd_signal": 0.0,
            "adx": 0.0,
            "atr_14": 0.0,
            "entry_signal": False,
            "exit_signal": False,
            "direction": "long",
        }

    curr, prev = d.iloc[-1], d.iloc[-2]
    price = curr["close"]
    cross_up = prev["macd"] <= prev["macd_signal"] and curr["macd"] > curr["macd_signal"]
    cross_down = prev["macd"] >= prev["macd_signal"] and curr["macd"] < curr["macd_signal"]
    # Also trigger when MACD is positive and above signal
    macd_bullish = curr["macd"] > 0 and curr["macd"] > curr["macd_signal"]
    entry_signal = (cross_up or macd_bullish) and curr["adx_val"] >= float(p.get("adx_min", 0))
    exit_signal = cross_down

    return {
        "price": round(price, 4),
        "macd": round(curr["macd"], 4),
        "macd_signal": round(curr["macd_signal"], 4),
        "adx": round(curr["adx_val"], 1),
        "atr_14": round(curr["atr_14"], 6),
        "entry_signal": entry_signal,
        "exit_signal": exit_signal,
        "direction": "long",
    }


def check_ema_cross_signal(df: pd.DataFrame, p: dict) -> dict:
    """S016/S018: EMA fast crosses above slow AND ADX > adx_min. EMA200 relaxed for testnet."""
    p = p or {}
    ema_fast_period = int(p.get("ema_fast", 20))
    ema_slow_period = int(p.get("ema_slow", 50))
    adx_period = int(p.get("adx_period", 14))
    adx_min = float(p.get("adx_min", 0))

    df = df.copy()
    price_fallback = float(df["close"].iloc[-1]) if not df.empty else 0.0
    df["ema_fast"] = df["close"].ewm(span=ema_fast_period, adjust=False).mean()
    df["ema_slow"] = df["close"].ewm(span=ema_slow_period, adjust=False).mean()
    df["adx_val"] = adx(df, adx_period)
    df["atr_14"] = atr(df, 14)
    df = df.dropna()
    if len(df) < 2:
        return {
            "price": round(price_fallback, 4),
            "ema_fast": 0.0,
            "ema_slow": 0.0,
            "adx": 0.0,
            "atr_14": 0.0,
            "entry_signal": False,
            "exit_signal": False,
            "direction": "long",
        }

    curr, prev = df.iloc[-1], df.iloc[-2]
    price = curr["close"]
    entry_signal, exit_signal = ema_cross_thresholds(
        prev_ema_fast=float(prev["ema_fast"]),
        prev_ema_slow=float(prev["ema_slow"]),
        curr_ema_fast=float(curr["ema_fast"]),
        curr_ema_slow=float(curr["ema_slow"]),
        curr_close=float(curr["close"]),
        curr_adx=float(curr["adx_val"]),
        adx_min=float(adx_min),
    )

    return {
        "price": round(price, 4),
        "ema_fast": round(curr["ema_fast"], 4),
        "ema_slow": round(curr["ema_slow"], 4),
        "adx": round(curr["adx_val"], 1),
        "atr_14": round(curr["atr_14"], 6),
        "entry_signal": entry_signal,
        "exit_signal": exit_signal,
        "direction": "long",
    }


# ─── Signal Router ────────────────────────────────────────────────────────────

def _latest_directional_signals(strategy_instance, df: pd.DataFrame) -> dict | None:
    """Last-bar long/short entry/exit booleans from a strategy's vectorized
    ``DirectionalSignals``, or ``None`` if it doesn't expose them.

    The display ``entry_signal``/``exit_signal`` are direction-AGNOSTIC (entry = any
    entry, exit = any exit). For a reversal strategy a single bar is both a SHORT entry
    and a LONG exit, so both light up and the dashboard reads "enter AND exit at once".
    Surfacing the four directional flags lets the UI show entry/exit for the RELEVANT
    side. This is cosmetic only — the kernel always executes off the directional signals.
    """
    try:
        from forven.strategies.base import DirectionalSignals

        sigs = strategy_instance.generate_signals(df)
    except Exception:
        return None
    if not isinstance(sigs, DirectionalSignals):
        return None

    def _last(series) -> bool:
        try:
            return bool(series.iloc[-1])
        except Exception:
            return False

    return {
        "long_entry": _last(sigs.long_entries),
        "short_entry": _last(sigs.short_entries),
        "long_exit": _last(sigs.long_exits),
        "short_exit": _last(sigs.short_exits),
    }


def _sandbox_latest_signal(
    strategy_instance, df: pd.DataFrame, *, resolved_runtime_type, family_type, canonical_meta
) -> dict:
    """Latest scalar signal for a SANDBOX-ONLY (imported) strategy, computed in the
    locked-down worker — its code never runs in the parent. Mirrors the get_signal
    dict shape so the signal matrix / paper trigger sees the real entry/exit."""
    from forven.sandbox.strategy_worker import (
        compute_directional_signals_isolated,
        StrategySignalIndexError,
        StrategyWorkerError,
    )

    rt = str(getattr(strategy_instance, "strategy_type", None) or resolved_runtime_type or "")
    params = dict(getattr(strategy_instance, "params", {}) or {})
    trade_mode = normalize_trade_mode(params.get("trade_mode")) or "long_only"
    price = 0.0
    try:
        if not df.empty:
            price = float(df["close"].iloc[-1])
    except Exception:
        price = 0.0

    sigs = None
    failure = None
    try:
        sigs = compute_directional_signals_isolated(df, rt, params, trade_mode=trade_mode)
    except StrategyWorkerError as exc:
        # Worker text can include untrusted strategy output. Keep diagnostics
        # distinct from an ordinary quiet bar without forwarding that text.
        failure = "Strategy worker could not evaluate the signal"
        if isinstance(exc, StrategySignalIndexError):
            failure = StrategySignalIndexError.message
        elif "strategy class origin mismatch" in str(exc):
            failure = "Strategy class origin mismatch. Check the imported source and revalidate it."
        log.error("sandbox signal generation failed for %s: %s", rt, failure)

    def _last(series) -> bool:
        try:
            return bool(series.iloc[-1])
        except Exception:
            return False

    if sigs is None:
        le = se = lx = sx = False
    else:
        le, se = _last(sigs.long_entries), _last(sigs.short_entries)
        lx, sx = _last(sigs.long_exits), _last(sigs.short_exits)
    direction = "short" if (se or sx) and not (le or lx) else "long"
    return {
        "price": price,
        "entry_signal": bool(le or se),
        "exit_signal": bool(lx or sx),
        "direction": direction,
        "directional_signals": {"long_entry": le, "short_entry": se, "long_exit": lx, "short_exit": sx},
        "runtime_source": "sandbox_worker",
        **({"block_reason": failure} if failure else {}),
        "runtime_type": rt,
        "family_type": family_type,
        "param_alias_resolutions": canonical_meta.alias_resolutions,
        "param_unknown_params": canonical_meta.unknown_params,
        "param_unsupported_rule_blobs": canonical_meta.unsupported_rule_blobs,
    }


def get_signal(
    strat_id: str,
    strat: dict,
    df: pd.DataFrame,
    strategy_instance=None,
) -> dict:
    """Route to the correct signal checker based on strategy type.

    Uses the dynamic Strategy Registry to generate signals.
    """
    family_type = resolve_strategy_family(str(strat.get("type") or "").strip())
    resolved_runtime_type = str(strat.get("runtime_type") or strat.get("type") or "").strip()
    canonical_params, canonical_meta = canonicalize_params_with_metadata(
        resolved_runtime_type or family_type,
        dict(strat.get("params") or {}),
    )
    runtime_source = "registry"
    if strategy_instance is None:
        try:
            from forven.strategies.registry import _TYPE_MAP, get_active, resolve_runtime_type
            from forven.strategies.sandbox_proxy import is_sandbox_only_type as _is_sandbox_only_type

            strategy_instance = get_active().get(strat_id)
            if strategy_instance is None:
                strategy_type = str(strat.get("type") or "").strip()
                runtime_type, runtime_meta = resolve_runtime_type(
                    strategy_type,
                    strat.get("runtime_type"),
                )
                resolved_runtime_type = runtime_type or resolved_runtime_type
                asset = str(strat.get("asset") or "").strip()
                if asset:
                    canonical_params.setdefault("_asset", asset)
                strategy_cls = _TYPE_MAP.get(runtime_type or "")
                if strategy_cls is not None:
                    strategy_instance = strategy_cls(strat_id, canonical_params)
                    runtime_source = str(runtime_meta.get("source") or "registry_ad_hoc")
                elif runtime_meta.get("sandbox_only") or _is_sandbox_only_type(runtime_type):
                    # Untrusted-origin: never instantiate its real class here; the proxy
                    # carries type+params and routes signal-gen to the worker below.
                    from forven.strategies.sandbox_proxy import SandboxOnlyStrategy

                    strategy_instance = SandboxOnlyStrategy(
                        strat_id, canonical_params, runtime_type=runtime_type
                    )
                    runtime_source = "sandbox_only"
        except Exception:
            strategy_instance = None

    # Sandbox-only (imported) strategies compute their latest signal in the worker —
    # their code is never run in the parent (the proxy's generate_signal raises).
    if strategy_instance is not None and getattr(strategy_instance, "sandbox_only", False):
        return _sandbox_latest_signal(
            strategy_instance, df,
            resolved_runtime_type=resolved_runtime_type, family_type=family_type,
            canonical_meta=canonical_meta,
        )

    if strategy_instance is not None:
        try:
            signal = strategy_instance.generate_signal(df)
            if isinstance(signal, dict):
                signal_dict = dict(signal)
            else:
                signal_dict = signal.to_dict()
                signal_dict.setdefault("direction", str(getattr(signal, "direction", "long") or "long"))
            signal_dict.setdefault("direction", "long")
            # Surface the four directional signals so the dashboard can show entry/exit for
            # the RELEVANT side (a reversal bar is both a short-entry and a long-exit; the
            # collapsed entry_signal/exit_signal made the UI read "entry AND exit at once").
            _dir = _latest_directional_signals(strategy_instance, df)
            if _dir is not None:
                signal_dict["directional_signals"] = _dir
            # Custom Signal objects often omit price (it defaults to 0). A zero
            # price corrupts position sizing and paper fills — fall back to the
            # closed-candle price the signal was computed from.
            if _coerce_positive_float(signal_dict.get("price")) is None:
                try:
                    if not df.empty:
                        signal_dict["price"] = float(df["close"].iloc[-1])
                        signal_dict.setdefault("price_source", "candle_close_fallback")
                except Exception:
                    pass
            signal_dict["runtime_source"] = str(getattr(strategy_instance, "runtime_source", runtime_source))
            signal_dict["runtime_type"] = str(getattr(strategy_instance, "runtime_type", resolved_runtime_type or family_type))
            signal_dict["family_type"] = str(getattr(strategy_instance, "family_type", family_type))
            signal_dict["param_alias_resolutions"] = dict(getattr(strategy_instance, "param_alias_resolutions", canonical_meta.alias_resolutions))
            signal_dict["param_unknown_params"] = list(getattr(strategy_instance, "param_unknown_params", canonical_meta.unknown_params))
            signal_dict["param_unsupported_rule_blobs"] = list(getattr(strategy_instance, "param_unsupported_rule_blobs", canonical_meta.unsupported_rule_blobs))
            return signal_dict
        except Exception as e:
            log.error("Error generating signal for %s (strategy class): %s", strat_id, e)

    checker = SIGNAL_CHECKERS.get(family_type)
    if checker is None:
        log.warning("No signal checker for strategy family '%s' (%s)", family_type, strat_id)
        return {
            "price": 0,
            "adx": 0,
            "entry_signal": False,
            "exit_signal": False,
            "direction": "long",
            "runtime_source": "missing_runtime",
            "runtime_type": resolved_runtime_type,
            "family_type": family_type,
            "param_alias_resolutions": canonical_meta.alias_resolutions,
            "param_unknown_params": canonical_meta.unknown_params,
            "param_unsupported_rule_blobs": canonical_meta.unsupported_rule_blobs,
        }

    try:
        log.warning(
            "[%s] Registry/runtime miss for type '%s' runtime_type='%s'; falling back to legacy checker",
            strat_id,
            strat.get("type"),
            strat.get("runtime_type"),
        )
        if family_type == "funding":
            signal = checker(df, canonical_params, coin=strat.get("asset", "BTC"))
        else:
            signal = checker(df, canonical_params)
        signal["runtime_source"] = "legacy_checker"
        signal["runtime_type"] = resolved_runtime_type or family_type
        signal["family_type"] = family_type
        signal["param_alias_resolutions"] = canonical_meta.alias_resolutions
        signal["param_unknown_params"] = canonical_meta.unknown_params
        signal["param_unsupported_rule_blobs"] = canonical_meta.unsupported_rule_blobs
        return signal
    except Exception as e:
        log.error("Error generating signal for %s (legacy checker): %s", strat_id, e)
        return {
            "price": 0,
            "adx": 0,
            "entry_signal": False,
            "exit_signal": False,
            "direction": "long",
            "runtime_source": "legacy_checker",
            "runtime_type": resolved_runtime_type,
            "family_type": family_type,
            "param_alias_resolutions": canonical_meta.alias_resolutions,
            "param_unknown_params": canonical_meta.unknown_params,
            "param_unsupported_rule_blobs": canonical_meta.unsupported_rule_blobs,
        }


def _strategy_regime_profile(strategy_instance) -> tuple[set[str], bool]:
    """Read dynamic regime pot metadata from strategy instance."""
    if strategy_instance is None:
        return set(), False

    dynamic = getattr(strategy_instance, "dynamic_compatible_regimes", None)
    if dynamic is not None:
        raw = dynamic
    else:
        raw = getattr(strategy_instance, "compatible_regimes", set())

    if isinstance(raw, str):
        compatible = {raw}
    elif isinstance(raw, (list, tuple, set)):
        compatible = {str(v) for v in raw if v}
    else:
        compatible = set()

    params = getattr(strategy_instance, "params", None)
    if not isinstance(params, dict):
        params = {}
    is_all_rounder = bool(
        getattr(strategy_instance, "is_all_rounder", False)
        or params.get("_is_all_rounder", False)
    )
    return compatible, is_all_rounder


def check_vwap_signal(df: pd.DataFrame, p: dict) -> dict:
    """VWAP Mean Reversion: price crosses below VWAP (entry) / crosses above VWAP (exit)."""
    p = p or {}
    vwap_period = int(p.get("vwap_period", 24))
    adx_period = int(p.get("adx_period", 14))
    adx_min = float(p.get("adx_min", 0))
    reversion_threshold = float(p.get("reversion_threshold", 0.005))

    df = df.copy()
    price_fallback = float(df["close"].iloc[-1]) if not df.empty else 0.0
    
    df["typical_price"] = (df["high"] + df["low"] + df["close"]) / 3
    df["vwap"] = (df["typical_price"] * df["volume"]).rolling(vwap_period).sum() / df["volume"].rolling(vwap_period).sum()
    df["adx_val"] = adx(df, adx_period)
    df["atr_14"] = atr(df, 14)
    df = df.dropna()
    
    if len(df) < 2:
        return {"price": round(price_fallback, 4), "vwap": 0.0, "adx": 0.0, "atr_14": 0.0, "entry_signal": False, "exit_signal": False, "direction": "long"}

    curr, prev = df.iloc[-1], df.iloc[-2]
    price = curr["close"]
    
    entry_signal = (prev["close"] >= prev["vwap"]) & (curr["close"] < curr["vwap"])
    entry_signal = entry_signal & (curr["adx_val"] >= adx_min)
    deviation = (curr["vwap"] - curr["close"]) / curr["close"]
    entry_signal = entry_signal | ((deviation > reversion_threshold) & (curr["adx_val"] >= adx_min))
    exit_signal = (prev["close"] < prev["vwap"]) & (curr["close"] >= curr["vwap"])

    return {"price": round(price, 4), "vwap": round(curr["vwap"], 4), "adx": round(curr["adx_val"], 1), "atr_14": round(curr["atr_14"], 6), "entry_signal": bool(entry_signal), "exit_signal": bool(exit_signal), "direction": "long"}


def check_supertrend_signal(df: pd.DataFrame, p: dict) -> dict:
    """Supertrend: price closes above upper band (bullish) / below lower band (bearish)."""
    p = p or {}
    period = int(p.get("period", 10))
    multiplier = float(p.get("multiplier", 3.0))
    adx_period = int(p.get("adx_period", 14))
    adx_min = float(p.get("adx_min", 0))

    df = df.copy()
    price_fallback = float(df["close"].iloc[-1]) if not df.empty else 0.0
    
    df["atr_val"] = atr(df, period)
    hl_avg = (df["high"] + df["low"]) / 2
    df["basic_upper"] = hl_avg + (multiplier * df["atr_val"])
    df["basic_lower"] = hl_avg - (multiplier * df["atr_val"])
    
    df["final_upper"] = df["basic_upper"].copy()
    df["final_lower"] = df["basic_lower"].copy()
    df["trend"] = 1
    
    for i in range(1, len(df)):
        if df["close"].iloc[i] > df["final_upper"].iloc[i-1]:
            df["trend"].iloc[i] = 1
        elif df["close"].iloc[i] < df["final_lower"].iloc[i-1]:
            df["trend"].iloc[i] = -1
        else:
            df["trend"].iloc[i] = df["trend"].iloc[i-1]
        df["final_upper"].iloc[i] = df["basic_upper"].iloc[i] if df["trend"].iloc[i] == -1 else min(df["final_upper"].iloc[i-1], df["basic_upper"].iloc[i])
        df["final_lower"].iloc[i] = df["basic_lower"].iloc[i] if df["trend"].iloc[i] == 1 else max(df["final_lower"].iloc[i-1], df["basic_lower"].iloc[i])
    
    df["adx_val"] = adx(df, adx_period)
    df = df.dropna()
    
    if len(df) < 2:
        return {"price": round(price_fallback, 4), "supertrend": 0.0, "adx": 0.0, "atr_14": 0.0, "entry_signal": False, "exit_signal": False, "direction": "long"}

    curr, prev = df.iloc[-1], df.iloc[-2]
    price = curr["close"]
    
    entry_signal = (prev["trend"] == -1) & (curr["trend"] == 1) & (curr["adx_val"] >= adx_min)
    entry_signal = entry_signal | ((curr["trend"] == 1) & (curr["close"] > curr["final_lower"]) & (curr["adx_val"] >= adx_min))
    exit_signal = (prev["trend"] == 1) & (curr["trend"] == -1)

    return {"price": round(price, 4), "supertrend": round(curr["final_lower"] if curr["trend"] == 1 else curr["final_upper"], 4), "adx": round(curr["adx_val"], 1), "atr_14": round(curr["atr_val"], 6), "entry_signal": bool(entry_signal), "exit_signal": bool(exit_signal), "direction": "long"}


def check_orb_signal(df: pd.DataFrame, p: dict) -> dict:
    """ORB (Opening Range Breakout): breakout of high/low from first N bars of session."""
    p = p or {}
    range_bars = int(p.get("range_bars", 4))

    df = df.copy()
    price_fallback = float(df["close"].iloc[-1]) if not df.empty else 0.0
    
    if len(df) < range_bars + 1:
        return {
            "price": round(price_fallback, 4),
            "orb_high": 0.0,
            "orb_low": 0.0,
            "entry_signal": False,
            "exit_signal": False,
            "direction": "long",
        }
    
    # Calculate opening range (first N bars)
    opening_range = df.iloc[:range_bars]
    orb_high = opening_range["high"].max()
    orb_low = opening_range["low"].min()
    
    curr = df.iloc[-1]
    prev = df.iloc[-2] if len(df) > 1 else df.iloc[-1]
    price = curr["close"]
    
    # Entry: price breaks above ORB high (and wasn't already above)
    entry_signal = (float(prev["close"]) <= float(orb_high)) & (float(curr["close"]) > float(orb_high))
    # Exit: price falls below ORB low
    exit_signal = float(curr["close"]) < float(orb_low)
    
    return {
        "price": round(price, 4),
        "orb_high": round(float(orb_high), 4),
        "orb_low": round(float(orb_low), 4),
        "entry_signal": bool(entry_signal),
        "exit_signal": bool(exit_signal),
        "direction": "long",
    }

def check_williams_r_signal(df: pd.DataFrame, p: dict) -> dict:
    """Williams %R mean reversion: LONG when oversold, exit when overbought. ADX max filter."""
    d = df.copy()
    wr_period = p.get("wr_period", 14)
    d["wr"] = williams_r(d, wr_period)
    d["adx_val"] = adx(d, p.get("adx_period", 14))
    d["atr_14"] = atr(d, 14)
    d = d.dropna()

    if len(d) < 2:
        return {"price": 0, "wr": 0, "adx": 0, "entry_signal": False, "exit_signal": False, "direction": "long"}

    curr = d.iloc[-1]
    price = curr["close"]
    wr_oversold = float(p.get("wr_oversold", -80))
    wr_overbought = float(p.get("wr_overbought", -20))
    adx_max = float(p.get("adx_max", 25))

    entry_signal = curr["wr"] <= wr_oversold and curr["adx_val"] <= adx_max
    exit_signal = curr["wr"] >= wr_overbought

    return {
        "price": round(price, 4),
        "wr": round(float(curr["wr"]), 2),
        "adx": round(float(curr["adx_val"]), 1),
        "atr_14": round(float(curr["atr_14"]), 6),
        "entry_signal": bool(entry_signal),
        "exit_signal": bool(exit_signal),
        "direction": "long",
    }


def check_stochastic_signal(df: pd.DataFrame, p: dict) -> dict:
    """Stochastic mean reversion: LONG when %K crosses above %D in oversold zone. ADX max filter."""
    d = df.copy()
    k_period = p.get("k_period", 14)
    d_period = p.get("d_period", 3)
    stoch = stochastic(d, k_period, d_period)
    d["stoch_k"] = stoch["stoch_k"]
    d["stoch_d"] = stoch["stoch_d"]
    d["adx_val"] = adx(d, p.get("adx_period", 14))
    d["atr_14"] = atr(d, 14)
    d = d.dropna()

    if len(d) < 2:
        return {"price": 0, "stoch_k": 0, "stoch_d": 0, "adx": 0, "entry_signal": False, "exit_signal": False, "direction": "long"}

    curr, prev = d.iloc[-1], d.iloc[-2]
    price = curr["close"]
    k_oversold = float(p.get("k_oversold", 20))
    k_overbought = float(p.get("k_overbought", 80))
    adx_max = float(p.get("adx_max", 25))

    # Entry: %K crosses above %D in oversold zone, ADX below max (range-bound)
    k_cross_up = prev["stoch_k"] <= prev["stoch_d"] and curr["stoch_k"] > curr["stoch_d"]
    entry_signal = k_cross_up and curr["stoch_k"] <= k_oversold and curr["adx_val"] <= adx_max
    # Exit: %K enters overbought zone
    exit_signal = curr["stoch_k"] >= k_overbought

    return {
        "price": round(price, 4),
        "stoch_k": round(float(curr["stoch_k"]), 2),
        "stoch_d": round(float(curr["stoch_d"]), 2),
        "adx": round(float(curr["adx_val"]), 1),
        "atr_14": round(float(curr["atr_14"]), 6),
        "entry_signal": bool(entry_signal),
        "exit_signal": bool(exit_signal),
        "direction": "long",
    }


SIGNAL_CHECKERS = {
    "s012": check_s012_signal,
    "keltner": check_keltner_signal,
    "funding": check_funding_signal,
    "funding_direction": check_funding_direction_signal,
    "bb_fade": check_bb_signal,
    "bollinger_reversion": check_bb_reversion_signal,
    "bb_squeeze": check_bb_squeeze_signal,
    "bollinger": check_bb_signal,
    "macd": check_macd_signal,
    "ema_cross": check_ema_cross_signal,
    "vwap": check_vwap_signal,
    "vwap_pullback": check_vwap_signal,
    "supertrend": check_supertrend_signal,
    "orb": check_orb_signal,
    "williams_r": check_williams_r_signal,
    "stochastic": check_stochastic_signal,
    "funding_reversion": check_funding_reversion_signal,
}


def _signed_slippage_bps(signal_price: float, fill_price: float, side: str) -> float:
    """Signed slippage in bps, POSITIVE = ADVERSE execution (buy filled above the
    reference / sell filled below it). This is the same convention as
    monitoring._calc_slippage_bps and agents.tools_exchange._signed_slippage_bps —
    the scanner previously used the OPPOSITE sign (positive = favorable), so the
    slippage monitor's 168h re-sweep silently flipped every recorded value."""
    signal_price = float(signal_price or 0)
    fill_price = float(fill_price or 0)
    if signal_price <= 0 or fill_price <= 0:
        return 0.0
    if side == "buy":
        return ((fill_price - signal_price) / signal_price) * 1e4
    return ((signal_price - fill_price) / signal_price) * 1e4


def _update_trade_signal_data(trade_id: str, updates: dict) -> bool:
    """Merge auxiliary signal metadata into an existing trade row."""
    if not trade_id or not isinstance(updates, dict) or not updates:
        return False

    try:
        # Another worker may reserve a signed close while the metadata is
        # being prepared. Merge only into the current row under the writer lock.
        cleaned = _clean_signal_data(updates)
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT signal_data FROM trades WHERE id = ?", (trade_id,)).fetchone()
            if not row:
                return False

            from forven.transition_evidence import result_object

            signal_data = result_object(row["signal_data"])
            if signal_data is None:
                return False

            if maker_close.KEY in signal_data:
                for key in (maker_close.KEY, "pending_close_reconcile", "pending_close_reconcile_at"):
                    cleaned.pop(key, None)
            signal_data.update(cleaned)
            conn.execute(
                "UPDATE trades SET signal_data = ? WHERE id = ?",
                (json.dumps(signal_data), str(trade_id)),
            )
        return True
    except Exception as exc:
        log.error("Could not persist signal metadata for trade %s: %s", trade_id, exc)
        return False


def _update_trade_fill(
    trade_id: str, fill_price: float, fill_kind: str, signal_price: float | None = None,
    exchange_order_id: str | None = None, filled_size: float | None = None, mark_price: float | None = None,
    *, maker_receipt: tuple[str, maker_close.Confirmation, dict] | None = None,
) -> bool:
    """Update a trade row with fill details from direct execution.

    `filled_size` is the size the exchange actually filled (an IOC entry can
    partial-fill). On an entry fill we persist it to trades.size so stops,
    closes, and PnL act on the real position rather than the requested size.

    Execution-quality instrumentation: `signal_price` is the backtest-EXPECTED
    price for this leg (the kernel's next-bar-open fill) and is persisted to
    signal_entry/exit_price, so entry/exit_slippage_bps is the realized
    expected-vs-actual skew (adverse-positive). `mark_price` — the venue mark at
    the moment the order was placed — splits that skew: expected -> mark is the
    decision-lag component (persisted as entry/exit_lag_bps); mark -> fill is
    venue slippage (the remainder). A paper fill IS the mark, so paper skew is
    pure lag.
    """
    if _coerce_positive_float(fill_price) is None:
        return False
    if fill_kind == "entry" and filled_size is not None and _coerce_positive_float(filled_size) is None:
        return False  # never turn a zero/invalid fill into the requested position
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Legacy migration fixtures have fewer columns. Load the available
            # row once under the writer lock so exit ownership cannot change.
            row = conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
            if not row:
                return False

            row_keys = set(row.keys()) if hasattr(row, "keys") else set()

            direction = (row["direction"] or "long").lower()
            from forven.transition_evidence import result_object

            signal_data = result_object(row["signal_data"])
            if signal_data is None:
                return False
            if (fill_kind == "entry" and "execution_type" in row_keys
                    and str(row["execution_type"] or "").lower() == "live"
                    and (row["status"] != "OPEN" or maker_close.KEY in signal_data
                         or maker_close.emergency_pending(signal_data) or signal_data.get("pending_close_reconcile")
                         or signal_data.get("partial_close") or signal_data.get("partial_closes")
                         or ("fill_exit_price" in row_keys and row["fill_exit_price"] is not None))):
                # A delayed entry receipt cannot reclaim units already sold,
                # change a close's cost basis, or resurrect a completed trade.
                return False
            if maker_receipt is not None:
                client_id, confirmed, order_meta = maker_receipt
                claim = signal_data.get(maker_close.KEY)
                if (fill_kind != "exit" or not claim or claim["client_id"] != client_id
                        or confirmed.amount != claim["lot"] or confirmed.price != fill_price):
                    return False
                maker_close.validate_fill(conn, trade_id, claim, confirmed)
                signal_data.update(order_meta)
            if exchange_order_id:
                # Keep the leg history separate from authoritative reconciliation fields.
                history = signal_data.get("fill_order_history")
                history = list(history) if isinstance(history, list) else []
                leg = {"kind": fill_kind, "order_id": str(exchange_order_id), "price": float(fill_price)}
                if leg not in history:
                    history.append(leg)
                signal_data["fill_order_history"] = history
                signal_data["exchange_order_id"] = exchange_order_id
                if fill_kind == "entry":
                    signal_data["entry_exchange_order_id"] = exchange_order_id
                elif fill_kind == "exit":
                    signal_data["exit_exchange_order_id"] = exchange_order_id

            updates: list[str] = []
            values: list = []

            if fill_kind == "entry":
                updates.extend(["fill_entry_price = ?", "entry_price = ?"])
                values.append(float(fill_price))
                values.append(float(fill_price))
                if filled_size is not None:
                    try:
                        filled_size_f = float(filled_size)
                    except (TypeError, ValueError):
                        filled_size_f = 0.0
                    if filled_size_f > 0:
                        if "size" in row_keys:
                            updates.append("size = ?")
                            values.append(filled_size_f)
                        signal_data["filled_size"] = filled_size_f
                # The exchange can round or partially fill an order. Preserve
                # requested/submitted intent, then account from confirmed units.
                if signal_data.get("kernel_managed"):
                    actual_units = _coerce_positive_float(signal_data.get("filled_size"))
                    if actual_units is None and "size" in row_keys:
                        actual_units = _coerce_positive_float(row["size"])
                    entry_equity = _coerce_positive_float(signal_data.get("kernel_equity_at_entry"))
                    entry_leverage = _coerce_positive_float(row["leverage"]) if "leverage" in row_keys else None
                    if actual_units and entry_equity and entry_leverage:
                        actual_fraction = actual_units * float(fill_price) / (entry_equity * entry_leverage)
                        signal_data["kernel_size_fraction"] = actual_fraction
                        signal_data["sizing_filled_units"] = actual_units
                        signal_data["sizing_notional_usd"] = actual_units * float(fill_price)
                        signal_data["sizing_margin_usd"] = actual_units * float(fill_price) / entry_leverage
                        exchange_leverage = _coerce_positive_float(signal_data.get("exchange_leverage"))
                        if exchange_leverage:
                            signal_data["exchange_margin_usd"] = actual_units * float(fill_price) / exchange_leverage
                        stop = _coerce_positive_float(signal_data.get("stop_loss_price"))
                        if stop:
                            signal_data["sizing_loss_at_stop_usd"] = actual_units * abs(float(fill_price) - stop)
                        requested = _coerce_positive_float(signal_data.get("kernel_requested_size_fraction"))
                        if requested:
                            signal_data["execution_allocation_ratio"] = actual_fraction / requested
                        submitted = _coerce_positive_float(signal_data.get("sizing_submitted_units"))
                        if submitted:
                            signal_data["sizing_fill_ratio"] = actual_units / submitted
                signal_data.pop("pending_open_reconcile", None)
                signal_data.pop("pending_open_reconcile_at", None)
                signal_data.pop("open_execution_failure_reason", None)
                signal_data.pop("fill_persistence_failed", None)
                signal_data["entry_finalization_state"] = "finalized_direct"
                signal_data["entry_finalized_at"] = get_now().isoformat()
                ref_price = signal_data.get("expected_entry_price") or signal_price or row["signal_entry_price"]
                if signal_data.get("entry_reference_unavailable"):
                    ref_price = None
                    updates.extend(["signal_entry_price = NULL", "entry_slippage_bps = NULL", "entry_lag_bps = NULL"])
                    signal_price = None
                if signal_price not in (None, 0):
                    updates.append("signal_entry_price = ?")
                    values.append(float(ref_price))
                if ref_price not in (None, 0):
                    side = "buy" if direction == "long" else "sell"
                    updates.append("entry_slippage_bps = COALESCE(?, entry_slippage_bps)")
                    values.append(_signed_slippage_bps(float(ref_price), float(fill_price), side))
                    if mark_price not in (None, 0):
                        updates.append("entry_lag_bps = COALESCE(?, entry_lag_bps)")
                        values.append(_signed_slippage_bps(float(ref_price), float(mark_price), side))
            elif fill_kind == "exit":
                updates.extend(["fill_exit_price = ?", "exit_price = ?"])
                values.append(float(fill_price))
                values.append(float(fill_price))
                ref_price = signal_data.get("expected_exit_price") or signal_price or row["signal_exit_price"]
                if signal_data.get("exit_reference_unavailable"):
                    ref_price = None
                    updates.extend(["signal_exit_price = NULL", "exit_slippage_bps = NULL", "exit_lag_bps = NULL"])
                    signal_price = None
                if signal_price not in (None, 0):
                    updates.append("signal_exit_price = ?")
                    values.append(float(ref_price))
                if ref_price not in (None, 0):
                    side = "sell" if direction == "long" else "buy"
                    updates.append("exit_slippage_bps = COALESCE(?, exit_slippage_bps)")
                    values.append(_signed_slippage_bps(float(ref_price), float(fill_price), side))
                    if mark_price not in (None, 0):
                        updates.append("exit_lag_bps = COALESCE(?, exit_lag_bps)")
                        values.append(_signed_slippage_bps(float(ref_price), float(mark_price), side))
            else:
                return False

            updates.append("signal_data = ?")
            values.append(json.dumps(signal_data))
            values.append(str(trade_id))
            values_sql = ", ".join(updates)
            conn.execute(f"UPDATE trades SET {values_sql} WHERE id = ?", values)
        return True
    except Exception as exc:
        log.error("Could not persist %s fill for trade %s: %s", fill_kind, trade_id, exc)
        return False


def _persist_live_entry_fill(
    trade_id: str,
    fill_price: float,
    *,
    signal_price: float | None,
    exchange_order_id: str | None,
    filled_size: float | None,
    mark_price: float | None,
    attempts: int = 3,
) -> bool:
    """Persist a confirmed live entry fill with a short, bounded retry window."""
    attempt_count = max(1, int(attempts))
    for attempt in range(1, attempt_count + 1):
        if _update_trade_fill(
            trade_id,
            fill_price,
            "entry",
            signal_price=signal_price,
            exchange_order_id=exchange_order_id,
            filled_size=filled_size,
            mark_price=mark_price,
        ):
            return True
        if attempt < attempt_count:
            time.sleep(0.05 * attempt)
    return False


def _emit_live_execution_critical(
    event_type: str,
    *,
    trade_id: str,
    title: str,
    summary: str,
    body: str,
    dedupe_prefix: str,
) -> None:
    """Best-effort critical operator notification for post-fill safety faults."""
    try:
        from forven.notifications import emit_notification

        emit_notification(
            event_type,
            severity="critical",
            source="scanner",
            title=title,
            summary=summary,
            body=body,
            dedupe_key=f"{dedupe_prefix}:{trade_id}",
        )
    except Exception as exc:
        log.error("Could not emit critical %s notification for trade %s: %s", event_type, trade_id, exc)


def _pause_after_live_fill_persistence_failure(
    *, trade_id: str, asset: str, direction: str, error: str
) -> None:
    """Block further opens after an exchange fill cannot be committed locally."""
    try:
        from forven.system_pause import set_system_paused

        set_system_paused(True, paused_at=get_now().isoformat())
    except Exception as exc:
        log.critical("Could not persist system pause after fill-write failure for %s: %s", trade_id, exc)

    log.critical(
        "%s %s entry filled at the exchange but local persistence failed for trade=%s; "
        "new opens are paused pending reconciliation: %s",
        asset,
        direction,
        trade_id,
        error,
    )
    _emit_live_execution_critical(
        "trade_fill_persistence_failed",
        trade_id=trade_id,
        title=f"Live fill persistence failed ({asset})",
        summary=(
            f"{asset} {direction} filled at the exchange but could not be committed locally; "
            "new opens were paused pending reconciliation."
        ),
        body=f"trade={trade_id}: {error}",
        dedupe_prefix="fill_persistence_failed",
    )


def _live_entry_already_claimed(
    strat_id: str,
    asset: str,
    direction: str,
    signal_data: dict,
    open_book: str | None = None,
) -> bool:
    """True when this exact live bar's entry event was already claimed in portfolio_strict_intents.

    Prevents the 5-minute scanner from registering duplicate FAILED trade rows
    and spamming notifications on the same already-handled bar. The hard fence in
    recheck_entry() remains unchanged.
    """
    try:
        from forven.exchange import hyperliquid as hl
        from forven.exchange.entry_guard import account_tag
        from forven.portfolio.guards import entry_identity
        from forven.sim.clock import is_sim_active

        if is_sim_active() or _resolve_hyperliquid_testnet():
            return False
        vault = hl.vault_address_for_book(open_book) if open_book else None
        tag = account_tag(vault or hl._configured_main_wallet())
        ev_key = entry_identity(
            account=tag,
            strategy=strat_id,
            asset=str(asset).upper(),
            side=direction,
            data=signal_data,
            now_ms=time.time_ns() // 1_000_000,
        )
        with get_db_best_effort() as conn:
            return bool(
                conn.execute(
                    "SELECT 1 FROM portfolio_strict_intents WHERE event_key=?",
                    (ev_key,),
                ).fetchone()
            )
    except Exception:
        return False


def _fail_unfilled_open_trade(trade_id: str | None, reason: str | None) -> None:
    """Terminate an OPEN trade whose exchange open never filled, and release its slot.

    Call only after a definitive refusal or local validation failure. Timeouts
    and missing correlation IDs leave live risk reserved for reconciliation.
    A failed order has no P&L and must never count as a closed trade.

    Idempotent and conservative: no-op if the trade already left OPEN, or if the entry
    actually filled (a real position whose failure is post-fill must never be converted
    to FAILED here).
    """
    tid = str(trade_id or "").strip()
    if not tid:
        return
    # RETRY-STORM-2: capture the trade's identity for the in-memory cooldown
    # fallback (below) so the cooldown can still engage even if the FAILED write is
    # ultimately dropped. Populated from the row read on the first attempt.
    cooldown_strategy = ""
    cooldown_asset = ""
    cooldown_direction = ""
    marked_failed = False

    # RETRY-STORM-2: the FAILED mark is safety-critical — it is the ONLY signal the
    # scanner's failed-open cooldown reads to brake re-submission. A dropped write
    # (busy/locked DB) leaves the trade OPEN/absent, the cooldown never engages, and
    # the scanner fires a fresh REAL order every tick (retry-storm / duplicate
    # exposure). So retry the write with backoff (blocking, mirroring how
    # safety-critical risk transitions persist) before giving up.
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            with get_db() as conn:
                row = conn.execute(
                    "SELECT status, fill_entry_price, signal_data, "
                    "COALESCE(NULLIF(strategy_id, ''), strategy) AS sid, asset, direction "
                    "FROM trades WHERE id = ?",
                    (tid,),
                ).fetchone()
                if not row:
                    return  # gone — nothing to fail
                cooldown_strategy = str(row["sid"] or "").strip()
                cooldown_asset = str(row["asset"] or "").strip()
                cooldown_direction = str(row["direction"] or "long").strip().lower() or "long"
                if str(row["status"] or "").strip().upper() != "OPEN":
                    return  # already resolved — idempotent
                fill_entry = row["fill_entry_price"]
                try:
                    if fill_entry is not None and float(fill_entry) > 0:
                        return  # entry actually filled → real position, do not fail it
                except (TypeError, ValueError):
                    pass
                try:
                    signal_data = json.loads(row["signal_data"]) if row["signal_data"] else {}
                except Exception:
                    signal_data = {}
                if not isinstance(signal_data, dict):
                    signal_data = {}
                signal_data.update(
                    {
                        "open_execution_failed": True,
                        "open_execution_failure_reason": str(reason or "execution open failed"),
                        "open_execution_failed_at": get_now().isoformat(),
                    }
                )
                updated = conn.execute(
                    "UPDATE trades SET status = 'FAILED', closed_at = ?, failure_reason = ?, signal_data = ? "
                    "WHERE id = ? AND status = 'OPEN' AND COALESCE(fill_entry_price, 0) <= 0 "
                    "AND NOT EXISTS (SELECT 1 FROM portfolio_strict_preflights p "
                    "LEFT JOIN portfolio_strict_intents e ON e.trade_id=p.trade_id "
                    "WHERE p.trade_id=trades.id AND e.refused_ms IS NULL)",
                    (
                        get_now().isoformat(),
                        str(reason or "execution open failed"),
                        json.dumps(signal_data),
                        tid,
                    ),
                )
                if updated.rowcount != 1:
                    return  # reconciliation confirmed a fill or resolved the row
            marked_failed = True
            break
        except Exception as exc:  # noqa: PERF203 — retry loop is the point
            last_exc = exc
            if attempt < 2:
                time.sleep(0.25 * (2 ** attempt))  # 0.25s, 0.5s backoff
                continue

    # RETRY-STORM-2: when the durable FAILED write could NOT be confirmed, register
    # the process-local cooldown so re-submission is still braked within this
    # process. On a successful write we DON'T register it — the DB row is the
    # authoritative cooldown source and behavior stays identical to today.
    if not marked_failed and cooldown_strategy and cooldown_asset:
        try:
            from forven.exchange.risk import register_failed_open_inmem_cooldown
            register_failed_open_inmem_cooldown(cooldown_strategy, cooldown_asset, cooldown_direction)
        except Exception:
            log.debug("Open-failure cleanup: could not register in-memory cooldown", exc_info=True)

    if not marked_failed:
        log.error(
            "Open-failure cleanup: could NOT persist FAILED mark for trade %s after retries (%s). "
            "Relying on the in-memory failed-open cooldown (%s %s %s) to brake re-submission "
            "until the process restarts or the DB write recovers.",
            tid, last_exc, cooldown_strategy or "?", cooldown_asset or "?", cooldown_direction or "?",
            exc_info=last_exc is not None,
        )
        return
    # release() takes the position lock and opens its own connection, so call it
    # outside the update transaction above to avoid nested-connection lock contention.
    try:
        release(tid)
    except Exception:
        log.warning("Open-failure cleanup: marked %s FAILED but could not release its risk slot", tid, exc_info=True)
        return
    log.info(
        "Open-failure cleanup: marked unfilled trade %s FAILED (%s)",
        tid,
        reason,
    )


def _notify_live_open_blocked(strat_id: str, asset: str, reason: str, reason_class: str) -> None:
    """A refused LIVE open is a real-capital safety event the operator must see
    without reading scanner logs. The scan re-attempts while the signal stays
    active, so dedupe per (strategy, cause); the trade_blocked policy adds a 1h
    cooldown on top."""
    try:
        from forven.notifications import emit_notification
        emit_notification(
            "trade_blocked",
            severity="warn",
            source="scanner",
            title=f"Live open blocked ({asset})",
            summary=f"{strat_id}: {reason}",
            body=f"{strat_id}: {reason}",
            metadata={
                "strategy_id": strat_id,
                "asset": asset,
                "execution_mode": "live",
                "reason_class": reason_class,
            },
            dedupe_key=f"trade_blocked:{strat_id}:{reason_class}",
        )
    except Exception as exc:
        log.debug("Could not emit trade_blocked notification: %s", exc)


def _report_execution_failure(strategy_id: str | None, action: str, trade_id: str | None, reason: str | None = None) -> None:
    """Hand execution failures back to strategy development for post-mortem review."""
    # A definitive refusal can leave an unfilled trade holding a risk slot.
    # Ambiguous submissions must go to reconciliation before any release.
    # Only open-side actions ("open", "open_queue"); a close-side failure is a REAL
    # position whose exit failed and must stay OPEN for retry/reconciliation. Runs
    # before the strategy_id guard so the trade row is cleaned even without a strategy.
    if str(action or "").strip().lower().startswith("open"):
        _fail_unfilled_open_trade(trade_id, reason)

    if not strategy_id:
        return

    details = f"Execution {action} failed"
    if trade_id:
        details = f"{details}: trade={trade_id}"
    if reason:
        details = f"{details} ({reason})"

    # H9: alert the operator. The trade_failed event is fully wired (Discord +
    # in-app, 300s cooldown) but was never emitted — failures only logged +
    # demoted the strategy, so a silent open/close failure went unseen.
    try:
        from forven.notifications import emit_notification
        emit_notification(
            "trade_failed",
            severity="warning",
            source="scanner",
            title=f"Trade execution failed ({action})",
            summary=details,
            body=details,
            metadata={"strategy_id": strategy_id, "action": action, "trade_id": trade_id},
            dedupe_key=f"trade_failed:{strategy_id}:{action}:{trade_id or ''}",
        )
    except Exception as exc:
        log.debug("Could not emit trade_failed notification: %s", exc)

    try:
        from forven.brain import handoff_execution_failure_to_developer
        handoff_execution_failure_to_developer(
            strategy_id=strategy_id,
            failure_reason=details,
            actor="scanner",
        )
        log_activity("warning", "scanner", details)
    except ValueError as exc:
        log.debug("Execution failure already routed for %s: %s", strategy_id, exc)
    except Exception as exc:
        log.warning("Could not route execution failure for %s: %s", strategy_id, exc)


def _live_size_step(asset: str, venue_url: str | None = None) -> float | None:
    """The exchange's order-size step for ``asset`` (10^-szDecimals), or None
    when it is unknown. Read-only use of the Hyperliquid metadata cache."""
    try:
        from forven.exchange import hyperliquid as _hl

        url = venue_url or (
            _hl.constants.TESTNET_API_URL if _resolve_hyperliquid_testnet() else _hl.constants.MAINNET_API_URL
        )
        coin = str(asset or "").strip().upper().split("/")[0].split("-")[0]
        szd = _hl._get_sz_decimals(url).get(coin)
        if szd is None and url == _hl.constants.TESTNET_API_URL:
            szd = _hl._SZ_DECIMALS_FALLBACK.get(coin)
        return 10.0 ** (-szd) if type(szd) is int and 0 <= szd <= 8 else None
    except Exception:
        return None


def _strict_live_size(
    asset: str,
    units: float,
    full_units: float,
    price: float,
    *,
    probation: dict | None,
    venue_url: str | None = None,
    sid: str = "",
    side: str = "",
    stop: float | None = None,
    target: float | None = None,
    risk_budget_usd: float | None = None,
) -> tuple[float | None, str | None]:
    """Fit the submitted lots to the IOC bounds. The minimum can only veto."""
    from forven.portfolio.ownership import incumbent_hold

    if reason := incumbent_hold():
        return None, reason
    from forven.exchange import hyperliquid as hl
    from forven.portfolio.sizing import bounded_units, decimal, positive

    url = venue_url or (
        hl.constants.TESTNET_API_URL if _resolve_hyperliquid_testnet() else hl.constants.MAINNET_API_URL
    )
    step = _live_size_step(asset, url)
    if step is None:
        reason = "precision_unknown: cannot verify the order size step"
        _portfolio.note("sized", sid, asset, side, full_units, units, price, stop, step, None, reason)
        return None, reason
    worst = upper = price
    requested = units
    if url == hl.constants.MAINNET_API_URL:
        from forven.exchange.risk import get_live_notional_ceilings, resolve_live_per_trade_risk_cap

        try:
            worst, upper = hl.entry_prices(asset, price, buy=side == "long", url=url, stop=stop)
            stop = hl.round_to_tick(float(positive(stop)), asset, url)
            if side not in ("long", "short") or not (stop < price if side == "long" else stop > price):
                raise ValueError("invalid_stop")
            budget = (
                positive(risk_budget_usd)
                if risk_budget_usd is not None
                else positive(_get_real_account_equity()) * positive(resolve_live_per_trade_risk_cap())
            )
            ceiling = get_live_notional_ceilings().get(sid)
            from forven import shared_pool

            if shared_pool.pool_active():
                # Rule 1 (no silent trimming): floor only to exact exchange lot step, then refuse
                # cleanly if adverse risk or ceiling is exceeded.
                from forven.portfolio.sizing import floor_lots

                fitted = floor_lots(min(decimal(units), positive(full_units)), positive(step))
                per_unit = abs(positive(worst) - positive(stop))
                if fitted * per_unit > budget:
                    reason = (
                        f"per_trade_risk_exceeded: adverse risk ${fitted * per_unit:.2f} "
                        f"exceeds cap ${budget:.2f}"
                    )
                    _portfolio.note("sized", sid, asset, side, full_units, requested, price, stop, step, None, reason)
                    return None, reason
                if ceiling is not None and fitted * positive(upper) > positive(ceiling["ceiling_usd"]):
                    reason = f"go_live_ceiling_exceeded: notional exceeds ${ceiling['ceiling_usd']}"
                    _portfolio.note("sized", sid, asset, side, full_units, requested, price, stop, step, None, reason)
                    return None, reason
            else:
                fitted = bounded_units(
                    risk_usd=budget,
                    worst=positive(worst),
                    stop=positive(stop),
                    upper=positive(upper),
                    step=positive(step),
                    unit_cap=min(decimal(units), positive(full_units)),
                    notional_usd=positive(ceiling["ceiling_usd"]) if ceiling is not None else None,
                )
            units = float(fitted)
            if decimal(units) != fitted:
                raise ValueError("inexact_lot")
        except Exception:
            reason = "bounds_unavailable: cannot verify protective price, live risk or notional limits"
            _portfolio.note("sized", sid, asset, side, full_units, requested, price, stop, step, None, reason)
            return None, reason
    if units == 0:
        rounded, reason = None, "zero_after_rounding: no whole lot fits the authorized bounds"
    else:
        from forven import shared_pool

        if shared_pool.pool_active():
            floor_ok, floor_reason = shared_pool.check_order_floors(
                units=units,
                price=price,
                worst_price=worst,
                stop_price=stop,
                take_profit=target,
                side=side,
            )
            if floor_ok:
                fund_ok, fund_reason = shared_pool.check_adverse_funding(asset, side)
                rounded, reason = (units, None) if fund_ok else (None, fund_reason)
            else:
                rounded, reason = None, floor_reason
        else:
            rounded, reason = _probation_rules.min_order_units(
                units=units,
                full_units=full_units,
                price=min(price, worst),
                min_notional_usd=_MIN_LIVE_ORDER_NOTIONAL_USD,
                size_step=step,
            )
    if probation is not None:
        probation.update(
            full_units=full_units, authorized_units=requested, size_step=step, rounded_units=rounded
        )
    _portfolio.note(
        "sized",
        sid,
        asset,
        side,
        full_units,
        requested,
        price,
        stop,
        step,
        rounded,
        reason,
        worst,
        upper,
        units,
    )
    return rounded, reason


def _resolve_hyperliquid_testnet() -> bool:
    """Resolve HyperLiquid testnet preference with the shared exchange helper."""
    from forven.exchange.hyperliquid import resolve_configured_testnet

    return resolve_configured_testnet(default_testnet=True)


def _exchange_margin_leverage(leverage: object) -> int | None:
    """The whole-number leverage to set at the venue for a validated leverage.

    Hyperliquid (like Propr) only takes integer leverage, but there leverage is
    just the MARGIN setting: position size is the order's units, which the
    kernel computes from the VALIDATED leverage (sizing.position_units), so
    notional, PnL, fees and funding match the backtest whatever integer the
    venue holds. Round UP, never down: the venue then never asks for more
    collateral than the backtest's margin model reserved (notional / validated
    leverage). The cost is a nearer liquidation, which _kernel_open_live_trade
    checks against the protective stop. None for an unusable value.
    """
    try:
        lev = float(leverage)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(lev) or lev <= 0:
        return None
    # Tolerance: a float-built 2.0000000000000004 must not round up a notch.
    return max(1, math.ceil(lev - 1e-9))


class LiveOpenRefused(RuntimeError):
    """A definitive refusal before submission or an explicit venue rejection."""


class _SizingChanged(LiveOpenRefused):
    """Sizing changed before any entry order was sent."""


def _check_order_simulation_scope(trade_id: str) -> None:
    """Check the committed test flag, bypassing the scan's timed settings cache."""
    from forven.db import paper_test_blocks_orders

    try:
        settings = kv_get("forven:settings", {})
    except Exception as exc:
        raise LiveOpenRefused(f"refusing to open {trade_id}: cannot verify paper test settings") from exc
    if paper_test_blocks_orders(settings):
        raise LiveOpenRefused(f"refusing to open {trade_id}: stop paper test mode or check settings")


def _settle_maker_reduction(
    trade_id: str, client_id: str, fill: maker_close.Confirmation, *, expected: dict | None = None,
) -> None:
    """Release only the exact terminal claim, after booking any confirmed slice."""
    from forven.db import get_db_immediate

    with get_db_immediate() as conn:
        row = conn.execute("SELECT signal_data FROM trades WHERE id=? AND status='OPEN'", (trade_id,)).fetchone()
        claim = parse_trade_signal_data(row[0]).get(maker_close.KEY) if row else None
        if not claim or claim["client_id"] != client_id or (expected is not None and expected != claim):
            raise ValueError("close_claim_changed")
        child_id = None
        if fill.amount:
            child_id = next_container_id(conn, "E")
            while conn.execute("SELECT 1 FROM trades WHERE id=?", (child_id,)).fetchone():
                child_id = next_container_id(conn, "E")
        maker_close.release(conn, trade_id, claim, fill=fill, child_id=child_id)
    if fill.amount:
        from forven import live_netting

        live_netting.reduction_booked(str(trade_id), fill.amount)


def _execute_direct(
    action: str,
    trade_id: str,
    strat_id: str,
    asset: str,
    direction: str,
    size: float,
    price: float,
    stop_loss: float | None = None,
    take_profit: float | None = None,
    leverage: float = 1.0,
    close_reason: str | None = None,
    testnet_only: bool = False,
    recheck_pool: Callable[[tuple[str, str] | None], None] | None = None,
    pool_revision: str | None = None,
) -> dict:
    """Execute directly on exchange and update DB with the fill."""
    from forven.portfolio.ownership import incumbent_hold

    if action == "open" and (hold := incumbent_hold()):
        raise LiveOpenRefused(hold)
    from forven.exchange.hyperliquid import close_position, market_order
    from forven.sim.clock import is_sim_active

    testnet = _resolve_hyperliquid_testnet()
    if action == "open" and not is_sim_active() and not testnet and not testnet_only:
        from forven.exchange.risk import assert_entry_unclaimed

        assert_entry_unclaimed(trade_id)
    if action == "open" and testnet_only and testnet is not True:
        raise LiveOpenRefused(f"refusing to open {trade_id}: paper orders are limited to testnet")
    # Route to the trade's direction sub-account (Approach C). The book was
    # stored at OPEN time and persists for the CLOSE, so a position always
    # closes on the SAME account that holds it. NULL book (paper/legacy) and an
    # unconfigured long book resolve to None = master wallet (unchanged).
    # strict=True: a resolution failure must FAIL the order (not silently route
    # to master), so a routed close can't no-op and strand a live position.
    vault_address = _resolve_trade_vault_address(trade_id, strict=True)
    # NETTING-1: with the live netting engine on, the master wallet's position
    # on a coin is shared by every live strategy trading it. The order then
    # carries no stop/target of its own (Forven runs those; the coin has one
    # disaster stop) and a close may have to move the position through zero.
    from forven import live_netting as _netting

    netting_on = (not is_sim_active()) and _netting.active_for(vault_address)

    def _extract_order_meta(payload: dict) -> tuple[float | None, str | None, dict]:
        if not isinstance(payload, dict):
            return None, None, {}

        fill = (
            payload.get("entry_price")
            or payload.get("exit_price")
            or payload.get("close_price")
            or payload.get("fill_price")
            or payload.get("mid")
        )
        order_ids = payload.get("order_ids")
        order_id_map = order_ids if isinstance(order_ids, dict) else {}
        client_order_ids = payload.get("client_order_ids")
        client_order_id_map = client_order_ids if isinstance(client_order_ids, dict) else {}
        exchange_order_id = (
            payload.get("order_id")
            or payload.get("orderId")
            or payload.get("oid")
            or order_id_map.get("entry")
            or order_id_map.get("exit")
        )
        try:
            fill_value = float(fill) if fill is not None else None
        except Exception:
            fill_value = None
        exchange_order_text = str(exchange_order_id) if exchange_order_id is not None else None
        metadata = {}
        if payload.get("portfolio_execution"):
            from forven.portfolio.execution import clean_receipt

            key = "portfolio_execution" if action == "open" else "portfolio_exit_execution"
            metadata[key] = clean_receipt(payload["portfolio_execution"])
        for payload_key, signal_key in (
            ("entry_order_id", "entry_exchange_order_id"),
            ("exit_order_id", "exit_exchange_order_id"),
            ("stop_order_id", "exchange_stop_order_id"),
            ("take_profit_order_id", "exchange_take_profit_order_id"),
        ):
            raw_value = payload.get(payload_key)
            if raw_value is None and signal_key == "entry_exchange_order_id":
                raw_value = order_id_map.get("entry")
            if raw_value is None and signal_key == "exit_exchange_order_id":
                raw_value = order_id_map.get("exit")
            if raw_value is None and signal_key == "exchange_stop_order_id":
                raw_value = order_id_map.get("stop")
            if raw_value is None and signal_key == "exchange_take_profit_order_id":
                raw_value = order_id_map.get("take_profit") or order_id_map.get("tp")
            if raw_value is not None:
                metadata[signal_key] = str(raw_value)
        for label, signal_key in (
            ("entry", "entry_exchange_client_order_id"),
            ("exit", "exit_exchange_client_order_id"),
            ("stop", "exchange_stop_client_order_id"),
            ("take_profit", "exchange_take_profit_client_order_id"),
        ):
            raw_value = client_order_id_map.get(label)
            if raw_value is not None:
                metadata[signal_key] = str(raw_value)
        return fill_value, exchange_order_text, metadata

    if action == "open":
        if direction not in ("long", "short"):
            raise LiveOpenRefused(f"refusing to open {trade_id}: invalid direction")
        if stop_loss is None and not is_sim_active():
            raise LiveOpenRefused(f"refusing to open {trade_id} without a protective stop")
        inputs = {"size": size, "price": price}
        if stop_loss is not None:
            inputs["stop_loss"] = stop_loss
        if take_profit is not None:
            inputs["take_profit"] = take_profit
        if leverage is not None:
            inputs["leverage"] = leverage
        for name, value in inputs.items():
            if isinstance(value, bool) or _coerce_positive_float(value) is None:
                raise LiveOpenRefused(f"refusing to open {trade_id}: {name} must be finite and positive")
        # H8: re-assert the trading halt at EXECUTION time. can_open checked it
        # earlier, but the kill-switch / daily-loss halt may have fired in the
        # window since; never open a NEW position into an active halt.
        if not is_sim_active():
            from forven.exchange.risk import is_trading_allowed
            _halt_ok, _halt_reason = is_trading_allowed()
            if not _halt_ok:
                raise LiveOpenRefused(f"refusing to open {trade_id}: trading halted — {_halt_reason}")
        # LIVE-CLAMP-1 backstop: no real-capital open may risk more than the
        # per-trade cap of real account equity at its protective stop, whichever
        # caller sized it — kernel mirror-parity sizing deliberately skips the
        # risk-budget caps, so this is the final hard bound on a single order's
        # loss-at-stop. Fail closed when the cap or real equity can't resolve.
        # Sim and testnet orders are exempt (no real capital at risk).
        # The bound itself lives in forven.exchange.risk.check_live_loss_at_stop
        # so the manual live open (api_domains/paper_control._live_open, which
        # places its own market_order and never reaches this choke point) shares
        # ONE definition instead of a drifting copy.
        if not is_sim_active() and not testnet:
            _real_equity = _coerce_positive_float(_get_real_account_equity())
            _clamp_ok, _clamp_why = check_live_loss_at_stop(
                size=float(size), price=float(price), stop_loss=stop_loss,
                equity=_real_equity,
            )
            if not _clamp_ok:
                raise LiveOpenRefused(f"refusing to open {trade_id}: {_clamp_why}")
            # ORDER-BOUND-1: the operator's typed GO-LIVE ceiling and the
            # account-level portfolio budget belong at the ORDER, not only at the
            # callers that remember to run them. The kernel live path checks both
            # before sizing; the LEGACY path (_open_via_execution -> here) reached
            # a real exchange order with neither — _guard_open_trade_execution_intent
            # claimed to cover it but has exactly one caller (execute_trade_intent)
            # that this path never reaches. Re-running them here is idempotent for
            # the kernel path (same figures, same verdict) and is the only bound on
            # the legacy one. The trade row is already INSERTED by both callers, so
            # exclude it from the exposure tally or this order is counted twice.
            _add_notional = float(size) * float(price)
            _add_risk = (
                abs(float(price) - float(stop_loss)) * float(size)
                if stop_loss is not None
                else _add_notional * 0.03  # no stop known — conservative floor
            )
            _cl_ok, _cl_why = check_live_strategy_ceiling(strat_id, _add_notional)
            if not _cl_ok:
                raise LiveOpenRefused(f"refusing to open {trade_id}: {_cl_why}")
            _pb_ok, _pb_why = check_live_portfolio_budget(
                asset, direction, add_risk_usd=_add_risk, add_notional_usd=_add_notional,
                equity=_real_equity, exclude_trade_ids={str(trade_id)},
                proposal={"mark_price":price,"units":size,"stop_price":stop_loss,"target_price":take_profit},
            )
            if not _pb_ok:
                raise LiveOpenRefused(f"refusing to open {trade_id}: {_pb_why}")
            from forven.portfolio.guards import entry_hold

            hold = entry_hold(get_db_best_effort, exclude={str(trade_id)})
            if hold == "protection_unknown" and netting_on and _netting.confirm_replacement_stops():
                # One observation before any claim or send. Re-run the complete
                # guard and keep the later checks at leverage and dispatch.
                hold = entry_hold(
                    get_db_best_effort, exclude={str(trade_id)},
                    netting_account=_netting._stop_account(False) or "",
                )
            if hold:
                raise LiveOpenRefused(f"refusing to open {trade_id}: {hold}. Reconcile live positions first.")
        entry_options = {}
        if not is_sim_active() and not testnet:
            from forven.exchange.hyperliquid import strict_bound
            from forven.exchange.risk import SubmissionPending, recheck_entry as recheck

            try:
                entry_options["entry_bound"] = strict_bound(
                    trade_id=trade_id, strategy_id=strat_id, asset=asset, direction=direction,
                    units=size, reference=price, stop=stop_loss, testnet=testnet,
                    vault=vault_address, netted=netting_on, take_profit=take_profit,
                    pool_revision=pool_revision,
                )
            except ValueError as exc:
                raise LiveOpenRefused(f"refusing to open {trade_id}: {exc}") from exc
            except Exception as exc:
                raise LiveOpenRefused(f"refusing to open {trade_id}: entry price bounds unavailable") from exc
            bound = entry_options["entry_bound"]
            # The actual IOC can trade at its adverse edge. Never reserve only the mid.
            _clamp_ok, _clamp_why = check_live_loss_at_stop(
                size=size, price=float(bound.worst_price), stop_loss=float(bound.stop), equity=_real_equity,
            )
            _cl_ok, _cl_why = check_live_strategy_ceiling(strat_id, float(bound.valuation))
            _pb_ok, _pb_why = check_live_portfolio_budget(
                asset, direction, add_risk_usd=float(bound.adverse_risk), add_notional_usd=float(bound.valuation),
                equity=_real_equity, exclude_trade_ids={str(trade_id)}, leverage=leverage, bound=bound,
            )
            for passed, detail in ((_clamp_ok, _clamp_why), (_cl_ok, _cl_why), (_pb_ok, _pb_why)):
                if not passed:
                    raise LiveOpenRefused(f"refusing to open {trade_id} at the IOC limit: {detail}")
            try:
                recheck(bound, f"{trade_id}:open")
            except SubmissionPending:
                # Another attempt owns the trade. Never mark its position FAILED.
                raise
            except ValueError as exc:
                raise LiveOpenRefused(f"refusing to open {trade_id}: {exc}") from exc
            except Exception as exc:
                raise LiveOpenRefused(f"refusing to open {trade_id}: entry evidence unavailable") from exc
        def record_refusal() -> None:
            if entry_options:
                from forven.exchange.risk import confirm_entry_refusal

                confirm_entry_refusal(entry_options["entry_bound"])

        # B2: set + confirm leverage/margin mode on the routed account BEFORE the
        # entry, so the position uses the leverage our risk/stop math assumes
        # instead of the venue default (often 20-40x). Fail closed if it can't be
        # set — opening at an unknown leverage silently invalidates the stop math.
        # LEV-EXACT-1: every live lane maps a fractional leverage UP here (see
        # _exchange_margin_leverage) instead of set_leverage's round-to-nearest,
        # which silently went DOWN (1.3 -> 1). An omitted leverage keeps
        # the legacy 1x default. Explicit malformed values were refused above.
        exchange_leverage = _exchange_margin_leverage(leverage) or 1
        if netting_on:
            # The coin's margin setting is shared: never lower it under a row
            # that is already open at a higher leverage.
            exchange_leverage = max(exchange_leverage, int(_netting.coin_leverage(asset) or 0))
        if not is_sim_active():
            from forven.exchange.hyperliquid import set_leverage
            _check_order_simulation_scope(trade_id)
            try:
                lev_res = set_leverage(
                    asset, exchange_leverage, testnet=testnet, vault_address=vault_address, **entry_options,
                )
            except RuntimeError as exc:
                # The adapter raises this local refusal while building the client,
                # before claiming leverage or submitting an order. Keep unknown
                # failures and competing claims on the reconciliation path.
                if not entry_options or type(exc) is not RuntimeError or not str(exc).startswith(
                    "HyperLiquid API wallet is not approved for the configured main wallet. "
                ):
                    raise
                assert_entry_unclaimed(trade_id)
                raise LiveOpenRefused(
                    f"refusing to open {trade_id}: Hyperliquid API wallet is not approved for the configured main wallet"
                ) from None
            if entry_options and (not isinstance(lev_res, dict) or lev_res.get("status") != "ok"):
                record_refusal()
                failure = lev_res.get("error") if isinstance(lev_res, dict) else None
                raise LiveOpenRefused(f"refusing to open {trade_id}: {failure or 'unconfirmed leverage'}")
            if isinstance(lev_res, dict) and lev_res.get("error"):
                record_refusal()
                raise LiveOpenRefused(
                    f"refusing to open {trade_id}: could not set exchange leverage for {asset}: {lev_res.get('error')}"
                )
        market_order_kwargs = {
            "asset": asset,
            "side": direction,
            "size": size,
            "stop_loss_price": stop_loss,
            "idempotency_key": f"{trade_id}:open",
            "testnet": testnet,
        }
        if vault_address:
            market_order_kwargs["vault_address"] = vault_address
        if take_profit is not None:
            market_order_kwargs["take_profit_price"] = take_profit
        from forven.execution_results import definitive_open_refusal, parse_open_receipt

        # A separate process may change modes while the venue confirms leverage.
        if not is_sim_active():
            try:
                _check_order_simulation_scope(trade_id)
            except LiveOpenRefused:
                record_refusal()
                raise
            if testnet_only and _resolve_hyperliquid_testnet() is not True:
                raise LiveOpenRefused(f"refusing to open {trade_id}: paper orders are limited to testnet")
        if recheck_pool is not None:
            bound = entry_options.get("entry_bound")
            try:
                recheck_pool((bound.attempt, bound.terms) if bound is not None else None)
            except _SizingChanged:
                record_refusal()
                raise
            if testnet:
                entry_options["testnet_sizing_check"] = lambda: recheck_pool(None)
        try:
            if netting_on:
                result = _netting.market_order(
                    asset, direction, size, idempotency_key=f"{trade_id}:open", testnet=testnet, **entry_options,
                )
            else:
                result = market_order(**market_order_kwargs, **entry_options)
        except RuntimeError as exc:
            # Only the adapter's explicit exchange rejection proves no order
            # was accepted. A disconnected response or absent ID does not.
            if definitive_open_refusal(exc):
                record_refusal()
                raise LiveOpenRefused(str(exc)) from exc
            raise
        if isinstance(result, dict):
            if result.get("error"):
                if definitive_open_refusal(result):
                    record_refusal()
                    raise LiveOpenRefused(str(result["error"]))
                raise RuntimeError(result["error"])
            _, exchange_order_id, order_meta = _extract_order_meta(result)
            receipt = parse_open_receipt(result, size, netting=netting_on)
            fill, filled_size_f = receipt if receipt else (None, None)
            if not receipt:
                result["fill_price_unknown"] = True
                order_meta["pending_open_reconcile"] = True
                order_meta["pending_open_reconcile_at"] = get_now().isoformat()
                order_meta["entry_finalization_state"] = "reconcile_required"
            if netting_on:
                # No resting order belongs to this trade: say so, so nothing
                # later looks for one or reports the position as unprotected.
                order_meta["netting"] = True
                order_meta["netting_account"] = _netting._stop_account(testnet)
                order_meta["exchange_stop_requested"] = False
                order_meta["exchange_take_profit_requested"] = False
                if result.get("netting_fill_price_estimated"):
                    order_meta["netting_fill_price_estimated"] = True
            else:
                if stop_loss is not None:
                    order_meta["exchange_stop_price"] = float(stop_loss)
                order_meta["exchange_stop_requested"] = stop_loss is not None
                if take_profit is not None:
                    order_meta["exchange_take_profit_price"] = float(take_profit)
                order_meta["exchange_take_profit_requested"] = take_profit is not None
            order_meta["exchange_leverage"] = exchange_leverage
            venue_size = _coerce_positive_float(result.get("requested_size")) or float(size)
            # The adapter reports its lot-rounded order quantity. Keep that
            # separate from strategy sizing and from an actual partial fill.
            order_meta["sizing_submitted_units"] = venue_size
            order_meta["sizing_lot_reduction_units"] = max(0.0, float(size) - venue_size)
            _update_trade_signal_data(trade_id, {
                "sizing_submitted_units": venue_size,
                "sizing_lot_reduction_units": order_meta["sizing_lot_reduction_units"],
            })
            if filled_size_f is not None and filled_size_f + 1e-12 < venue_size:
                order_meta["partial_fill"] = True
                order_meta["requested_size"] = venue_size
                order_meta["filled_size"] = filled_size_f
                log.warning(
                    "Partial fill on %s %s trade=%s: requested %s, filled %s",
                    asset, direction, trade_id, venue_size, filled_size_f,
                )
            if fill is not None:
                _fill_persisted = _persist_live_entry_fill(
                    trade_id,
                    fill,
                    signal_price=price,
                    exchange_order_id=exchange_order_id,
                    filled_size=filled_size_f,
                    mark_price=result.get("mid"),
                )
                if not _fill_persisted:
                    order_meta["pending_open_reconcile"] = True
                    order_meta["pending_open_reconcile_at"] = get_now().isoformat()
                    order_meta["fill_persistence_failed"] = True
                    order_meta["entry_finalization_state"] = "reconcile_required"
                    result["fill_persistence_failed"] = True
                    if not is_sim_active():
                        _pause_after_live_fill_persistence_failure(
                            trade_id=trade_id,
                            asset=asset,
                            direction=direction,
                            error="entry fill write failed after 3 attempts",
                        )
            if exchange_order_id is not None and "entry_exchange_order_id" not in order_meta:
                order_meta["entry_exchange_order_id"] = exchange_order_id
            if order_meta:
                _update_trade_signal_data(trade_id, order_meta)
            # HL-1: the entry filled but a protective leg was rejected by the
            # exchange (e.g. "would immediately trigger" in a fast move). The
            # position is REAL and now tracked (fill recorded above) — arm the
            # missing leg with a standalone reduce-only order. If that also fails,
            # flag it (the periodic reconcile's _repair_position_protection re-arms a
            # missing stop as a backstop) and raise a CRITICAL operator alert. NEVER
            # discard the fill (the unprotected-orphan bug).
            _protective_failed = result.get("protective_leg_failed") or []
            if _protective_failed and fill is not None and not is_sim_active():
                from forven.exchange.hyperliquid import place_protective_stop, place_take_profit
                _prot_kwargs = {"testnet": testnet}
                if vault_address:
                    _prot_kwargs["vault_address"] = vault_address
                _protection_size = (
                    filled_size_f
                    if filled_size_f is not None and filled_size_f > 0
                    else float(size)
                )
                if "stop" in _protective_failed and stop_loss is not None:
                    try:
                        _ps = place_protective_stop(
                            asset, direction, _protection_size, float(stop_loss), **_prot_kwargs
                        )
                        if isinstance(_ps, dict) and not _ps.get("error") and _ps.get("stop_order_id"):
                            _update_trade_signal_data(trade_id, {
                                "exchange_stop_order_id": str(_ps["stop_order_id"]),
                                "protective_stop_rearmed": True,
                            })
                        else:
                            _update_trade_signal_data(trade_id, {"protective_stop_unarmed": True})
                            _err = (_ps or {}).get("error") if isinstance(_ps, dict) else None
                            log.error(
                                "[%s] %s entry FILLED but stop leg rejected AND re-arm failed (trade=%s): %s — "
                                "periodic reconcile will retry", strat_id, asset, trade_id, _err,
                            )
                            _emit_live_execution_critical(
                                "trade_protective_unarmed",
                                trade_id=trade_id,
                                title=f"Live position temporarily UNPROTECTED ({asset})",
                                summary=(
                                    f"{asset} {direction} entry filled but the protective stop could not "
                                    "be armed; reconcile will retry."
                                ),
                                body=f"trade={trade_id}: {_err}",
                                dedupe_prefix="protective_unarmed",
                            )
                    except Exception as _exc:
                        _update_trade_signal_data(trade_id, {"protective_stop_unarmed": True})
                        log.error("[%s] re-arm stop after rejected bracket leg raised for %s trade=%s: %s", strat_id, asset, trade_id, _exc)
                        _emit_live_execution_critical(
                            "trade_protective_unarmed",
                            trade_id=trade_id,
                            title=f"Live position temporarily UNPROTECTED ({asset})",
                            summary=(
                                f"{asset} {direction} entry filled but protective-stop re-arming raised; "
                                "reconcile will retry."
                            ),
                            body=f"trade={trade_id}: {_exc}",
                            dedupe_prefix="protective_unarmed",
                        )
                if "take_profit" in _protective_failed and take_profit is not None:
                    try:
                        _tp = place_take_profit(
                            asset, direction, _protection_size, float(take_profit), **_prot_kwargs
                        )
                        if isinstance(_tp, dict) and not _tp.get("error") and _tp.get("take_profit_order_id"):
                            _update_trade_signal_data(trade_id, {
                                "exchange_take_profit_order_id": str(_tp["take_profit_order_id"]),
                                "protective_tp_rearmed": True,
                            })
                    except Exception as _exc:
                        log.warning("[%s] re-arm take-profit after rejected bracket leg failed for %s trade=%s: %s", strat_id, asset, trade_id, _exc)
        else:
            raise RuntimeError("Missing entry acknowledgement. Wait for exchange reconciliation.")
        if netting_on:
            _netting.after_fill(asset, testnet=testnet)
        try:
            from forven.mark_watcher import invalidate_armed_cache

            invalidate_armed_cache()
        except Exception:
            pass
        if fill is not None and not result.get("fill_persistence_failed"):
            log_activity("trade", "scanner", f"OPEN {strat_id} {asset} trade={trade_id} fill={fill}")
        else:
            log_activity("warning", "scanner", f"Entry {trade_id} awaits exchange reconciliation")
        return result

    if action == "close":
        from forven.portfolio.timeline import exit_start, exit_report

        exit_requested = exit_start(testnet or is_sim_active(), asset)
        close_side = "sell" if direction == "long" else "buy"
        _reason_l = str(close_reason or "").strip().lower()
        _maker_first = _reason_l in {"signal", "take_profit", "time_stop", "trailing_tp"}
        close_kwargs: dict = {"testnet": testnet, "maker_first": _maker_first}
        if _maker_first and not testnet:
            close_kwargs["maker_trade_id"] = str(trade_id)
        else:
            # A queued IOC can outlive its first read. Reserve the same
            # trade as a competing maker close at the gateway.
            close_kwargs["close_lot"] = (str(trade_id), size)
        if vault_address:
            close_kwargs["vault_address"] = vault_address
        # H6: read realized funding for this position BEFORE closing so net PnL
        # reflects carry cost, not just price + fees. HL's cumFunding.sinceOpen is
        # funding PAID since the position opened (positive = a cost to the trader).
        # Best-effort — a read failure must never block the close.
        funding_since_open_usd = None
        try:
            if netting_on:
                # The exchange reports funding for the whole shared position,
                # not for this strategy's part of it: do not book it to one trade.
                raise LookupError("shared position")
            from forven.exchange.hyperliquid import get_positions as _get_positions_for_funding
            _pos_payload = _get_positions_for_funding(
                testnet=testnet, **({"account_address": vault_address} if vault_address else {})
            )
            _asset_u = str(asset or "").strip().upper()
            for _p in (_pos_payload.get("positions", []) if isinstance(_pos_payload, dict) else []):
                _pos = _p.get("position", _p) if isinstance(_p, dict) else {}
                if str(_pos.get("coin") or "").strip().upper() == _asset_u:
                    _cf = _pos.get("cumFunding")
                    _since = _cf.get("sinceOpen") if isinstance(_cf, dict) else None
                    if _since is not None:
                        funding_since_open_usd = float(_since)
                    break
        except Exception:
            funding_since_open_usd = None
        try:
            if netting_on:
                result = _netting.close_position(
                    asset, size, close_side, testnet=testnet, trade_id=str(trade_id), maker_first=_maker_first,
                )
            else:
                result = close_position(asset, size, close_side, **close_kwargs)
        except Exception:
            exit_report(get_db_best_effort, str(trade_id), exit_requested, None, "unknown", size)
            raise
        if isinstance(result, dict) and funding_since_open_usd is not None:
            result["funding_since_open_usd"] = funding_since_open_usd
            # Persist on the trade so EVERY close path folds funding into net,
            # not just the queued-intent caller: the default fast path discards
            # this result dict, and partial/pending closes finalize later. The
            # value is re-read from signal_data by _close_trade_db at close time.
            try:
                _update_trade_signal_data(trade_id, {"close_funding_usd": funding_since_open_usd})
            except Exception:
                pass
        from forven.execution_results import parse_close_receipt

        # An absent or malformed response is an uncertain close, never a fill.
        # Persist the pending marker so a retry cannot send a second close.
        if not isinstance(result, dict):
            result = {}
        if result.get("error"):
            exit_report(get_db_best_effort, str(trade_id), exit_requested, result, "unknown", size)
            if result.get("execution_mode") == "maker_unconfirmed":
                return {**result, "_close_reconcile_state": "pending"}
            raise RuntimeError(result.get("error"))
        _, exchange_order_id, order_meta = _extract_order_meta(result)
        receipt = parse_close_receipt(result, size)
        maker_receipt = None
        if result.get("maker_close_client_id"):
            maker_receipt = maker_close.Confirmation(tuple(result["maker_close_legs"]))
            if (maker_receipt.amount != receipt.filled_size or maker_receipt.price != receipt.fill_price
                    or maker_receipt.amount > receipt.requested_size):
                return {**result, "_close_reconcile_state": "pending"}
            order_meta.update(maker_receipt.metadata())
        timing = exit_report(get_db_best_effort, str(trade_id), exit_requested, result, receipt.outcome, size)
        if timing:
            order_meta["portfolio_exit_execution"] = timing
        if netting_on:
            # A reduce-only response often has the order number only in the
            # nested fill. Keep it separate from the entry. These annotations
            # are for cost review only and never decide whether a close filled.
            from forven.execution_results import netted_close_metadata

            order_meta.update(netted_close_metadata(result, _netting._stop_account(testnet)))
        fill = receipt.fill_price if receipt.outcome == "filled" else None
        if receipt.outcome == "partial":
            # Preserve the residual and its protection, even below eight decimals.
            _closed_filled_f = receipt.filled_size
            _requested = receipt.requested_size
            residual = receipt.residual_size
            log.warning(
                "[%s] PARTIAL close %s trade=%s: filled %s of %s; residual %s kept open + protected",
                strat_id, asset, trade_id, _closed_filled_f, _requested, residual,
            )
            try:
                if maker_receipt is not None:
                    _settle_maker_reduction(trade_id, result["maker_close_client_id"], maker_receipt)
                else:
                    with get_db() as conn:
                        conn.execute("UPDATE trades SET size = ? WHERE id = ?", (residual, str(trade_id)))
            except Exception as exc:
                log.error("Could not persist residual size for %s: %s", trade_id, exc)
                if result.get("maker_close_client_id"):
                    return {**result, "_close_reconcile_state": "pending"}
            _update_trade_signal_data(trade_id, {
                "partial_close": True,
                "partial_close_filled": _closed_filled_f,
                "partial_close_residual": residual,
                "partial_close_at": get_now().isoformat(),
                **({"portfolio_exit_execution": timing} if timing else {}),
            })
            try:
                log_activity("warning", "scanner", f"PARTIAL close {strat_id} {asset} trade={trade_id} residual={residual}")
            except Exception:
                pass
            result["_close_reconcile_state"] = "partial"
            result["residual_size"] = residual
            return result
        if fill is not None:
            persisted = _update_trade_fill(
                trade_id,
                fill,
                "exit",
                signal_price=price,
                exchange_order_id=exchange_order_id,
                mark_price=result.get("mid"),
                **({"maker_receipt": (result["maker_close_client_id"], maker_receipt, order_meta)}
                   if maker_receipt is not None else {}),
            )
            if maker_receipt is not None and not persisted:
                return {**result, "_close_reconcile_state": "pending"}
        if exchange_order_id is not None and "exit_exchange_order_id" not in order_meta:
            order_meta["exit_exchange_order_id"] = exchange_order_id
        if fill is None:
            pending_meta = dict(order_meta)
            if result.get("close_price") is not None:
                pending_meta["pending_close_requested_execution_price"] = result.get("close_price")
            if result.get("mid") is not None:
                pending_meta["pending_close_mid_price"] = result.get("mid")
            mark_trade_pending_close_reconcile(
                trade_id,
                signal_exit_price=price,
                close_reason=close_reason or "scanner_execution_close_requested",
                close_price_source="scanner_signal",
                extra_signal_data=pending_meta,
            )
            result["_close_reconcile_state"] = "pending"
        else:
            result["_close_reconcile_state"] = "confirmed"
        if order_meta and fill is not None and maker_receipt is None:
            _update_trade_signal_data(trade_id, order_meta)
        log_activity("trade", "scanner", f"CLOSE {strat_id} {asset} trade={trade_id} fill={fill}")
        return result

    raise ValueError(f"invalid direct execution action: {action}")


# ─── Position Manager ─────────────────────────────────────────────────────────

# The indexed history path also resolves blank legacy IDs through strategy
# (bind the id twice). Unlike the OPEN-only path it spans all statuses, so
# SQLite can answer it from the strategy_id/strategy indexes. The COALESCE form
# can't use either, so each paper strategy's per-scan trade reads walked the
# status index (every OPEN+CLOSED row for the recorded-trades read: the whole
# table) once per strategy per pass; that cost grew with trade history. A
# ``+status`` keeps the planner off the status index.
_TRADES_FOR_STRATEGY_SQL = "(strategy_id = ? OR ((strategy_id IS NULL OR strategy_id='') AND strategy = ?))"


def _get_open_trades(strat_id: str) -> list[dict]:
    """Get open trades for a specific strategy from SQLite."""
    with get_db() as conn:
        rows = conn.execute(
            # Prefer the strategy key in the partial OPEN index. Otherwise SQLite
            # can scan every open trade per strategy. A planner hint also leaves
            # recovery databases without the unique index readable.
            "SELECT * FROM trades WHERE likely(status='OPEN') AND COALESCE(NULLIF(strategy_id, ''), strategy) = ? "
            "ORDER BY NULLIF(strategy_id, '') IS NULL, rowid",
            (strat_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def _trade_pending_close_reconcile(trade: dict) -> bool:
    return bool(parse_trade_signal_data(trade.get("signal_data")).get("pending_close_reconcile"))


# Hyperliquid refuses a reduce-only order with this text when the account holds
# nothing on that side to reduce: the position is already gone, usually because
# its exchange stop filled first. E0814 (2026-10-29) hit it three times, raising a
# failure alert each time, until position reconciliation closed the trade from the
# exchange fill 15 minutes later.
_POSITION_GONE_CLOSE_ERRORS = ("would increase position",)
_POSITION_GONE_HOLD_MINUTES = 30


def _close_refused_position_gone(reason: object) -> bool:
    text = str(reason or "").lower()
    return any(marker in text for marker in _POSITION_GONE_CLOSE_ERRORS)


def _hold_close_for_reconcile(strat_id: str, trade_id: str, asset: str, reason: object) -> None:
    """Stop re-sending a close the exchange refused because the position is gone.

    Not an execution failure: no alert and no reroute of the strategy. Position
    reconciliation closes the trade at its real exchange fill; until then (and for
    at most _POSITION_GONE_HOLD_MINUTES) the scanner sends no further close.
    """
    log.warning(
        "[%s] close refused for %s trade=%s: no position left on the exchange (%s); "
        "holding the close for reconciliation",
        strat_id, asset, trade_id, reason,
    )
    _update_trade_signal_data(str(trade_id), {
        "close_refused_position_gone_at": get_now().isoformat(),
        "close_refused_position_gone_reason": str(reason or "")[:300],
    })
    try:
        log_activity(
            "info", "scanner",
            f"Close held {strat_id} {asset} trade={trade_id}: position already closed on the exchange; "
            "waiting for reconciliation",
        )
    except Exception:
        pass


def _close_held_for_reconcile(trade: dict) -> bool:
    raw = parse_trade_signal_data(trade.get("signal_data")).get("close_refused_position_gone_at")
    if not raw:
        return False
    try:
        held_at = datetime.fromisoformat(str(raw))
    except ValueError:
        return False
    if held_at.tzinfo is None:
        held_at = held_at.replace(tzinfo=timezone.utc)
    return (get_now() - held_at).total_seconds() < _POSITION_GONE_HOLD_MINUTES * 60


def _notify_long_only_mode(asset: str) -> None:
    """Throttled operator alert that live trading is LONG ONLY (no short
    sub-account). Surfaces the Hyperliquid $100k-volume gate that blocks creating
    a 2nd sub-account. Emitted at most once per 6h via a KV timestamp, on top of
    the notification layer's own dedupe."""
    try:
        from datetime import timedelta
        now = get_now()
        last_raw = str(kv_get("live_long_only_notified_at", "") or "").strip()
        if last_raw:
            try:
                from datetime import datetime
                last = datetime.fromisoformat(last_raw.replace("Z", "+00:00"))
                if (now - last) < timedelta(hours=6):
                    return
            except Exception:
                pass
        from forven.notifications import emit_notification
        emit_notification(
            "trading_long_only",
            severity="warning",
            source="scanner",
            title="Live trading is LONG ONLY",
            summary=f"Short signals are being skipped (e.g. {asset}) — no short sub-account configured.",
            body=(
                "Live direction books are enabled but no SHORT sub-account is configured, "
                "so short signals are skipped and only longs trade.\n\n"
                "Hyperliquid requires ~$100k cumulative trading volume before a mainnet "
                "master wallet can create a 2nd sub-account. Once you can create the short "
                "sub-account, set its address in Settings → Risk → Short-book sub-account "
                "address to enable shorts."
            ),
            dedupe_key="live_long_only_mode",
        )
        kv_set("live_long_only_notified_at", now.isoformat())
    except Exception as exc:
        log.debug("Could not emit long-only notification: %s", exc)


def _resolve_trade_vault_address(trade_id, *, strict: bool = False) -> str | None:
    """Resolve the Hyperliquid sub-account address a live trade routes to, from
    its stored direction book. None = master wallet (paper/legacy/unconfigured).

    strict=True re-raises on a genuine lookup failure instead of silently
    returning the master wallet — used on the order-routing path so a resolution
    error fails the trade CLOSED rather than mis-routing a routed close to the
    master (a reduce-only no-op that would strand the real sub-account position).
    """
    normalized = str(trade_id or "").strip()
    if not normalized:
        return None
    try:
        from forven.exchange import books
        from forven.db import kv_get as _kv_get
        with get_db() as conn:
            row = conn.execute("SELECT book FROM trades WHERE id = ?", (normalized,)).fetchone()
        book = dict(row).get("book") if row else None
        if not book:
            return None
        # BOOKS-1: distinguish a LEGITIMATE master route (a long book with no
        # dedicated sub-account) from a TRANSIENT settings-read failure. The
        # convenience books.book_address() path runs through books._settings(),
        # which SWALLOWS a 'database is locked' read and returns {} -> None -> a
        # silent downgrade of a routed close to the MASTER wallet (a reduce-only
        # no-op that strands the real sub-account position). Read settings here
        # via kv_get, which RE-RAISES on a locked DB, so a transient failure
        # propagates to the except below and (strict) fails the close CLOSED.
        # Settings are read BEFORE normalize_book so a NAMED-wallet label is
        # normalized against a real registry read, not a swallowed empty one.
        settings = _kv_get("forven:settings", {})
        if not isinstance(settings, dict):
            settings = {}
        raw_label = str(book or "").strip().lower()
        label = books.normalize_book(raw_label, settings)
        if label == books.MAIN_BOOK:
            # WALLET-1: a label that is NOT literally main/blank collapsed to
            # MAIN — either a named wallet whose registry entry was removed or
            # a label this build doesn't know. Routing its order to master
            # would hit the wrong account; fail closed.
            if raw_label and raw_label != books.MAIN_BOOK:
                raise RuntimeError(
                    f"trade {normalized} routes to unknown wallet {raw_label!r} "
                    "(named-wallet registry entry missing); refusing to route to master"
                )
            return None
        addr = books.book_address(label, settings)
        if addr is None and label == books.SHORT_BOOK:
            # A routed SHORT can never legitimately close on master: shorts are
            # skipped (not opened) when no short sub-account exists, so a None
            # here means the address was cleared/unreadable -> fail closed.
            raise RuntimeError(
                f"trade {normalized} routes to the short book but its sub-account "
                "address is unavailable; refusing to downgrade the close to master"
            )
        if addr is None and label not in books.ALL_BOOKS:
            # Named wallet resolved but its address vanished between normalize
            # and resolve (registry mutation race) — same fail-closed rule.
            raise RuntimeError(
                f"trade {normalized} routes to named wallet {label!r} but its "
                "address is unavailable; refusing to downgrade to master"
            )
        return addr
    except Exception as exc:
        log.warning("Could not resolve routing book for trade %s: %s", normalized, exc)
        if strict:
            raise
        return None


def _retire_trade_protection_orders(
    asset: str, vault_address: str | None = None, *, stop_oids: list[str] | None = None,
    expected_wallet: tuple[bool, str] | None = None,
) -> list[dict]:
    """Cancel a closed trade's protective reduce-only orders.

    ``stop_oids`` (M10): when the closing trade's own stop/TP order ids are
    known, cancel ONLY those. Never broaden missing IDs into an asset-wide
    cancellation that could strip another position's protection.
    """
    normalized_asset = str(asset or "").strip().upper()
    if not normalized_asset or not isinstance(stop_oids, (list, tuple, set, frozenset)):
        return []
    only_oids = {str(o) for o in stop_oids if o}
    if not only_oids:
        return []
    try:
        return cancel_reduce_only_orders_for_asset(
            normalized_asset,
            testnet=_resolve_hyperliquid_testnet(),
            vault_address=vault_address,
            only_oids=only_oids,
            **({"expected_wallet": expected_wallet} if expected_wallet else {}),
        )
    except Exception as exc:
        log.debug("Could not retire protective orders for %s: %s", normalized_asset, exc)
        return []


def _retire_confirmed_protection(trade: dict, result: object) -> list[dict]:
    """Never reuse an order number on a different wallet after the exit."""
    trade_id = str(trade["id"])
    try:
        bound: dict[str, tuple[bool, str]] = {}
        if isinstance(result, dict) and result.get("maker_close_client_id"):
            from forven.exchange.entry_guard import account_tag
            from forven.exchange.hyperliquid import _configured_main_wallet

            vault = _resolve_trade_vault_address(trade_id, strict=True)
            with get_db() as conn:
                row = conn.execute(
                    "SELECT signal_data FROM trades WHERE id=? AND status='CLOSED' AND asset=?",
                    (trade_id, trade["asset"]),
                ).fetchone()
            closed = parse_trade_signal_data(row[0]) if row else {}
            owner = closed.get("last_maker_close") or {}
            network = _resolve_hyperliquid_testnet()
            if (result.get("netting") or closed.get("netting")
                    or owner.get("network") != ("testnet" if network else "mainnet")
                    or result.get("close_testnet", network) is not network
                    or owner.get("client_id") != result["maker_close_client_id"]
                    or owner.get("account") != result.get("close_account")
                    or owner.get("account") != account_tag(vault or _configured_main_wallet())):
                return []
            bound["expected_wallet"] = (network, owner["account"])
        elif isinstance(result, dict) and result.get("close_account"):
            if type(result.get("close_testnet")) is not bool or result.get("netting"):
                return []
            vault = _resolve_trade_vault_address(trade_id, strict=True)
            bound["expected_wallet"] = (result["close_testnet"], result["close_account"])
        else:
            vault = _resolve_trade_vault_address(trade_id)
        stop_oids = _trade_stop_oids(trade)
        if vault:
            return _retire_trade_protection_orders(trade["asset"], vault, stop_oids=stop_oids, **bound)
        return _retire_trade_protection_orders(trade["asset"], stop_oids=stop_oids, **bound)
    except Exception:
        log.warning("Could not confirm protection ownership for closed trade %s", trade_id, exc_info=True)
        return []


def _close_trade_db(
    trade_id: str,
    exit_price: float,
    pnl_pct: float,
    pnl_usd: float,
    close_reason: str | None = None,
    funding_usd: float | None = None,
    *,
    expected_close_client_id: str | None = None,
) -> bool:
    """Close a trade in SQLite and queue post-mortem.

    ``funding_usd`` (H6): realized funding PAID since open (HL cumFunding.sinceOpen,
    positive = a cost). When provided (live trades), it is folded into
    ``net_pnl_pct`` alongside fees so the recorded net reflects true carry.
    """
    closed = close_trade_record(
        trade_id,
        signal_exit_price=exit_price,
        exit_price=exit_price,
        close_reason=close_reason,
        close_incomplete=False,
        close_price_source="scanner_signal",
        expected_close_client_id=expected_close_client_id,
    )
    # The fill and finalization are separate writes. A concurrent settlement
    # or emergency pre-mark can win between them. Only the winner owns the
    # accounting, protection cleanup and release of risk capacity.
    if not closed or not closed.get("updated"):
        return False

    # Deduct exchange fees so the promotion gate sees what the strategy would NET on
    # the exchange, not gross PnL. Paper fills already include realized slippage
    # (entry/exit_slippage_bps), so we charge ONLY the round-trip taker fee here —
    # mirroring the backtest's cost model and avoiding double-counting slippage.
    # Gross pnl/pnl_pct/pnl_usd are preserved; net is written to net_pnl_pct/fees_pct.
    gross_pnl_pct = closed.get("pnl_pct")
    if gross_pnl_pct is not None and not closed.get("close_incomplete"):
        try:
            trade_row = dict(closed.get("trade") or {})
            # Fall back to the funding captured pre-close by _execute_direct
            # (persisted in signal_data) when the caller didn't pass it — the
            # default fast-path close discards the execution result dict.
            if funding_usd is None:
                try:
                    funding_usd = parse_trade_signal_data(trade_row.get("signal_data")).get("close_funding_usd")
                except Exception:
                    funding_usd = None
            leverage = _coerce_positive_float(trade_row.get("leverage")) or 1.0
            _, fee_bps, _ = _resolve_trade_assumptions({})
            # pnl_pct is a leverage-inclusive fraction; fees scale with notional, i.e.
            # leverage * margin, applied on both entry and exit legs.
            fees_pct = 2.0 * (fee_bps / 10000.0) * leverage
            net_pnl_pct = float(gross_pnl_pct) - fees_pct
            # H6: fold realized funding (live only) into net. Express the funding
            # cost as a fraction of the position's margin so it sits on the same
            # leverage-inclusive scale as gross pnl_pct and fees_pct.
            funding_pct = None
            if funding_usd is not None:
                try:
                    entry_p = _coerce_positive_float(
                        trade_row.get("fill_entry_price")
                        or trade_row.get("entry_price")
                        or trade_row.get("signal_entry_price")
                    )
                    size_abs = abs(_coerce_positive_float(trade_row.get("size")) or 0.0)
                    margin = (entry_p * size_abs / leverage) if (entry_p and leverage) else 0.0
                    if margin > 0:
                        funding_pct = float(funding_usd) / margin
                        net_pnl_pct -= funding_pct
                except Exception as exc:
                    log.debug("Could not fold funding into net PnL for %s: %s", trade_id, exc)
            with get_db() as conn:
                conn.execute(
                    "UPDATE trades SET fees_pct = ?, net_pnl_pct = ? WHERE id = ?",
                    (round(fees_pct, 8), round(net_pnl_pct, 8), trade_id),
                )
            if funding_usd is not None:
                _update_trade_signal_data(
                    trade_id,
                    {
                        "funding_usd": round(float(funding_usd), 6),
                        "funding_pct": round(funding_pct, 8) if funding_pct is not None else None,
                    },
                )
        except Exception as exc:
            log.debug("Could not compute net PnL for trade %s: %s", trade_id, exc)

    # Queue post-mortem for learning cycle
    if closed.get("trade"):
        t = dict(closed["trade"])
        post_mortem = {
            "trade_id": trade_id,
            "strategy": t.get("strategy_id") or t.get("strategy"),
            "asset": t.get("asset"),
            "direction": t.get("direction"),
            "entry_price": closed.get("entry_price") or t.get("entry_price"),
            "exit_price": closed.get("exit_price") if closed.get("exit_price") is not None else exit_price,
            "pnl_pct": round(float(closed.get("pnl_pct")), 5) if closed.get("pnl_pct") is not None else round(pnl_pct, 5),
            "signal_data": closed.get("signal_data") or t.get("signal_data"),
            "closed_at": closed.get("closed_at") or get_now().isoformat(),
        }
        existing = kv_get("pending_post_mortems") or []
        existing.append(post_mortem)
        kv_set("pending_post_mortems", existing[-50:])
    return True


def _clean_signal_data(d: dict) -> dict:
    cleaned = {}
    for k, v in d.items():
        if hasattr(v, 'item'):
            cleaned[k] = v.item()
        else:
            cleaned[k] = v
    return cleaned

class CrossStrategyDuplicateSignal(Exception):
    """PORT-DEDUP-1: a DIFFERENT strategy already recorded the same paper
    (asset, direction) bet inside the dedup window, so this open would add a
    clone leg, not an independent position.

    The per-strategy unique-open index cannot catch this: it is keyed on the
    strategy, so N strategies emitting one signal all pass it and the book
    piles N copies of the same trade (2026-07-26..08-07 streak: 55 of 160
    paper trades were 2nd-or-later copies of an identical entry, 39% of the
    loss). Callers treat this like the IntegrityError duplicate guard — skip
    the open, keep the scan loop alive."""

    def __init__(
        self, asset: str, direction: str,
        blocking_trade_id: str, blocking_strategy: str, window_seconds: float,
    ):
        self.asset = asset
        self.direction = direction
        self.blocking_trade_id = blocking_trade_id
        self.blocking_strategy = blocking_strategy
        self.window_seconds = window_seconds
        super().__init__(
            f"cross-strategy duplicate signal: {blocking_strategy} already recorded "
            f"{blocking_trade_id} ({asset} {direction}) within the last "
            f"{int(window_seconds)}s — one signal, one position"
        )


def _open_trade_db(
    strat_id: str, asset: str, direction: str, entry: float,
    size: float, risk_pct: float, leverage: float, signal_data: dict,
    execution_type: str = "live",
    book: str | None = None,
    opened_at: str | None = None,
    cross_strategy_dedup: bool = True,
    *, _conn: sqlite3.Connection | None = None,
) -> str:
    """Record a new trade in SQLite. Returns trade ID.

    book is the direction sub-account label ("long"/"short"/"main") for live
    routing (Approach C). NULL for paper/simulation and legacy single-wallet
    live, which resolve to the master wallet.

    ``opened_at`` is the time the position actually OPENED (the kernel's entry-bar
    timestamp for kernel-managed paper trades). When omitted it falls back to now.
    ``created_at`` (the row's recording time) is set automatically by the column
    default, so the audit trail of WHEN-recorded is preserved separately.
    """
    if execution_type == "live":
        signal_data = dict(signal_data)
        _portfolio.note("trade", strat_id, asset, direction, signal_data)
    resolved_opened_at = (str(opened_at).replace(" ", "T") if opened_at else get_now().isoformat())
    # Regime at entry, persisted permanently. The kernel's entry-bar label (the
    # same causal classifier the backtest uses, on the trading timeframe) wins;
    # otherwise fall back to the cached live detector. peek_cached_regime never
    # fetches or writes — safe on this hot path. NULL = genuinely unknown.
    regime_label = normalize_regime_label(signal_data.get("kernel_regime")) if isinstance(signal_data, dict) else None
    if regime_label is None:
        cached_state = peek_cached_regime(asset)
        if cached_state is not None:
            regime_label = normalize_regime_label(cached_state.regime)
            if isinstance(signal_data, dict) and "regime_confidence" not in signal_data:
                signal_data["regime_confidence"] = round(float(cached_state.confidence), 3)
    with get_db() if _conn is None else nullcontext(_conn) as conn:
        # PORT-DEDUP-1: collapse cross-strategy clone signals at the choke point
        # every open path funnels through. Scoped to execution_type 'paper'
        # exactly: live pools already enforce one-net-position-per-asset in
        # can_open, and simulation/soak lanes are isolated sandboxes. Window is
        # measured against created_at (recording time) rather than opened_at —
        # kernel late hop-ins backdate opened_at to the historical entry bar,
        # which would defeat a "fired together" comparison. ANY status counts:
        # a clone that already stopped out inside the window is the same doomed
        # signal, not new information. Manual operator entries pass
        # cross_strategy_dedup=False — a human duplicating a bet on purpose is
        # not a race. Check-then-insert (not an index) because a time window
        # cannot be expressed as a UNIQUE constraint; the scanner's open paths
        # run sequentially in-process, which is the race the streak evidence
        # shows (clones landed seconds apart from one scan cycle).
        if (
            cross_strategy_dedup
            and execution_type == "paper"
            and _scanner_bool_setting("paper_cross_strategy_dedup_enabled", True)
        ):
            _dedup_window_s = _scanner_float_setting(
                "paper_cross_strategy_dedup_window_seconds", 900.0
            )
            if _dedup_window_s > 0:
                _dup_row = conn.execute(
                    """SELECT id, COALESCE(NULLIF(strategy_id, ''), strategy) AS sid
                    FROM trades
                    WHERE execution_type = 'paper' AND asset = ? AND direction = ?
                      AND COALESCE(NULLIF(strategy_id, ''), strategy) <> ?
                      AND (julianday('now') - julianday(COALESCE(NULLIF(created_at, ''), opened_at)))
                          * 86400.0 <= ?
                    ORDER BY id DESC LIMIT 1""",
                    (asset, direction, strat_id, float(_dedup_window_s)),
                ).fetchone()
                if _dup_row is not None:
                    raise CrossStrategyDuplicateSignal(
                        asset, direction, str(_dup_row["id"]), str(_dup_row["sid"]),
                        float(_dedup_window_s),
                    )
        if execution_type == "live" and signal_data.get("validation_result_id"):
            proof = conn.execute(
                """SELECT id FROM strategy_events WHERE strategy_id=? AND to_state='live_graduated'
                   AND from_state<>to_state ORDER BY id DESC LIMIT 1""", (strat_id,),
            ).fetchone()
            signal_data["admission_event_id"] = proof[0] if proof else None
        # The "E" counter can fall behind the real trade ids when a row is inserted
        # out-of-band (e.g. exchange-recovery) without bumping container_counters.
        # When that happens next_container_id() hands back an ALREADY-USED id, the
        # INSERT fails on the PRIMARY KEY, and the caller mis-reports it as a
        # "duplicate open prevented" — silently blocking EVERY open across the bot.
        # A SQLite IntegrityError doesn't abort the surrounding transaction, so we
        # retry: next_container_id() advances the counter on each call, skipping
        # used ids until a free one lands. Only the unique-open partial index (a
        # genuine duplicate OPEN for this strategy/asset/direction) propagates.
        last_exc: sqlite3.IntegrityError | None = None
        for _attempt in range(64):
            trade_id = next_container_id(conn, "E")
            try:
                conn.execute(
                    """INSERT INTO trades
                    (id, strategy, strategy_id, asset, direction, entry_price, signal_entry_price, size, risk_pct, leverage, status, execution_type, book, regime, signal_data, opened_at, timeframe)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?)""",
                    (
                        trade_id, strat_id, strat_id, asset, direction, entry, entry, size,
                        risk_pct, leverage, execution_type, book, regime_label,
                        json.dumps(_clean_signal_data(signal_data)), resolved_opened_at,
                        signal_data.get("validation_timeframe"),
                    ),
                )
                if execution_type == "live":
                    _portfolio.note("submitted", strat_id, asset, direction, trade_id)
                return trade_id
            except sqlite3.IntegrityError as exc:
                if "idx_trades_unique_open" in str(exc):
                    raise  # genuine duplicate OPEN — caller blocks the reopen
                last_exc = exc
                continue
        raise RuntimeError(
            f"could not allocate a free trade id for {strat_id} {asset} after 64 attempts: {last_exc}"
        )


def manage_positions(
    strat_id: str,
    strat: dict,
    signal: dict,
    account_equity: float | None = None,
    diagnostics: dict | None = None,
) -> list[str]:
    """Check open positions for exit signals, open new ones on entry signals.

    All trades are recorded in SQLite and executed directly on HyperLiquid.
    Paper mode uses testnet (fake money). Live mode will use mainnet (future).
    """
    from forven.config import get_execution_mode

    p = strat["params"]
    open_trades = _get_open_trades(strat_id)
    remaining_open_trades = list(open_trades)
    actions = []
    direction = str(signal.get("direction") or "long").strip().lower() or "long"
    family_type = str(strat.get("family_type") or resolve_strategy_family(strat.get("type"))).strip().lower()
    runtime_type = str(strat.get("runtime_type") or strat.get("type") or "").strip()
    signal_block_reason = str(signal.get("block_reason") or "").strip()
    strategy_diag = {
        "strategy_id": strat_id,
        "runtime_source": str(signal.get("runtime_source") or strat.get("runtime_source") or "legacy_checker"),
        "runtime_type": runtime_type,
        "family_type": family_type,
        "bar_time": _extract_signal_marker(signal),
        "direction": direction,
        "entry_signal": bool(signal.get("entry_signal")),
        "exit_signal": bool(signal.get("exit_signal")),
        "canonical_params": dict(p),
        "param_alias_resolutions": dict(signal.get("param_alias_resolutions") or strat.get("param_alias_resolutions") or {}),
        "param_unknown_params": list(signal.get("param_unknown_params") or strat.get("param_unknown_params") or []),
        "param_unsupported_rule_blobs": list(signal.get("param_unsupported_rule_blobs") or strat.get("param_unsupported_rule_blobs") or []),
        "execution_decision": "blocked" if signal_block_reason else "no_action",
        "blocked_reason": signal_block_reason or str(strat.get("blocked_reason") or "") or None,
        "last_runtime_error": None,
    }
    direction_label = direction.upper()
    mode = get_execution_mode()
    mode_label = mode.upper()
    forced_test_signal = bool(signal.get("forced_test_signal"))
    paper_test_local_execution = forced_test_signal or _paper_test_local_execution_for(strat)
    paper_test_bypass_gates = paper_test_local_execution and _paper_test_bypass_gates_enabled()
    stop_loss_pct = _coerce_positive_float(p.get("stop_loss_pct"))
    take_profit_pct = _coerce_positive_float(p.get("take_profit_pct"))
    min_risk_reward_ratio, risk_fee_bps, risk_slippage_bps = _resolve_trade_assumptions(p)
    if account_equity is None or account_equity <= 0:
        account_equity = _get_account_equity()

    def _local_close(trade: dict) -> bool:
        lane = _recorded_row_execution_lane(trade)
        return lane == "paper" or (paper_test_local_execution and lane is None)

    def _close_via_execution(
        trade: dict, exit_price: float, pnl_pct: float, close_reason: str | None = None,
    ) -> bool | dict | str | None:
        # LANE-1: a paper-typed row must NEVER receive a real exchange close, even when
        # the STRATEGY is live-stage (a promotion with an open paper position) — the
        # order would reject on a flat wallet or reduce an unrelated real position.
        if _local_close(trade):
            # Simulate fill recording for paper trades
            _update_trade_fill(
                trade_id=str(trade["id"]),
                fill_price=exit_price,
                fill_kind="exit",
                signal_price=exit_price,
            )
            return True
        try:
            result = _execute_direct(
                action="close",
                trade_id=trade["id"],
                strat_id=strat_id,
                asset=trade["asset"],
                direction=trade.get("direction", "long"),
                size=trade.get("size", 0),
                price=exit_price,
                close_reason=close_reason,
            )
            if isinstance(result, dict):
                state = str(result.get("_close_reconcile_state") or "").strip().lower()
                if state == "pending":
                    return "pending"
                if state == "partial":
                    return "partial"
                if result.get("maker_close_client_id"):
                    return result
            return True
        except Exception as e:
            if _close_refused_position_gone(e):
                _hold_close_for_reconcile(strat_id, trade["id"], trade["asset"], e)
                return "pending"
            log.error("Direct close failed for %s %s: %s", strat_id, trade["asset"], e)
            _report_execution_failure(
                strategy_id=strat_id,
                action="close",
                trade_id=trade.get("id"),
                reason=str(e),
            )
            return None

    def _open_via_execution(
        trade_id: str,
        trade_asset: str,
        price: float,
        size: float,
        stop_loss: float | None,
        take_profit: float | None,
    ) -> tuple[tuple[float, float] | None, str | None]:
        if paper_test_local_execution:
            # Record the simulated fill for paper trades. Must use fill_kind="entry"
            # (the kind _update_trade_fill actually handles); "open" hit the silent
            # else-return, so paper trades never got fill_entry_price set and the
            # read endpoint auto-closed them as "stale unfilled" after 180s — paper
            # trading never actually measured strategy behaviour.
            _update_trade_fill(
                trade_id=trade_id,
                fill_price=price,
                fill_kind="entry",
                signal_price=price,
            )
            return (price, size), None
        try:
            result = _execute_direct(
                action="open",
                trade_id=trade_id,
                strat_id=strat_id,
                asset=trade_asset,
                direction=direction,
                size=size,
                price=price,
                stop_loss=stop_loss,
                take_profit=take_profit,
                leverage=p.get("leverage", 1.0),
                **({"testnet_only": True} if execution_type in ("paper", "paper_challenger") else {}),
            )
        except Exception as exc:
            if execution_type == "live" and not isinstance(exc, LiveOpenRefused):
                reason = f"Entry response unavailable ({type(exc).__name__}). Wait for reconciliation."
                return confirm_live_entry(trade_id, error=reason), reason
            _report_execution_failure(
                strategy_id=strat_id, action="open", trade_id=trade_id, reason=str(exc),
            )
            if execution_type == "live":
                raise
            return None, str(exc)
        if execution_type == "live":
            receipt = confirm_live_entry(trade_id)
            return receipt, None if receipt else "Entry fill unconfirmed. Wait for reconciliation."
        if isinstance(result, dict) and result.get("fill_persistence_failed"):
            return None, _CONFIRMED_FILL_PERSISTENCE_ERROR
        return (price, size), None

    # Check exits
    for trade in open_trades:
        trade_signal_data = parse_trade_signal_data(trade.get("signal_data"))
        if trade_signal_data.get("manual_pause"):
            # Full detach: the operator paused auto-management for this position, so
            # the scanner must not exit it, re-apply SL/TP, or otherwise touch it.
            strategy_diag["execution_decision"] = "manual_paused"
            actions.append(f"PAUSED {trade['asset']} — manual auto-management off")
            continue
        manual_owned = str(trade_signal_data.get("source") or "").strip().lower() == "manual"

        if _trade_pending_close_reconcile(trade) or _close_held_for_reconcile(trade):
            strategy_diag["execution_decision"] = "close_pending_reconcile"
            actions.append(f"PENDING close {trade['asset']} reconcile")
            continue

        if (paper_test_local_execution and _recorded_row_execution_lane(trade) == "live"
                and (forced_test_signal or mode != "live")):
            # Never simulate a wallet exit, or act on synthetic test signals.
            # Genuine exits for an authorized live position remain available.
            strategy_diag["execution_decision"] = "manage_existing_only"
            strategy_diag["blocked_reason"] = "Real position held. Use the live desk to reconcile or close it."
            actions.append(f"HELD {trade['asset']} — real position during paper simulation")
            continue

        exit_price = signal.get("price")
        if exit_price in (None, 0):
            continue
        exit_price = float(exit_price)

        entry_price = (
            trade.get("fill_entry_price")
            or trade.get("entry_price")
            or trade.get("signal_entry_price")
            or exit_price
        )
        trade_direction = str(trade.get("direction") or "long").strip().lower()
        trade_leverage = float(trade.get("leverage") or p.get("leverage") or 1.0)
        signed = 1.0 if trade_direction != "short" else -1.0
        reversal_requested = bool(signal.get("entry_signal")) and trade_direction != direction

        # Honor the strategy's VECTORIZED exit for the side we actually hold. Many custom
        # strategies put their real exit logic (ATR trailing stop, EMA/trend flips) ONLY in
        # generate_signals and hardcode the scalar Signal.exit_signal to False. Without this
        # the legacy engine would never close them on strategy logic, leaving a live position
        # to ride until a resting stop or the kill switch (the backtest/kernel exits cleanly,
        # so live diverged from the test). The kernel path already executes off these signals.
        strategy_exit = bool(signal.get("exit_signal"))
        _dir_sig = signal.get("directional_signals")
        if isinstance(_dir_sig, dict):
            _side_exit_key = "short_exit" if trade_direction == "short" else "long_exit"
            if bool(_dir_sig.get(_side_exit_key)):
                strategy_exit = True

        risk_reason = _risk_exit_reason(
            current_price=exit_price,
            entry_price=float(entry_price),
            direction=trade_direction,
            stop_loss_pct=stop_loss_pct,
            take_profit_pct=take_profit_pct,
        )

        # Operator-set absolute SL/TP (manual-control endpoints) supplement — and for
        # manually-owned positions, solely govern — the strategy's pct-based exits.
        manual_exit_reason = _manual_price_exit_reason(exit_price, trade_direction, trade_signal_data)
        if manual_exit_reason and risk_reason is None:
            risk_reason = manual_exit_reason

        if manual_owned:
            # The operator owns this position (manually opened or taken over): only an
            # absolute SL/TP breach may close it — never the strategy's own exit or
            # reversal signal. (manual_pause, handled above, detaches it entirely.)
            if manual_exit_reason is None:
                continue
            reversal_requested = False
            risk_reason = manual_exit_reason
        elif not strategy_exit and risk_reason is None and not reversal_requested:
            continue

        pnl_pct = ((exit_price - entry_price) / entry_price) * signed * trade_leverage
        trade_risk_pct = (
            _coerce_positive_float(trade.get("risk_pct"))
            or _coerce_positive_float(p.get("risk_pct"))
            or 0.01
        )
        pnl_usd = account_equity * trade_risk_pct * abs(pnl_pct)
        exit_reason = (
            "reversal"
            if reversal_requested and not strategy_exit
            else ("signal" if strategy_exit else risk_reason or "signal")
        )

        close_result = _close_via_execution(trade, exit_price, pnl_pct, exit_reason)
        if close_result == "pending":
            strategy_diag["execution_decision"] = "close_pending_reconcile"
            actions.append(f"PENDING close {trade['asset']} {exit_reason}")
            continue
        if close_result == "partial":
            # H3: residual stays OPEN and protected (size already shrunk on the
            # trade row); do NOT mark closed or retire the stop — retry next scan.
            strategy_diag["execution_decision"] = "partial_close"
            actions.append(f"PARTIAL close {trade['asset']} — residual kept open + protected")
            continue
        if close_result is None:
            log.warning("[%s] CLOSE execution failed; leaving local trade open %s", strat_id, trade["id"])
            strategy_diag["execution_decision"] = "close_failed"
            strategy_diag["last_runtime_error"] = "close execution failed"
            actions.append(f"FAILED close {trade['asset']} — execution error")
            continue

        try:
            persisted = _close_trade_db(
                trade["id"], exit_price, pnl_pct, pnl_usd, close_reason=exit_reason,
                **({"expected_close_client_id": close_result["maker_close_client_id"]}
                   if isinstance(close_result, dict) else {}),
            )
            if persisted is False:
                strategy_diag["execution_decision"] = "close_pending_reconcile"
                actions.append(f"PENDING close {trade['asset']} {exit_reason}")
                continue
            retired_orders = []
            if not _local_close(trade):
                retired_orders = _retire_confirmed_protection(trade, close_result)
            if retired_orders:
                _update_trade_signal_data(
                    str(trade["id"]),
                    {
                        "closed_reduce_only_order_ids": [
                            item.get("oid") for item in retired_orders if item.get("oid")
                        ],
                        "closed_reduce_only_orders_retired_at": get_now().isoformat(),
                    },
                )
            release(str(trade["id"]))
            _remember_closed_signal_marker(strat_id, signal)
            _remember_asset_closed_signal_marker(strat.get("asset"), signal)
        except Exception as e:
            log.error("[%s] CLOSE persistence failed for %s: %s", strat_id, trade["id"], e)
            _report_execution_failure(
                strategy_id=strat_id,
                action="close_persist",
                trade_id=trade.get("id"),
                reason=str(e),
            )
            actions.append(f"FAILED close {trade['asset']} — local state error")
            strategy_diag["execution_decision"] = "close_persist_failed"
            strategy_diag["last_runtime_error"] = str(e)
            continue

        strategy_diag["execution_decision"] = "closed"
        remaining_open_trades = [
            existing for existing in remaining_open_trades if str(existing.get("id") or "") != str(trade.get("id") or "")
        ]
        result = "WIN" if pnl_pct > 0 else "LOSS"
        log.info("[%s] %s CLOSED %s @ $%.2f | PnL: %+.1f%% | reason=%s [%s]",
                 strat_id, result, trade["asset"], exit_price, pnl_pct * 100, exit_reason, mode_label)
        log_activity("trade", "scanner",
                     f"CLOSED {strat_id} {trade['asset']} @ ${exit_price:,.2f} PnL={pnl_pct:+.2%} reason={exit_reason} [{mode_label}]")
        actions.append(f"CLOSED {trade['asset']} {exit_reason} PnL={pnl_pct:+.1%}")

        # Compact notification; detailed trade state lives in the app. A live close
        # is announced by close_trade_record (every close path reaches it).
        try:
            from forven.notifications import emit_notification
            from forven.sim.clock import is_sim_active
            sim_tag = "[SIMULATION] " if is_sim_active() else ""
            if mode_label.upper() == "PAPER":
                emit_notification(
                    "trade_closed",
                    source="scanner",
                    title=f"{sim_tag}{mode_label} trade closed — {strat_id}",
                    summary=f"{trade_direction.upper()} {trade['asset']} | {exit_reason} | {pnl_pct:+.2%} ({result})",
                    body=(
                        f"{trade_direction.upper()} {trade['asset']}\n"
                        f"Reason: {exit_reason}\n"
                        f"Entry: ${entry_price:,.2f} -> Exit: ${exit_price:,.2f}\n"
                        f"PnL: {pnl_pct:+.2%} ({result})"
                    ),
                    metadata={
                        "trade_id": trade.get("id"),
                        "strategy_id": strat_id,
                        "asset": trade.get("asset"),
                        "side": trade_direction.upper(),
                        "price": f"${exit_price:,.2f}",
                        "execution_type": "paper" if mode_label.upper() == "PAPER" else "live",
                        "pnl_line": f"PnL: {pnl_pct:+.2%} ({result})",
                    },
                )
        except Exception:
            pass

    same_side_open_trades = [
        trade
        for trade in remaining_open_trades
        if str(trade.get("direction") or "long").strip().lower() == direction
    ]
    opposite_open_trades = [
        trade
        for trade in remaining_open_trades
        if str(trade.get("direction") or "long").strip().lower() != direction
    ]

    if signal.get("entry_signal"):
        _portfolio.note("candidate", strat_id, strat, strat.get("asset"), direction,
                        strategy_diag.get("bar_time"), signal, signal.get("price"), None, p.get("leverage"), "legacy")
    # Open new position (max 1 open per direction; reversals must close the opposite side first)
    if signal.get("entry_signal") and not same_side_open_trades and not opposite_open_trades:
        entry_fingerprint = _build_entry_signal_fingerprint(signal)
        if _has_seen_entry_signal(strat_id, entry_fingerprint):
            log.info(
                "[%s] SKIPPED duplicate entry signal for %s (fingerprint=%s)",
                strat_id,
                strat["asset"],
                entry_fingerprint,
            )
            strategy_diag["execution_decision"] = "duplicate_signal"
            strategy_diag["blocked_reason"] = f"duplicate entry signal {entry_fingerprint}"
            if diagnostics is not None:
                diagnostics[strat_id] = strategy_diag
            return actions
        if _is_same_bar_reentry_locked(strat_id, signal):
            log.info("[%s] SKIPPED same-bar re-entry lock for %s", strat_id, strat["asset"])
            strategy_diag["execution_decision"] = "same_bar_lock"
            strategy_diag["blocked_reason"] = "strategy closed on this bar"
            if diagnostics is not None:
                diagnostics[strat_id] = strategy_diag
            return actions
        if _asset_same_bar_reentry_lock_enabled() and _is_asset_same_bar_reentry_locked(strat.get("asset"), signal):
            log.info("[%s] SKIPPED asset-level same-bar re-entry lock for %s", strat_id, strat["asset"])
            strategy_diag["execution_decision"] = "asset_same_bar_lock"
            strategy_diag["blocked_reason"] = "asset closed on this bar"
            if diagnostics is not None:
                diagnostics[strat_id] = strategy_diag
            return actions

        price = signal["price"]

        if strat.get("execution_identity_error"):
            strategy_diag.update(execution_decision="blocked", blocked_reason=strat["execution_identity_error"])
            if diagnostics is not None:
                diagnostics[strat_id] = strategy_diag
            return actions

        # Pipeline stage gate — only strategies that have passed through the
        # pipeline (at minimum paper stage) are allowed to open trades.
        _EXECUTION_ELIGIBLE_STAGES = {"paper", "paper_trading", "live_graduated", "deployed"}
        raw_stage = _normalize_strategy_stage(strat.get("stage") or strat.get("status") or "")
        if raw_stage not in _EXECUTION_ELIGIBLE_STAGES and not paper_test_bypass_gates:
            log.info("[%s] BLOCKED — strategy stage '%s' is not execution-eligible (need %s)",
                     strat_id, raw_stage or "unknown", "/".join(sorted(_EXECUTION_ELIGIBLE_STAGES)))
            strategy_diag["execution_decision"] = "blocked"
            strategy_diag["blocked_reason"] = f"stage '{raw_stage or 'unknown'}' is not execution-eligible"
            if diagnostics is not None:
                diagnostics[strat_id] = strategy_diag
            return actions

        # Resolve the execution scope BEFORE the risk gate so can_open() can
        # scope concurrency/exposure correctly: paper/simulation sessions are
        # isolated per-strategy sandboxes; live pools against the shared wallet.
        strat_stage = _normalize_strategy_stage(
            strat.get("stage") or strat.get("status") or "quick_screen",
            fallback="quick_screen",
        )
        if strat_stage == "deployed":
            strat_stage = "live_graduated"
        execution_type = "paper_challenger" if strat_stage == "paper" else "live"

        # Simulation mode override
        from forven.sim.clock import is_sim_active
        if is_sim_active():
            execution_type = "simulation"

        # Approach C: LIVE orders route to a direction sub-account ("book").
        # In long-only mode (no short sub-account configured yet) a short OPEN
        # is skipped with a surfaced warning rather than colliding with the
        # long book's net position. Paper/simulation are local sandboxes and
        # are never routed (open_book stays None -> stored book NULL).
        open_book = None
        # Size off the strategy's OWN portfolio: paper/sim → its isolated sandbox
        # balance ($10k + realized PnL); live → the (book/wallet) account equity.
        # The live book override below may further refine the live value.
        if execution_type in ("paper", "paper_challenger", "simulation"):
            sizing_equity = _get_paper_strategy_equity(strat_id)
        elif paper_test_local_execution:
            # Local test fills must never enter the live evidence or wallet ledger.
            execution_type = "paper_challenger"
            sizing_equity = account_equity
        else:
            # GENUINE LIVE order: size off REAL account equity only. If the
            # daemon/exchange equity snapshot is unavailable, FAIL CLOSED (skip the
            # open) — never size a real-money order off the _ACCOUNT_FALLBACK
            # constant. A funded book read below may refine this to the routed
            # sub-account's balance.
            # SLICE-1: the strategy's equal share of the account, not the whole
            # balance — see risk.py's SLICE-1 note for why full-equity sizing made
            # every live open unfillable. Same fail-closed contract as before.
            sizing_equity, _slice_meta = _live_sizing_slice()
            if sizing_equity is None or sizing_equity <= 0:
                msg = (
                    f"live capital slice unavailable ({_slice_meta.get('reason') or 'unknown'}) — "
                    f"skipping live {strat['asset']} to avoid sizing off a fabricated fallback"
                )
                log.warning("[%s] BLOCKED %s — %s", strat_id, strat["asset"], msg)
                try:
                    log_activity("warning", "scanner", f"LIVE-EQUITY: {strat['asset']} ({strat_id}) — {msg}")
                except Exception:
                    pass
                strategy_diag["execution_decision"] = "blocked"
                strategy_diag["blocked_reason"] = msg
                actions.append(f"BLOCKED {strat['asset']} — {msg}")
                if diagnostics is not None:
                    diagnostics[strat_id] = strategy_diag
                return actions
        live_books_on = False
        if execution_type == "live":
            from forven.exchange import books
            live_books_on = books.books_enabled()
        if live_books_on:
            open_book, book_skip_reason = books.resolve_open_book(direction)
            if open_book is not None:
                _book_addr = books.book_address(open_book)
                if _book_addr:
                    # The routed sub-account's read is mandatory (fail closed —
                    # never silently size off the possibly near-empty master
                    # wallet), but the sizing base is the COMBINED book pool:
                    # see _book_sizing_equity (SLICE-BASE-1) for why per-book
                    # division halved every slice.
                    _book_eq = _book_sizing_equity(open_book)
                    if _book_eq and _book_eq > 0:
                        sizing_equity, _ = _live_sizing_slice(_book_eq)
                    else:
                        msg = (
                            f"could not read {open_book}-book sub-account balance — "
                            f"skipping {strat['asset']} to avoid mis-sizing off the master wallet"
                        )
                        log.warning("[%s] BLOCKED %s — %s", strat_id, strat["asset"], msg)
                        try:
                            log_activity("warning", "scanner", f"BOOK-EQUITY: {strat['asset']} ({strat_id}) — {msg}")
                        except Exception:
                            pass
                        strategy_diag["execution_decision"] = "blocked"
                        strategy_diag["blocked_reason"] = msg
                        actions.append(f"BLOCKED {strat['asset']} — {msg}")
                        if diagnostics is not None:
                            diagnostics[strat_id] = strategy_diag
                        return actions
                # else: long book points at the master wallet -> use shared equity.
            if open_book is None:
                log.warning("[%s] LONG-ONLY: skipping %s short — %s", strat_id, strat["asset"], book_skip_reason)
                try:
                    log_activity(
                        "trade", "scanner",
                        f"LONG-ONLY: skipped {strat['asset']} short ({strat_id}) — short book not configured",
                    )
                except Exception:
                    pass
                _notify_long_only_mode(strat["asset"])
                strategy_diag["execution_decision"] = "blocked"
                strategy_diag["blocked_reason"] = book_skip_reason
                actions.append(f"SKIPPED {strat['asset']} short — long-only (no short book)")
                if diagnostics is not None:
                    diagnostics[strat_id] = strategy_diag
                return actions

            # M7: don't open into a book whose aggressive IOC entry could
            # self-trade against the OPPOSITE book's resting position/order on
            # the same coin (only possible once a separate short sub-account
            # exists; long-only can't form a cross). Defer until it clears.
            if open_book is not None and books.short_book_available():
                _cross, _cross_reason = _opposite_book_would_cross(strat["asset"], open_book)
                if _cross:
                    log.warning("[%s] DEFERRED %s — %s", strat_id, strat["asset"], _cross_reason)
                    try:
                        log_activity("warning", "scanner", f"CROSS-BOOK: {strat['asset']} ({strat_id}) — {_cross_reason}")
                    except Exception:
                        pass
                    strategy_diag["execution_decision"] = "deferred"
                    strategy_diag["blocked_reason"] = _cross_reason
                    actions.append(f"SKIPPED {strat['asset']} — {_cross_reason}")
                    if diagnostics is not None:
                        diagnostics[strat_id] = strategy_diag
                    return actions

        # Portfolio risk gate
        risk_pct = p.get("risk_pct")
        if risk_pct is None:
            # Fallback to 1% if missing
            risk_pct = 0.01

        if paper_test_bypass_gates:
            allowed = True
            alloc_risk = min(max(float(risk_pct or 0.01), 0.0005), 0.02)
            reason = "paper test mode bypass"
        else:
            # Gates only (kill-switch / daily-loss / margin / one-per-asset /
            # cooldown), NOT a size cap: the position is sized authoritatively by
            # mirroring the backtest's execution profile below, so the per-trade
            # and portfolio-budget caps must not clamp it (exact-parity sizing).
            allowed, alloc_risk, reason = can_open(
                asset=strat["asset"],
                direction=direction,
                strategy=strat_id,
                risk_pct=risk_pct,
                execution_type=execution_type,
                book=open_book,
                enforce_risk_caps=False,
            )
        if not allowed:
            log.info("[%s] BLOCKED by portfolio risk: %s", strat_id, reason)
            strategy_diag["execution_decision"] = "blocked"
            strategy_diag["blocked_reason"] = str(reason)
            actions.append(f"BLOCKED {strat['asset']} — {reason}")
        else:
            if alloc_risk < risk_pct:
                log.info("[%s] Size reduced: %.1f%% -> %.1f%% | %s",
                         strat_id, risk_pct * 100, alloc_risk * 100, reason)
            signal_data = {k: v for k, v in signal.items() if k not in ("entry_signal", "exit_signal")}
            if forced_test_signal or strat.get("paper_test_simulation") or paper_test_bypass_gates:
                signal_data["paper_test_simulation"] = True
            signal_data["runtime_diagnostics"] = {
                "runtime_source": strategy_diag["runtime_source"],
                "runtime_type": strategy_diag["runtime_type"],
                "family_type": strategy_diag["family_type"],
                "canonical_params": strategy_diag["canonical_params"],
                "bar_time": strategy_diag["bar_time"],
                "direction": strategy_diag["direction"],
                "param_alias_resolutions": strategy_diag["param_alias_resolutions"],
                "param_unknown_params": strategy_diag["param_unknown_params"],
                "param_unsupported_rule_blobs": strategy_diag["param_unsupported_rule_blobs"],
            }
            if stop_loss_pct is not None:
                signal_data["stop_loss_pct"] = stop_loss_pct
            if take_profit_pct is not None:
                signal_data["take_profit_pct"] = take_profit_pct

            # Execute order directly on exchange (mocked in simulation)
            stop_loss = None
            stop_source = None
            for candidate_key, candidate_source in (
                ("stop_loss", "signal_stop_loss"),
                ("stop_loss_price", "signal_stop_loss_price"),
            ):
                stop_loss = _coerce_positive_float(signal_data.get(candidate_key))
                if stop_loss is not None:
                    stop_source = candidate_source
                    break
            if stop_loss is None:
                for candidate_key, candidate_source in (
                    ("stop_loss", "strategy_stop_loss"),
                    ("stop_loss_price", "strategy_stop_loss_price"),
                ):
                    stop_loss = _coerce_positive_float(p.get(candidate_key))
                    if stop_loss is not None:
                        stop_source = candidate_source
                        break
            if stop_loss is None and price and stop_loss_pct is not None:
                stop_loss = _resolve_exit_price_from_pct(
                    entry_price=float(price),
                    direction=direction,
                    pct=stop_loss_pct,
                    is_stop=True,
                )
                if stop_loss is not None:
                    stop_source = "strategy_stop_loss_pct"

            take_profit = None
            take_profit_source = None
            for candidate_key, candidate_source in (
                ("take_profit", "signal_take_profit"),
                ("take_profit_price", "signal_take_profit_price"),
            ):
                take_profit = _coerce_positive_float(signal_data.get(candidate_key))
                if take_profit is not None:
                    take_profit_source = candidate_source
                    break
            if take_profit is None:
                for candidate_key, candidate_source in (
                    ("take_profit", "strategy_take_profit"),
                    ("take_profit_price", "strategy_take_profit_price"),
                ):
                    take_profit = _coerce_positive_float(p.get(candidate_key))
                    if take_profit is not None:
                        take_profit_source = candidate_source
                        break
            if take_profit is None and price and take_profit_pct is not None:
                take_profit = _resolve_exit_price_from_pct(
                    entry_price=float(price),
                    direction=direction,
                    pct=take_profit_pct,
                    is_stop=False,
                )
                if take_profit is not None:
                    take_profit_source = "strategy_take_profit_pct"

            # ATR may be top-level (legacy checkers) or nested in indicators (registry strategies)
            atr_raw = signal.get("atr_14")
            if atr_raw in (None, 0):
                atr_raw = signal.get("atr")
            if atr_raw in (None, 0):
                indicators = signal.get("indicators") or {}
                atr_raw = indicators.get("atr_14") or indicators.get("atr")
            atr_14 = _coerce_positive_float(atr_raw)

            # Position sizing: use the strategy's own risk parameters.
            # The strategy's stop_loss (if set) determines the risk distance.
            # If no strategy stop, use ATR-based sizing for the position.
            strat_timeframe = str(strat.get("timeframe") or p.get("timeframe") or "1h").strip().lower() or "1h"
            # ── Sizing: MIRROR the backtest ──────────────────────────────────
            # Read the strategy's execution profile (the SAME one the backtest
            # sizes from) and size identically via the shared sizing module, off
            # the strategy's PORTFOLIO equity (sizing_equity — paper sandbox
            # capital / live wallet, resolved above). When the strategy carries no
            # profile, default to 1% risk of the portfolio. This is what makes
            # paper/live execution match the backtest and ends the piddly,
            # mis-sized positions.
            strategy_risk_pct = float(p.get("risk_pct", alloc_risk))
            _controls = _sizing.normalize_execution_controls(_sizing.extract_execution_profile(p))
            if _controls is None:
                _controls = _sizing.default_controls()
            _profile_initial_capital = (
                _coerce_positive_float((p.get("execution_profile") or {}).get("initial_capital"))
                or _PAPER_SANDBOX_INITIAL_CAPITAL
            )
            from forven.strategies.backtest import resolve_leverage as _resolve_leverage
            _leverage = _resolve_leverage(p)
            # SIZING stop distance = EXACTLY what the kernel/backtest feed to
            # size_fraction (None for a fraction profile with no stop). Passing an
            # invented stop here would make fraction-mode size_fraction =
            # risk_per_trade/(stop·lev) instead of the flat risk_per_trade the backtest
            # deploys — a ~33x oversize. So sizing reads the None-aware value …
            _sizing_stop_dist = _sizing.entry_stop_dist_pct(_controls, entry_price=float(price), atr_value=atr_14)
            # … and the PROTECTIVE exchange stop falls back to a signal/ATR/3% distance
            # independently (it never feeds sizing).
            _stop_dist_pct = _sizing_stop_dist
            if _stop_dist_pct is None:
                if stop_loss is not None and price:
                    _stop_dist_pct = abs(float(price) - float(stop_loss)) / float(price)
                elif atr_14 and price:
                    _stop_dist_pct = (float(atr_14) * 1.5) / float(price)
                else:
                    _stop_dist_pct = 0.03
            _closed_gross = (
                _recent_strategy_returns(strat_id) if _controls.get("sizing_mode") == "kelly" else None
            )
            # FIXED-DOLLAR-1: pass the strategy's RUNNING equity so `fixed` sizing
            # means what the shared module documents — a fixed DOLLAR notional
            # (fixed_size / equity_at_entry), the same thing the kernel walk and the
            # backtest deploy. Omitting current_equity divided fixed_size by the
            # profile's static initial_capital (defaulting to the $10k paper sandbox
            # base), which made `fixed` a fixed FRACTION of that sandbox scaled by
            # the real wallet — a live account at $50k deployed 5x the configured
            # dollar amount while sizing_meta still reported method "fixed". This is
            # a deliberate behaviour change (see tests/test_harden_money_path.py):
            # it restores backtest parity, and on the live path the resulting order
            # is still bounded by LIVE-CLAMP-1 + the portfolio budget + the go-live
            # ceiling. Risk-based modes (fraction/atr/kelly/full) ignore the argument.
            _size_fraction = _sizing.size_fraction(
                _controls, _sizing_stop_dist, leverage=_leverage,
                initial_capital=_profile_initial_capital, closed_gross=_closed_gross,
                current_equity=float(sizing_equity),
            )
            _full_size = _sizing.position_units(
                equity=float(sizing_equity), size_fraction=_size_fraction,
                leverage=_leverage, entry_price=float(price),
            )
            size = round(_full_size, 6)
            _probation_meta_legacy = None
            if execution_type == "live":
                from forven import probation as _probation

                _probation_block, _p_scale, _probation_meta_legacy = _probation.entry_permission(strat_id)
                if _probation_block:
                    actions.append(f"SKIPPED {strat['asset']} live — {_probation_block}")
                    return actions
                size = stage_ceiling(_full_size, _p_scale)
            # SLICE-1: same optional tighter cap as the kernel path — clamp to the
            # go-live ceiling rather than refusing, and re-derive the fraction from
            # what was actually placed so the recorded risk basis stays honest.
            _ceiling_clamp_legacy = None
            if execution_type == "live":
                from forven.exchange.risk import apply_go_live_ceiling as _apply_ceiling_legacy

                from forven import shared_pool as _shared_live
                if not _shared_live.pool_active():
                    size, _ceiling_clamp_legacy = _apply_ceiling_legacy(strat_id, size, float(price))
                if _ceiling_clamp_legacy and float(sizing_equity) > 0 and _leverage > 0:
                    _size_fraction = max(
                        0.0, min(1.0, (size * float(price)) / (float(sizing_equity) * float(_leverage)))
                    )
                    log.info(
                        "[%s] SLICE-1: %s clamped to the $%.0f go-live ceiling (legacy path)",
                        strat_id, strat["asset"], _ceiling_clamp_legacy["ceiling_usd"],
                    )
                size, _size_reason = _strict_live_size(
                    strat["asset"], size, _full_size, float(price), probation=_probation_meta_legacy,
                    sid=strat_id, side=direction, stop=stop_loss, target=take_profit,
                )
                if size is None:
                    if _probation_meta_legacy is not None:
                        _probation.record_skip(strat_id, strat["asset"], str(_size_reason))
                    strategy_diag.update(execution_decision="skipped", blocked_reason=_size_reason)
                    if diagnostics is not None:
                        diagnostics[strat_id] = strategy_diag
                    actions.append(f"SKIPPED {strat['asset']} live — {_size_reason}")
                    return actions
                _size_fraction = size * float(price) / (float(sizing_equity) * float(_leverage))
            # Effective per-trade risk recorded for the position/risk widgets:
            # risk_per_trade for the risk-based modes, else the deployed fraction.
            if _controls.get("sizing_mode") in ("fraction", "atr"):
                alloc_risk = float(_controls.get("risk_per_trade") or strategy_risk_pct)
            else:
                alloc_risk = min(float(_size_fraction), 1.0)
            sizing_meta = {
                "method": _controls.get("sizing_mode"),
                "sizing_mode": _controls.get("sizing_mode"),
                "source": "default_1pct" if _controls.get("is_default") else "execution_profile",
                "mirror_sized": True,
                "size_fraction": round(float(_size_fraction), 8),
                "units": size,
                "portfolio_equity": round(float(sizing_equity), 4),
                "leverage": _leverage,
                "stop_distance_pct": round(float(_stop_dist_pct), 8),
                "stop_distance": round(float(_stop_dist_pct) * float(price), 8),
                "risk_budget_usd": round(float(sizing_equity) * float(alloc_risk), 4),
            }
            if _ceiling_clamp_legacy:
                sizing_meta["go_live_ceiling_clamp"] = _ceiling_clamp_legacy
            if _probation_meta_legacy is not None:
                sizing_meta["probation"] = _probation_meta_legacy
            if _controls.get("sizing_mode") == "fixed" and _controls.get("fixed_size"):
                # FIXED-DOLLAR-1: state the dollar target explicitly so "fixed" on
                # the position card can't be read as a fixed fraction (the fraction
                # above is derived from it and shrinks as the account grows).
                sizing_meta["fixed_notional_usd"] = round(float(_controls["fixed_size"]), 4)
                sizing_meta["fixed_notional_basis_equity"] = round(float(sizing_equity), 4)

            # Exchange safety stop: placed WIDER than the strategy's risk stop.
            # This is a crash guard — protects the account if the app goes down.
            # It should NOT be the same as the strategy's trading stop.
            _safety_stop_pct = {
                "1m": 1.0, "5m": 2.0, "15m": 3.0, "30m": 4.0,
                "1h": 5.0, "4h": 8.0, "1d": 12.0,
            }
            safety_pct = _safety_stop_pct.get(strat_timeframe, 5.0)

            if stop_loss is None and price:
                # No strategy-defined stop — place safety stop based on ATR or timeframe
                stop_distance = _coerce_positive_float((sizing_meta or {}).get("stop_distance"))
                if stop_distance is not None:
                    # Use the sizing stop distance itself so the safety stop stays aligned
                    # with the risk model when the strategy didn't specify an explicit stop.
                    safety_distance = stop_distance
                    if direction == "short":
                        stop_loss = round(float(price) + safety_distance, 8)
                    else:
                        stop_loss = round(max(float(price) - safety_distance, 0.0), 8)
                    stop_source = "atr_fallback"
                else:
                    stop_loss = _resolve_exit_price_from_pct(
                        entry_price=float(price),
                        direction=direction,
                        pct=safety_pct,
                        is_stop=True,
                    )
                    if stop_loss is not None:
                        stop_source = f"safety_{safety_pct}pct"

            if stop_loss is None or stop_loss <= 0:
                stop_loss = _resolve_exit_price_from_pct(
                    entry_price=float(price),
                    direction=direction,
                    pct=safety_pct,
                    is_stop=True,
                )
                stop_source = f"safety_{safety_pct}pct_fallback"
                log.info("[%s] No stop derivable for %s; placing %s%% safety stop", strat_id, strat["asset"], safety_pct)

            risk_plan = _build_entry_risk_plan(
                direction=direction,
                entry_price=float(price),
                stop_loss_price=stop_loss,
                take_profit_price=take_profit,
                size=size,
                risk_pct=float(alloc_risk),
                account_equity=float(sizing_equity),
                fee_bps=float(risk_fee_bps),
                slippage_bps=float(risk_slippage_bps),
                min_risk_reward_ratio=float(min_risk_reward_ratio),
            )
            risk_usd = float(risk_plan.get("expected_loss_usd") or 0.0)
            signal_data["stop_loss"] = stop_loss
            signal_data["stop_loss_source"] = stop_source
            signal_data["exchange_stop_requested"] = True
            signal_data["exchange_stop_price"] = stop_loss
            if take_profit is not None:
                signal_data["take_profit"] = take_profit
                signal_data["take_profit_source"] = take_profit_source
                signal_data["exchange_take_profit_price"] = take_profit
            signal_data["exchange_take_profit_requested"] = take_profit is not None
            signal_data["sizing"] = sizing_meta
            risk_plan["stop_loss_source"] = stop_source
            if take_profit_source is not None:
                risk_plan["take_profit_source"] = take_profit_source
            signal_data["risk_plan"] = risk_plan
            log.debug("[%s] Sizing: %s", strat_id, sizing_meta)

            if size <= 0:
                strategy_diag["execution_decision"] = "blocked"
                strategy_diag["blocked_reason"] = "invalid size"
                log.info("[%s] BLOCKED %s — invalid size from sizing model (%s)", strat_id, strat["asset"], sizing_meta)
                actions.append(f"BLOCKED {strat['asset']} — invalid size")
                if diagnostics is not None:
                    diagnostics[strat_id] = strategy_diag
                return actions
            if not risk_plan.get("valid", False):
                strategy_diag["execution_decision"] = "blocked"
                reason = str(risk_plan.get("reason") or "invalid trade risk plan")
                strategy_diag["blocked_reason"] = reason
                log.info("[%s] BLOCKED %s — %s", strat_id, strat["asset"], reason)
                actions.append(f"BLOCKED {strat['asset']} — {reason}")
                if diagnostics is not None:
                    diagnostics[strat_id] = strategy_diag
                return actions
            if not risk_plan.get("meets_min_risk_reward", True):
                strategy_diag["execution_decision"] = "blocked"
                reason = str(risk_plan.get("reason") or "minimum risk/reward not satisfied")
                strategy_diag["blocked_reason"] = reason
                log.info("[%s] BLOCKED %s — %s", strat_id, strat["asset"], reason)
                actions.append(f"BLOCKED {strat['asset']} — {reason}")
                if diagnostics is not None:
                    diagnostics[strat_id] = strategy_diag
                return actions

            # execution_type was resolved above (before the risk gate).

            # Provenance stamp: record the data source the signal was validated on
            # plus the venue/mode it executes on, mirroring the backtest
            # metrics['data_source'] stamp so an auditor can compare the source a
            # strategy was validated on against the venue it actually traded.
            try:
                from forven.data import get_dataset_source
                signal_data["data_source"] = get_dataset_source(strat["asset"], strat_timeframe) or "local"
            except Exception:
                signal_data["data_source"] = "local"
            signal_data["execution_venue"] = "hyperliquid"
            signal_data["execution_mode"] = execution_type
            if execution_type == "live":
                signal_data["portfolio_signal_bar"] = strategy_diag.get("bar_time") or _extract_signal_marker(signal)
                signal_data["portfolio_timeframe"] = strat_timeframe
                if _live_entry_already_claimed(strat_id, str(strat["asset"]), direction, signal_data, open_book):
                    strategy_diag["execution_decision"] = "skipped"
                    strategy_diag["blocked_reason"] = "no_actionable_position_or_order"
                    if diagnostics is not None:
                        diagnostics[strat_id] = strategy_diag
                    return actions
            signal_data["entry_finalization_state"] = "order_pending"

            resolved_leverage = float(p.get("leverage", 1.0) or 1.0)
            # Pass book only when direction books are active, so the books-off
            # path calls these with their exact prior signature.
            _open_extra = {"book": open_book} if open_book is not None else {}
            try:
                if execution_type == "live":
                    trade_id = bind_position(
                        lambda conn: _open_trade_db(
                            strat_id, strat["asset"], direction, price, size, alloc_risk, resolved_leverage,
                            signal_data, execution_type="live", _conn=conn, **_open_extra,
                        ),
                        lambda tid, conn: register(
                            tid, strat["asset"], direction, strat_id, alloc_risk, price,
                            execution_type="live", _conn=conn, **_open_extra,
                        ),
                    )
                else:
                    trade_id = _open_trade_db(
                        strat_id, strat["asset"], direction, price,
                        size, alloc_risk, resolved_leverage, signal_data,
                        execution_type=execution_type, **_open_extra,
                    )
            except binding.RegistrationFailure as exc:
                strategy_diag.update(execution_decision="blocked", blocked_reason=str(exc))
                actions.append(f"BLOCKED {strat['asset']} — {exc}")
                if diagnostics is not None:
                    diagnostics[strat_id] = strategy_diag
                return actions
            except CrossStrategyDuplicateSignal as dup_exc:
                # PORT-DEDUP-1: a different strategy already recorded this same
                # (asset, direction) bet inside the dedup window — this open
                # would be a clone leg. Skip it exactly like the unique-open
                # duplicate below; log_activity so "why didn't S0xxxx trade?"
                # is answerable from the activity log (the armed
                # min_paper_trades gate makes censored opens promotion-relevant).
                strategy_diag["execution_decision"] = "blocked"
                strategy_diag["blocked_reason"] = (
                    f"cross-strategy duplicate signal (clone of {dup_exc.blocking_trade_id} "
                    f"by {dup_exc.blocking_strategy})"
                )
                actions.append(
                    f"BLOCKED {strat['asset']} - cross-strategy duplicate signal"
                )
                log_activity(
                    "warning", "scanner",
                    f"Cross-strategy duplicate signal blocked for {strat_id} "
                    f"{strat['asset']} {direction}: {dup_exc.blocking_strategy} already "
                    f"recorded {dup_exc.blocking_trade_id} within "
                    f"{int(dup_exc.window_seconds)}s (PORT-DEDUP-1).",
                )
                if diagnostics is not None:
                    diagnostics[strat_id] = strategy_diag
                return actions
            except sqlite3.IntegrityError:
                # M1: the partial UNIQUE index on OPEN trades rejected a second
                # identical (strategy, asset, direction) open. Either a concurrent
                # scan already opened it (the race), or a PRIOR failed-open is
                # still OPEN pending reconcile (its slot may be freed but the row
                # remains, so reopen is correctly blocked until it resolves).
                # Either way: don't register or send an order — the INSERT raised
                # BEFORE any exchange call.
                strategy_diag["execution_decision"] = "blocked"
                strategy_diag["blocked_reason"] = "duplicate open prevented (existing open / pending reconcile)"
                actions.append(f"BLOCKED {strat['asset']} - duplicate open prevented")
                log_activity(
                    "warning", "scanner",
                    f"Duplicate open prevented for {strat_id} {strat['asset']} {direction} "
                    "(unique-open index): an OPEN trade for this key already exists "
                    "(concurrent scan or prior failed-open pending reconcile).",
                )
                if diagnostics is not None:
                    diagnostics[strat_id] = strategy_diag
                return actions
            try:
                if execution_type != "live":
                    register(
                        trade_id, strat["asset"], direction, strat_id, alloc_risk, price,
                        execution_type=execution_type, **_open_extra,
                    )
            except Exception:
                reason = "Risk registration failed. Check Diagnostics before retrying."
                _fail_unfilled_open_trade(trade_id, reason)
                strategy_diag.update(execution_decision="blocked", blocked_reason=reason)
                actions.append(f"BLOCKED {strat['asset']} — {reason}")
                if diagnostics is not None:
                    diagnostics[strat_id] = strategy_diag
                return actions

            try:
                receipt, open_error = _open_via_execution(
                    trade_id, strat["asset"], price, size, stop_loss, take_profit,
                )
            except LiveOpenRefused as exc:
                strategy_diag.update(execution_decision="blocked", blocked_reason=str(exc))
                actions.append(f"BLOCKED {strat['asset']} — {exc}")
                if diagnostics is not None:
                    diagnostics[strat_id] = strategy_diag
                return actions
            _remember_entry_signal(
                strat_id, entry_fingerprint, "opened" if receipt else "pending_open_reconcile",
            )
            if receipt:
                price, size = receipt
                strategy_diag["execution_decision"] = "opened"
                log.info("[%s] OPENED %s %s @ $%.2f | size=%s | risk=$%.2f [%s]",
                         strat_id, direction_label, strat["asset"], price, size, risk_usd, mode_label)
                log_activity("trade", "scanner",
                             f"SIGNAL {strat_id} {direction_label} {strat['asset']} @ ${price:,.2f} size={size} [{mode_label}]")
                actions.append(f"OPENED {direction} {strat['asset']} @ ${price:,}")

                # Compact notification; UI retains the full execution context.
                try:
                    from forven.notifications import emit_notification
                    from forven.sim.clock import is_sim_active
                    sim_tag = "[SIMULATION] " if is_sim_active() else ""
                    emit_notification(
                        "trade_opened",
                        source="scanner",
                        title=f"{sim_tag}{mode_label} signal — {strat_id}",
                        summary=f"{direction_label} {strat['asset']} @ ${price:,.2f}",
                        body=(
                            f"{direction_label} {strat['asset']} @ ${price:,.2f}\n"
                            f"Size: {size} | Risk: ${risk_usd:.2f} | ADX: {signal.get('adx', 0)}"
                        ),
                        metadata={
                            "trade_id": trade_id,
                            "strategy_id": strat_id,
                            "asset": strat.get("asset"),
                            "side": direction_label,
                            "price": f"${price:,.2f}",
                            "size": size,
                            "execution_type": "paper" if mode_label.upper() == "PAPER" else "live",
                            "bar_time": signal.get("bar_time"),
                        },
                    )
                except Exception:
                    pass
            else:
                strategy_diag["execution_decision"] = "pending_open_reconcile"
                strategy_diag["last_runtime_error"] = str(open_error or "open execution failed")
                # The live receipt check has already reserved unresolved risk
                # atomically. A later write here could overwrite a reconciled fill.
                if execution_type != "live":
                    _update_trade_signal_data(
                        trade_id,
                        {
                            "pending_open_reconcile": True,
                            "pending_open_reconcile_at": get_now().isoformat(),
                            "open_execution_failure_reason": open_error,
                            "entry_finalization_state": "reconcile_required",
                        },
                    )
                    if open_error != _CONFIRMED_FILL_PERSISTENCE_ERROR:
                        release(str(trade_id))
                log.warning(
                    "[%s] OPEN execution failed; keeping local trade %s open pending reconcile",
                    strat_id,
                    trade_id,
                )
                log_activity(
                    "warning",
                    "scanner",
                    (
                        f"OPEN execution failed for {strat_id} {strat['asset']} trade={trade_id}; "
                        "holding local trade OPEN pending reconciliation"
                    ),
                )
                actions.append(f"PENDING open {strat['asset']} — awaiting reconcile")

    elif signal.get("entry_signal") and opposite_open_trades:
        strategy_diag["execution_decision"] = "reverse_pending_close"
        strategy_diag["blocked_reason"] = "opposite-side trade is still open"
        actions.append(f"BLOCKED {strat['asset']} - awaiting opposite-side close before reversal")
    elif signal.get("entry_signal") and same_side_open_trades:
        strategy_diag["execution_decision"] = "position_open"
        strategy_diag["blocked_reason"] = "same-side trade already open"

    if diagnostics is not None:
        diagnostics[strat_id] = strategy_diag
    return actions


# ─── Main Scan ────────────────────────────────────────────────────────────────

# Debounce window for operator-visible quarantine alerts (~1 day) so a
# strategy that is quarantined on every scan tick does not flood the feed.
_QUARANTINE_ALERT_TTL_SECONDS = 24 * 60 * 60


def _alert_quarantine(strategy_id: str, reason: str) -> None:
    """Emit a debounced, operator-visible quarantine alert.

    Pure observability: this does NOT change quarantine/scan behaviour. It is
    only called for capital-adjacent (paper-stage) strategies and is debounced
    per strategy id (~daily) via a kv flag so the activity feed is not flooded
    on every scan tick. Any failure here must never break the scan.
    """
    try:
        flag_key = f"scanner_quarantine_alerted:{strategy_id}"
        now_ts = get_now().timestamp()
        last_ts = kv_get(flag_key)
        try:
            last_ts = float(last_ts) if last_ts is not None else None
        except (TypeError, ValueError):
            last_ts = None
        if last_ts is not None and (now_ts - last_ts) < _QUARANTINE_ALERT_TTL_SECONDS:
            return
        log_activity(
            "warning",
            "scanner",
            f"Paper strategy {strategy_id} quarantined: {reason}",
            {"strategy_id": strategy_id, "reason": reason},
        )
        kv_set(flag_key, now_ts)
    except Exception:
        log.debug("Failed to emit quarantine alert for %s", strategy_id, exc_info=True)


def _load_deployed_strategies() -> dict:
    """Load active strategies from SQLite.

    SQLite is the source of truth. Hardcoded STRATEGIES are only a fallback when
    there are zero active DB strategies.
    """
    # REG-RACE-1: code that rebuilds the strategy registry empties it for the ~30s
    # a full discovery takes. Loading in that window left every custom-type
    # strategy unresolvable or failing its source-identity check, so live entries
    # and exit checks were dropped (2026-09: 22 live evaluations, each within a
    # minute of an agent strategy registration). discover() is a no-op on a
    # complete registry and waits out a rebuild in progress.
    try:
        from forven.strategies.registry import discover as _discover_strategies

        _discover_strategies()
    except Exception as exc:  # noqa: BLE001 — the per-strategy checks below still fail closed
        log.warning("Scanner: strategy registry discovery failed: %s", exc)
    with ExitStack() as stack:
        try:
            conn = stack.enter_context(get_db())
            rows = conn.execute(
                """
                SELECT s.*, held.sid IS NOT NULL AS has_open_live
                FROM strategies s LEFT JOIN (
                    SELECT DISTINCT COALESCE(NULLIF(strategy_id, ''), strategy) AS sid FROM trades
                    WHERE status='OPEN' AND COALESCE(source, '') NOT LIKE 'bot:%'
                      AND LOWER(COALESCE(execution_type,'live')) NOT IN ('paper','paper_challenger','simulation')
                ) held ON held.sid=s.id
                WHERE LOWER(TRIM(s.stage)) LIKE 'paper%'
                   OR LOWER(TRIM(s.stage)) IN ('live','live_graduated','deployed')
                   OR held.sid IS NOT NULL
                """
            ).fetchall()
        except Exception as e:
            # DB fetch failed entirely — there's nothing to scan. Log at error
            # (not warning) so this is unmistakable in monitoring; the
            # hardcoded-fallback path below produces signal-only output.
            log.error(
                "Scanner could not load deployed strategies from DB: %s; "
                "falling back to hardcoded signal-only defaults.",
                e,
                exc_info=True,
            )
            return _resolve_deployed_strategies([], None)

        # fetchall() has exhausted the cursor. Keep the connection and its
        # statement cache, without pinning a read transaction across the scan.
        return _resolve_deployed_strategies(rows, conn)


def _resolve_deployed_strategies(rows: list[sqlite3.Row], conn: sqlite3.Connection | None) -> dict:
    global _LAST_STRATEGY_LOAD_DIAGNOSTICS
    load_diagnostics: dict[str, dict] = {}
    merged: dict = {}
    for row in rows:
        # Per-row safety net: an unexpected error on a single strategy must
        # not silently dump every other strategy out of the scan. Without
        # this, any new attribute/None on certification, registry, or
        # diagnostic mutation broke ALL deployed strategies and the scanner
        # silently fell through to hardcoded defaults — exactly the silent
        # killer flagged in the 2026-04-25 audit.
        sid: str = ""
        diagnostic: dict | None = None
        try:
            row = dict(row)
            sid = str(row.get("id") or "").strip()
            if not sid:
                continue

            stype = str(row.get("type") or "").strip()
            raw_stage = _normalize_strategy_stage(row.get("stage") or row.get("status") or "")
            exits_only = bool(row.get("has_open_live")) and raw_stage not in {"live_graduated", "deployed"}
            diagnostic = {
                "strategy_id": sid,
                "family_type": resolve_strategy_family(stype),
                "runtime_type": str(row.get("runtime_type") or "").strip() or None,
                "runtime_source": None,
                "bar_time": None,
                "direction": None,
                "entry_signal": False,
                "exit_signal": False,
                "execution_decision": "not_loaded",
                "blocked_reason": None,
                "last_runtime_error": None,
                "canonical_params": {},
            }

            from forven.strategies.registry import _TYPE_MAP, discover, resolve_runtime_type

            discover()
            resolved_runtime_type, runtime_meta = resolve_runtime_type(
                stype,
                row.get("runtime_type"),
            )
            diagnostic["runtime_type"] = resolved_runtime_type or diagnostic["runtime_type"]
            diagnostic["runtime_source"] = str(runtime_meta.get("source") or "registry")

            try:
                params = json.loads(row.get("params", "{}") or "{}")
            except (TypeError, json.JSONDecodeError) as exc:
                diagnostic["blocked_reason"] = f"invalid params JSON: {exc}"
                diagnostic["last_runtime_error"] = diagnostic["blocked_reason"]
                diagnostic["execution_decision"] = "blocked"
                load_diagnostics[sid] = diagnostic
                continue
            if not isinstance(params, dict):
                diagnostic["blocked_reason"] = "params must decode to an object"
                diagnostic["last_runtime_error"] = diagnostic["blocked_reason"]
                diagnostic["execution_decision"] = "blocked"
                load_diagnostics[sid] = diagnostic
                continue

            certification = certify_execution_strategy(
                resolved_runtime_type or stype,
                params,
            )
            canonical_params = certification.canonical_params
            diagnostic["family_type"] = certification.family_type or diagnostic["family_type"]
            diagnostic["param_alias_resolutions"] = certification.alias_resolutions
            diagnostic["param_unknown_params"] = certification.unknown_params
            diagnostic["param_unsupported_rule_blobs"] = certification.unsupported_rule_blobs
            diagnostic["canonical_params"] = dict(canonical_params)

            if not resolved_runtime_type:
                diagnostic["blocked_reason"] = str(runtime_meta.get("blocked_reason") or "unresolved runtime type")
                diagnostic["last_runtime_error"] = diagnostic["blocked_reason"]
                diagnostic["execution_decision"] = "blocked"
                load_diagnostics[sid] = diagnostic
                continue

            # Untrusted-origin (imported__*) types are executable by design via
            # the sandbox worker proxy and NEVER appear in the parent _TYPE_MAP —
            # blocking them here silently quarantined every dropzone import from
            # paper execution (S06898/S07678/S07689, 2026-07-21). Exempt them iff
            # the module file really exists (fabricated names still block).
            from forven.strategies.registry import imported_module_exists as _imported_exists
            if (
                stype not in SIGNAL_CHECKERS
                and resolved_runtime_type not in _TYPE_MAP
                and not _imported_exists(resolved_runtime_type)
            ):
                diagnostic["blocked_reason"] = f"runtime type '{resolved_runtime_type}' is not registered"
                diagnostic["last_runtime_error"] = diagnostic["blocked_reason"]
                diagnostic["execution_decision"] = "blocked"
                load_diagnostics[sid] = diagnostic
                continue

            asset = _normalize_strategy_asset(
                row.get("symbol") or STRATEGIES.get(sid, {}).get("asset"),
                fallback="",
            )
            if not asset:
                log.warning("Skipping strategy %s: empty symbol - run backtests to auto-assign", sid)
                diagnostic["blocked_reason"] = "empty symbol"
                diagnostic["last_runtime_error"] = diagnostic["blocked_reason"]
                diagnostic["execution_decision"] = "blocked"
                load_diagnostics[sid] = diagnostic
                # Operator-visible alert (pure observability — does NOT change
                # quarantine/scan behaviour). Only for capital-adjacent (paper)
                # strategies, and debounced ~daily per strategy id so the
                # activity feed is not flooded on every scan tick.
                if raw_stage == "paper":
                    _alert_quarantine(sid, "empty symbol - run backtests to auto-assign")
                continue

            # NOTE: Market pot regime gate disabled — re-enable once core execution is stable.
            # market_pot = str(row.get("market_pot") or "").strip().upper()
            # if market_pot and not bypass_market_gates:
            #     try:
            #         current_regime = detect_regime(asset).regime
            #         current_pot = regime_to_pot.get(current_regime)
            #         if current_pot and market_pot != current_pot:
            #             log.debug(
            #                 "Skipping %s: market_pot '%s' != current_regime '%s'",
            #                 sid,
            #                 market_pot,
            #                 current_pot,
            #             )
            #             diagnostic["blocked_reason"] = f"market pot {market_pot} != regime {current_pot}"
            #             diagnostic["execution_decision"] = "blocked"
            #             load_diagnostics[sid] = diagnostic
            #             continue
            #     except Exception as exc:
            #         log.warning("Skipping market pot gate for %s: %s", sid, exc)

            certified_for_paper = certification.certified
            if raw_stage == "paper" and not certified_for_paper and not exits_only:
                blocked_reason = (
                    certification.primary_blocking_reason()
                    or "paper strategy is outside the certified subset"
                )
                diagnostic["blocked_reason"] = blocked_reason
                diagnostic["execution_decision"] = "blocked"
                load_diagnostics[sid] = diagnostic
                log.warning("Quarantining paper strategy %s: %s", sid, blocked_reason)
                continue

            row_timeframe = str(row.get("timeframe") or "").strip().lower() or None
            from forven.strategies.identity import execution_identity_error

            identity_error = execution_identity_error(row, resolved_runtime_type)
            from forven.strategies.execution_contract import scanner_execution_bindings

            execution_contract, binding_error, exit_settings = scanner_execution_bindings(
                row, read_conn=conn, include_exit_settings=not identity_error and not exits_only,
            )
            identity_error = identity_error or binding_error
            if exits_only:
                # Both dispatch paths check this before a new entry. Never
                # promote a row simply to keep its existing position managed.
                identity_error = "Live exits only. Reconcile the existing position and revalidate before new entries."
            elif not identity_error and execution_contract and raw_stage in {"live_graduated", "deployed"}:
                from forven.sim.clock import is_sim_active
                from forven.strategies.sizing import LIVE_PROTECTIVE_STOP_HOLD, has_live_protective_stop

                # Keep the binding for recorded closes and refreshes. A flat
                # strategy also needs a visible hold before its next signal.
                if (not has_live_protective_stop(execution_contract) and not is_sim_active()
                        and not _paper_test_local_execution_for(row)):
                    identity_error = LIVE_PROTECTIVE_STOP_HOLD
            merged[sid] = {
                "manage_live_exits_only": exits_only,
                "name": row.get("name", sid),
                "asset": asset,
                "symbol": row.get("symbol"),
                "stage_changed_at": row.get("stage_changed_at"),
                "type": stype,
                "runtime_type": resolved_runtime_type,
                "family_type": diagnostic["family_type"],
                "params": canonical_params,
                "timeframe": row_timeframe,
                "from_db": True,
                "stage": raw_stage,
                "runtime_source": diagnostic["runtime_source"],
                "param_alias_resolutions": diagnostic["param_alias_resolutions"],
                "param_unknown_params": diagnostic["param_unknown_params"],
                "param_unsupported_rule_blobs": diagnostic["param_unsupported_rule_blobs"],
                "paper_certified": certified_for_paper,
                "execution_identity_error": identity_error,
                "execution_contract": execution_contract,
                "exit_only_settings": exit_settings,
            }
            diagnostic["execution_decision"] = "manage_existing_only" if identity_error else "loaded"
            diagnostic["blocked_reason"] = identity_error
            load_diagnostics[sid] = diagnostic
        except Exception as exc:
            # Per-row failure must not nuke the whole load. Record the
            # failure in diagnostics so the dashboard can surface it, then
            # move on. Pre-2026-04-25 the surrounding broad except wiped
            # every other strategy out of the scan when one row failed.
            sid_for_log = sid or "<unknown>"
            log.warning(
                "Scanner failed to load strategy %s: %s",
                sid_for_log,
                exc,
                exc_info=True,
            )
            if sid:
                if diagnostic is None:
                    diagnostic = {
                        "strategy_id": sid,
                        "execution_decision": "blocked",
                    }
                diagnostic["blocked_reason"] = f"per-row load error: {exc}"
                diagnostic["last_runtime_error"] = str(exc)
                diagnostic["execution_decision"] = "blocked"
                load_diagnostics[sid] = diagnostic
            continue

    if merged:
        _LAST_STRATEGY_LOAD_DIAGNOSTICS = load_diagnostics
        blocked_items = [
            (sid, d.get("blocked_reason") or "unknown")
            for sid, d in load_diagnostics.items()
            if d.get("execution_decision") == "blocked"
        ]
        if blocked_items:
            reason_counts: dict[str, int] = {}
            for _, reason in blocked_items:
                short = reason.split(":")[0].strip() if ":" in reason else reason
                reason_counts[short] = reason_counts.get(short, 0) + 1
            reason_summary = ", ".join(f"{r} ({c})" for r, c in sorted(reason_counts.items(), key=lambda x: -x[1]))
            log.warning(
                "Loaded %d strategies, blocked %d: %s",
                len(merged), len(blocked_items), reason_summary,
            )
        else:
            log.info("Loaded %d active strategies from DB (0 blocked)", len(merged))
        return merged

    log.warning(
        "No active DB strategies found; falling back to %d hardcoded defaults (signal-only)",
        len(STRATEGIES),
    )

    _LAST_STRATEGY_LOAD_DIAGNOSTICS = load_diagnostics

    # Hardcoded fallbacks are signal-only - they have not passed through the
    # pipeline so must never open real trades.
    fallback = {}
    for sid, sdef in STRATEGIES.items():
        entry = dict(sdef)
        entry["from_db"] = False
        entry["stage"] = "hardcoded_fallback"
        entry["runtime_type"] = entry.get("type")
        entry["family_type"] = resolve_strategy_family(entry.get("type"))
        entry["runtime_source"] = "hardcoded_fallback"
        fallback[sid] = entry
    return fallback


def _blocked_scan_row(
    strat_id: str,
    strat: dict,
    reason: str,
    *,
    asset: str,
    live_prices: dict[str, float] | None = None,
    use_live_price_for_signal_price: bool = True,
) -> dict:
    signal: dict[str, object] = {
        "price": 0.0,
        "entry_signal": False,
        "exit_signal": False,
        "direction": str(strat.get("direction") or "long").strip().lower() or "long",
        "block_reason": str(reason or "signal evaluation skipped"),
        "runtime_source": strat.get("runtime_source"),
        "runtime_type": strat.get("runtime_type") or strat.get("type"),
        "family_type": strat.get("family_type") or resolve_strategy_family(strat.get("type")),
        "param_alias_resolutions": strat.get("param_alias_resolutions") or {},
        "param_unknown_params": strat.get("param_unknown_params") or [],
        "param_unsupported_rule_blobs": strat.get("param_unsupported_rule_blobs") or [],
        "price_source": "unavailable",
    }
    if isinstance(live_prices, dict):
        live_price = _coerce_positive_float(live_prices.get(asset))
        if live_price is not None:
            signal["live_price"] = float(live_price)
            signal["live_price_source"] = "daemon_cache"
            if use_live_price_for_signal_price:
                signal["price"] = float(live_price)
                signal["price_source"] = "daemon_cache"
    return {
        "strategy_id": strat_id,
        "strategy": strat,
        "signal": signal,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Kernel-driven paper execution (paper↔backtest parity overhaul)
#
# Paper trades ARE the shared backtest kernel's trades. Each scan, run the engine
# (forven.strategies.backtest.run_strategy_execution → execution_kernel.simulate)
# over the strategy's history and reconcile its view (open + closed positions)
# against the recorded paper trades. This replaces the bespoke close-price /
# _risk_exit_reason exits and gives paper next-bar-open entries, intrabar
# stop/TP/trailing/time-stops, profile sizing, and net-of-cost PnL — identical to
# the backtest. Proven end-to-end in tests/test_paper_reconcile_parity.py.
# ─────────────────────────────────────────────────────────────────────────────

# Sentinel: a TRANSIENT failure (candle fetch error, engine exception, unresolved
# strategy instance, no asset) prevented the kernel from running. The caller SKIPS
# this strategy for this scan rather than silently dropping to the divergent legacy
# engine — paper must never trade on different rules than the backtest would. This
# is distinct from None, which means the strategy is genuinely non-vectorizable.
KERNEL_SKIP_SCAN = object()

# KCOPY-3: the purity guard REFUSED the strategy (its per-bar generate_signal is
# non-deterministic / stateful). Unlike KERNEL_SKIP_SCAN (a transient, retry-next-scan
# condition) and None (genuinely non-vectorizable, legacy fallback permitted), an impure
# strategy is untrustworthy on EVERY engine — the caller must NEVER downgrade it to the
# legacy per-bar engine (paper OR live). It is quarantined: skipped and surfaced.
KERNEL_IMPURE_REFUSED = object()

# The kernel's intrabar PRICE exits. For a faithful kernel trade these close the recorded
# paper trade directly; for a LATE hop-in they are the HISTORICAL position's levels (the
# original entry's geometry), NOT the hop-in's re-anchored ones, so they're deferred to
# the re-anchored-stop monitor (_kernel_handle_late_entry_exits). A strategy SIGNAL/
# time-stop exit is NOT in this set, so it still closes a late trade (the strategy itself
# decided to get out, independent of price).
_KERNEL_PRICE_EXIT_REASONS = frozenset({"stop_loss", "take_profit", "trailing_stop"})


def _paper_kernel_execution_enabled() -> bool:
    """Master switch for kernel-driven paper execution (parity path)."""
    return _scanner_bool_setting("paper_kernel_execution", True)


def _paper_legacy_fallback_enabled() -> bool:
    """When True (DEFAULT), a kernel-eligible strategy that exposes NO vectorized
    signals is traded on the legacy per-bar engine rather than being silently not
    traded — an operator can't have a strategy that looks deployed but never opens a
    position. The strategy is clearly FLAGGED non-parity (its paper results won't
    match its backtest, so it must not be promoted to live on those numbers).

    Set false to restore the strict fail-closed parity stance (skip it instead).

    NOTE: the proper fix is the per-bar→kernel adapter (walk generate_signal across
    bars to feed the kernel), which gives these strategies FULL backtest parity
    instead of the divergent legacy engine; this flag is the visible safety net
    until that lands.
    """
    return _scanner_bool_setting("paper_legacy_fallback_enabled", True)


def _paper_include_funding_enabled() -> bool:
    """Charge perp funding into paper closed-trade PnL when the backtest does (it
    funds by default). Reads the SAME setting key as the backtest so the two engines
    keep ONE funding convention — net-costs parity."""
    return _scanner_bool_setting("backtest_include_funding", True)


def _kernel_execution_assumptions(strat: dict) -> dict:
    """Use the accepted backtest's costs, including legitimate zero-cost inputs."""
    contract = strat.get("execution_contract") or {}
    return {
        "fee_bps": contract.get("fee_bps", max(_scanner_float_setting("backtest_fee_bps", 4.5), 0.0)),
        "slippage_bps": contract.get("slippage_bps", max(_scanner_float_setting("backtest_slippage_bps", 2.0), 0.0)),
        "include_funding": contract.get("include_funding", _paper_include_funding_enabled()),
    }


def _recorded_execution_assumptions(strat: dict, signal_data: dict) -> dict:
    assumptions = _kernel_execution_assumptions(strat)
    saved = signal_data.get("execution_assumptions")
    if isinstance(saved, dict):
        assumptions.update({key: saved[key] for key in assumptions if key in saved})
    elif signal_data.get("fee_bps") is not None:
        assumptions["fee_bps"] = signal_data["fee_bps"]
    return assumptions


def _kernel_entry_fraction(
    strat_id: str, strat: dict, position: dict, equity: float, leverage: float, *, execution_type: str = "paper",
) -> float:
    contract = strat.get("execution_contract") or {}
    controls = _sizing.normalize_execution_controls(
        contract.get("execution_controls") or _sizing.extract_execution_profile(contract.get("params", strat.get("params"))),
    )
    fraction = float(position.get("size_fraction") or 0.0)
    if equity <= 0:
        return 0.0
    if "allocated_size_fraction" in position:
        fraction = float(position["allocated_size_fraction"])
        # A routed book may supply a smaller capital base after planning.
        if controls and controls.get("sizing_mode") == "fixed":
            fraction *= float(position["allocation_equity"]) / equity
    elif controls and controls.get("sizing_mode") == "fixed":
        # Use actual forward equity, not hypothetical profits before go-live.
        fraction = _sizing.size_fraction(controls, None, leverage=leverage,
                                        initial_capital=equity, current_equity=equity)
    occupied = _kernel_occupied_margin(strat_id, execution_type, asset=_container_leg_asset(strat))
    return _sizing.allocate_entry_fractions([fraction], equity=equity, occupied_margin=occupied)[0]


def _kernel_occupied_margin(strat_id: str, execution_type: str, *, asset: str | None = None) -> float:
    """Reserve existing dollars within the executing strategy's lane.

    ``asset`` scopes it to one leg of a multi-coin container, whose legs each
    size against their own equal share of the strategy's equity.
    """
    leg = str(asset or "").strip().upper()
    return sum(
        float(row.get("size") or 0) * float(row.get("fill_entry_price") or row.get("entry_price") or 0)
        / max(float(row.get("leverage") or 1), 1e-9)
        for row in _get_open_trades(strat_id)
        if _recorded_row_execution_lane(row) in {execution_type, None}
        and (not leg or str(row.get("asset") or "").strip().upper() == leg)
    )


# --- Multi-coin paper containers (forven.multi_coin) --------------------------------
# A paper strategy whose breadth test froze a coin list trades the same rule on
# every coin: one kernel pass per coin ("leg"), every trade recorded under the
# strategy's id. Each leg sizes on 1/len(coins) of the strategy's paper equity.


def _paper_container(strat_id: str, strat: dict) -> tuple[list[str], dict[str, str | None]] | None:
    """(coin list, when each coin started recording) when this paper strategy trades as a container."""
    from forven import multi_coin

    try:
        if not multi_coin.settings(kv_get("forven:pipeline_thresholds", {}) or {})["multi_coin_enabled"]:
            return None
        record = kv_get(multi_coin.kv_key(strat_id), None)
    except Exception:
        return None
    coins = multi_coin.coins_from_record(record, str(strat.get("asset") or ""))
    return (coins, {coin: multi_coin.coin_since(record, coin) for coin in coins}) if coins else None


def _paper_container_coins(strat_id: str, strat: dict) -> list[str] | None:
    """The frozen coin list when this paper strategy trades as a container, else None."""
    container = _paper_container(strat_id, strat)
    return container[0] if container else None


def _container_leg_asset(strat: dict) -> str | None:
    """This leg's coin when ``strat`` is one leg of a container, else None."""
    if not strat.get("container_coins"):
        return None
    return str(strat.get("asset") or "").strip().upper() or None


def _paper_sizing_equity(strat_id: str, strat: dict) -> float:
    """Paper equity a kernel entry sizes on: the strategy's, or a container leg's equal share."""
    equity = _get_paper_strategy_equity(strat_id)
    weight = strat.get("container_weight")
    if strat.get("container_coins") and isinstance(weight, (int, float)) and 0 < weight <= 1:
        return float(equity) * float(weight)
    return equity


def _container_leg(strat: dict, coin: str, coins: list[str], since: str | None = None) -> dict:
    """``strat`` re-aimed at one coin of its container: same rule, same parameters.

    A coin added to the container records from ``since`` (when the list was frozen),
    never from the strategy's paper entry: its kernel trades before the freeze are
    history, not forward evidence. The home coin keeps its paper entry.
    """
    symbol = str(strat.get("symbol") or "").strip().upper()
    quote = "USDT"
    for sep in ("/", "-"):
        if sep in symbol:
            quote = symbol.split(sep, 1)[1].split(":")[0] or quote
            break
    params = {**dict(strat.get("params") or {}), "_asset": coin}
    def project(settings: dict | None) -> dict | None:
        if not settings:
            return settings
        projected = {**settings, "asset": coin}
        if isinstance(settings.get("params"), dict):
            projected["params"] = {**settings["params"], "_asset": coin}
        return projected

    # Frozen secondary legs need the same management settings as the home
    # leg during an upgrade. These are never promoted to an entry contract.
    exits = strat.get("exit_only_settings")
    if (isinstance(exits, dict) and exits and strat.get("execution_identity_error")
            and exits.get("asset") == strat.get("asset") == coins[0] and coin in coins):
        exits = project(exits)
    leg = {
        **strat, "asset": coin, "symbol": f"{coin}/{quote}", "params": params,
        "execution_contract": project(strat.get("execution_contract")), "container_coins": list(coins),
        "exit_only_settings": exits, "container_weight": 1.0 / len(coins),
    }
    if coin != coins[0]:
        joined = _parse_iso_ts(since) if since else None
        entered = _parse_iso_ts(strat.get("stage_changed_at"))
        # No freeze stamp: record from now rather than replay the coin's history.
        joined = joined or get_now()
        if entered is None or joined > entered:
            leg["stage_changed_at"] = joined.isoformat()
    return leg


def manage_container_via_kernel(
    strat_id: str, strat: dict, coins: list[str], *, since: str | dict[str, str | None] | None = None,
    account_equity=None, diagnostics=None,
) -> list[str] | object | None:
    """Paper-trade a multi-coin container: one kernel pass per coin, home coin first.

    Returns like ``manage_positions_via_kernel``. A strategy the kernel cannot run
    (None from the home leg) falls back to the caller's single-coin handling; a
    leg whose data is unavailable this scan is skipped without stopping the others.
    """
    out: list[str] = []
    legs: dict[str, dict | None] = {}
    skipped = 0
    for index, coin in enumerate(coins):
        leg_diag: dict | None = {} if diagnostics is not None else None
        result = manage_positions_via_kernel(
            strat_id, _container_leg(strat, coin, coins, since.get(coin) if isinstance(since, dict) else since),
            account_equity=account_equity,
            execution_type="paper", diagnostics=leg_diag,
        )
        if result is KERNEL_IMPURE_REFUSED or (result is None and index == 0):
            if diagnostics is not None and leg_diag:
                diagnostics.update(leg_diag)
            return result
        if result is KERNEL_SKIP_SCAN or result is None:
            skipped += 1
            legs[coin] = (leg_diag or {}).get(strat_id) or {"execution_decision": "skipped"}
            continue
        out.extend(result)
        legs[coin] = (leg_diag or {}).get(strat_id)
    if diagnostics is not None:
        diagnostics[strat_id] = {
            "strategy_id": strat_id, "execution_decision": "kernel_managed_container",
            "coins": list(coins), "legs": legs, "actions": out,
        }
    if skipped == len(coins):
        return KERNEL_SKIP_SCAN
    return out


def _manage_paused_paper_legs(
    strat_id: str, strat: dict | None, account_equity=None, diagnostics=None,
) -> list[str]:
    """Run a live strategy's paused paper legs to their exits. Never raises.

    Probation and live trade a container's home coin only; its other coins pause
    in paper (no new entries) and resume on demotion. A paper position one of those
    coins held when the strategy went live still follows its rule to its exit here,
    instead of sitting open until its stop happens to hit.
    """
    if not strat_id or not isinstance(strat, dict) or not _is_live_kernel_stage(strat):
        return []
    try:
        if not (_paper_kernel_execution_enabled() and _live_kernel_execution_enabled()):
            return []
        container = _paper_container(strat_id, strat)
        if not container:
            return []
        coins, since = container
        held = {
            str(row.get("asset") or "").strip().upper()
            for row in _get_open_trades(strat_id)
            if _recorded_row_execution_lane(row) == "paper"
        }
        out: list[str] = []
        legs: dict[str, dict | None] = {}
        for coin in coins[1:]:
            if coin not in held:
                continue
            leg = {**_container_leg(strat, coin, coins, since.get(coin)), "paper_exits_only": True}
            leg_diag: dict = {}
            result = manage_positions_via_kernel(
                strat_id, leg, account_equity=account_equity, execution_type="paper", diagnostics=leg_diag,
            )
            if isinstance(result, list):
                out.extend(result)
            legs[coin] = leg_diag.get(strat_id)
        if diagnostics is not None and legs:
            diagnostics.setdefault(strat_id, {})["paused_paper_legs"] = legs
        return out
    except Exception as exc:
        log.error("[%s] paused paper legs failed: %s", strat_id, exc, exc_info=True)
        return []


def _kernel_allocate_entry_batch(
    strat_id: str, strat: dict, actions: list, *, equity: float, leverage: float, execution_type: str,
) -> None:
    """Freeze one proportional allocation after exits, before any same-tick opens."""
    contract = strat.get("execution_contract") or {}
    controls = _sizing.normalize_execution_controls(
        contract.get("execution_controls") or _sizing.extract_execution_profile(contract.get("params", strat.get("params"))),
    )
    requests = []
    for action in actions:
        pos = action.position or {}
        request = float(pos.get("requested_size_fraction", pos.get("size_fraction")) or 0.0)
        if controls and controls.get("sizing_mode") == "fixed":
            request = _sizing.size_fraction(controls, None, leverage=leverage,
                                            initial_capital=equity, current_equity=equity)
        requests.append(request)
    allocated = _sizing.allocate_entry_fractions(
        requests, equity=equity,
        occupied_margin=_kernel_occupied_margin(strat_id, execution_type, asset=_container_leg_asset(strat)),
    )
    for action, request, fraction in zip(actions, requests, allocated):
        action.position = {**(action.position or {}), "requested_size_fraction": request,
                           "allocated_size_fraction": fraction, "allocation_equity": equity}


def _kernel_entry_geometry(strat: dict, action, current_price: float | None) -> tuple[dict, float, bool]:
    """Give paper and live the same current-mark entry and protective geometry."""
    pos = dict(action.position or {})
    original = float(pos.get("backtest_entry_price", pos.get("entry_price")) or 0.0)
    late = bool(getattr(action, "late_entry", False)) and _coerce_positive_float(current_price) is not None
    if not late or original <= 0:
        return pos, original, False
    price = float(current_price)
    sign = 1.0 if action.direction == "long" else -1.0
    pos.setdefault("backtest_entry_price", original)
    # Preserve the replay allocation before a late ATR entry rescales it.
    pos.setdefault("backtest_size_fraction", pos.get("size_fraction"))
    for key in ("stop_price", "target_price"):
        pos.setdefault("backtest_" + key, pos.get(key))
        level = pos["backtest_" + key]
        if level is not None:
            pos[key] = price * (float(level) / original)
    # ATR measures dollars per unit. A delayed mark must not stretch the ATR
    # stop and keep yesterday's fraction, changing the promised dollar risk.
    contract = strat.get("execution_contract") or {}
    controls = _sizing.normalize_execution_controls(
        contract.get("execution_controls") or _sizing.extract_execution_profile(contract.get("params", strat.get("params"))),
    ) or _sizing.default_controls()
    atr = _coerce_positive_float(pos.get("atr_value"))
    if controls["sizing_mode"] == "atr" and atr:
        pos["stop_price"] = price - sign * float(controls["atr_stop_multiplier"]) * atr
        # ATR risk fraction is proportional to price; leverage and risk cancel
        # in this ratio. Preserve any allocation already made by the kernel.
        basis = float(pos.get("entry_price") or original)
        for key in ("size_fraction", "requested_size_fraction"):
            if key in pos:
                pos[key] = float(pos[key]) * price / basis
    pos["entry_price"] = price
    action.position = pos
    return pos, original, True


def _paper_kernel_history_bars() -> int:
    try:
        return max(int(_scanner_float_setting("paper_kernel_history_bars", 1500)), 300)
    except Exception:
        return 1500


def _paper_kernel_backfill_bars() -> int:
    """How many recent bars of kernel entries the scanner will OPEN/backfill on a
    scan. The window gives downtime tolerance: if the scanner misses a few bars, the
    entries in the gap are still recorded (matched by direction+entry_time, so no
    duplicates) instead of being permanently dropped as the backtest takes them. It
    stays bounded so a fresh/reset book never replays full history. Default 6
    (~5 missed scans); was a hard 2."""
    try:
        return max(int(_scanner_float_setting("paper_kernel_backfill_bars", 6)), 2)
    except Exception:
        return 6


# Stamped by scripts/reset_paper_trades.py --apply so the kernel's recording window restarts
# at the reset. Read by _resolve_paper_go_live; without it a still-old stage_changed_at would
# make the post-reset scan replay the whole pre-reset history into the fresh book.
PAPER_BOOK_RESET_KV_KEY = "paper:book_reset_at"


def _parse_iso_ts(value):
    """Parse an ISO-ish timestamp string → aware UTC datetime (tolerant of space-vs-'T' and
    a missing tz). None when it won't parse."""
    from datetime import datetime, timezone
    s = str(value or "").strip().replace(" ", "T")
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _resolve_paper_go_live(strat: dict):
    """Start of this strategy's CURRENT paper book — the kernel's trade-recording cutoff.

    = the LATEST of when it (re-)entered its stage (``stage_changed_at``) and the last global
    paper-book reset (``PAPER_BOOK_RESET_KV_KEY``), capped at now so a skewed future stamp
    can't freeze recording. Returns an aware datetime, or None when no anchor exists (the
    caller then falls back to the bounded recent-bars window).

    Anchoring the cutoff here — not on a sliding N-bar window — is the Finding-3 fix: every
    trade since go-live is recorded/backfilled no matter how long the scanner was down, while
    a fresh/reset book still never replays its pre-go-live history (those stay chart triggers).
    It also splits recovery cleanly: a position ENTERED after go-live records faithfully at its
    real entry; one held from BEFORE go-live is the late hop-in (current-price entry)."""
    try:
        reset_raw = kv_get(PAPER_BOOK_RESET_KV_KEY, None)
    except Exception as exc:
        # LATE-1: a transient kv_get failure (e.g. SQLite 'database is locked') must NOT be
        # mistaken for "no reset anchor" — that would drop the reset cutoff and let the
        # kernel replay PRE-reset history into a freshly-emptied book (persistent
        # corruption of the paper equity curve the promotion gate reads). Fail CLOSED:
        # clamp the cutoff to NOW so nothing pre-now is recorded/backfilled on this
        # uncertain scan; the next successful read resolves the real go-live.
        log.warning("[%s] paper go-live: reset-anchor read failed (%s); clamping cutoff to now (fail-closed).",
                    str(strat.get("id") or strat.get("strategy_id") or ""), exc)
        return get_now()
    candidates = [
        ts for ts in (_parse_iso_ts(strat.get("stage_changed_at")), _parse_iso_ts(reset_raw))
        if ts is not None
    ]
    if not candidates:
        return None
    return min(max(candidates), get_now())


def _is_kernel_paper_strategy(strat: dict) -> bool:
    """Kernel paper execution applies to PAPER-stage strategies only; live keeps the
    legacy path until the live-consistency phase."""
    stage = str(strat.get("stage") or strat.get("status") or "").strip().lower()
    return stage in ("paper", "paper_trading") and not strat.get("manage_live_exits_only")


def _is_live_priority_strategy(strat: dict) -> bool:
    """True for strategies executing or managing real-money live positions."""
    stage = str(strat.get("stage") or strat.get("status") or "").strip().lower()
    return _is_live_kernel_stage(strat) or stage in ("live_trading", "probation")


def _resolve_kernel_trade_mode(strat: dict, strategy_instance) -> str:
    """Resolve the kernel's trade_mode via the SHARED backtest resolver so paper runs
    the same side(s) the confirmation backtest validated.

    Honors an explicit params/strat-level trade_mode, otherwise defers to the shared
    default + supported-modes logic. The previous bespoke logic defaulted a both-capable
    strategy to 'both', diverging from the backtest (which defaults via params) — so paper
    could trade a side the strategy was never promoted on.
    """
    from forven.strategies import backtest as _bt

    p = strat.get("params") or {}
    requested = str(p.get("trade_mode") or strat.get("trade_mode") or "").strip() or None
    strategy_type = str(strat.get("runtime_type") or strat.get("type") or "").strip() or None
    mode, err = _bt.resolve_backtest_trade_mode(
        requested, strategy_type=strategy_type, params=p, strategy_obj=strategy_instance,
    )
    if err:
        # Requested mode unsupported by the strategy → fall back to its natural mode.
        mode, _ = _bt.resolve_backtest_trade_mode(
            None, strategy_type=strategy_type, params=p, strategy_obj=strategy_instance,
        )
    return mode


def _kernel_recorded_trades(strat_id: str) -> list[dict]:
    """Recorded kernel-managed paper trades (open + recently closed) shaped for the
    reconciler. ``entry_time`` is the kernel bar timestamp stored at open, so it lines
    up with the KernelResult's entries."""
    # Cover the FULL kernel replay window. The kernel re-simulates ~_paper_kernel_history_bars
    # bars every scan; any in-window recorded trade ABSENT from this snapshot would be seen as
    # missing and re-backfilled as a DUPLICATE (compounding paper-equity corruption). Bound the
    # cap generously above the max trades that window can hold (≈ bars × 2 directions) instead
    # of a fixed small limit, so a high-frequency book is fully covered.
    _cap = max(2000, _paper_kernel_history_bars() * 3)
    out: list[dict] = []
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT * FROM trades WHERE {_TRADES_FOR_STRATEGY_SQL} "
            "AND +status IN ('OPEN','CLOSED') ORDER BY opened_at DESC LIMIT ?",
            (strat_id, strat_id, int(_cap)),
        ).fetchall()
    for r in rows:
        row = dict(r)
        sd = parse_trade_signal_data(row.get("signal_data"))
        is_open = str(row.get("status") or "").upper() == "OPEN"
        kref = sd.get("kernel_entry_time")
        if kref:
            out.append({
                "direction": str(row.get("direction") or "long").strip().lower(),
                "entry_time": str(kref),
                "status": "open" if is_open else "closed",
                "_row": row,
            })
        elif is_open:
            # Orphan OPEN trade (legacy / non-kernel / data-drift): no kernel_entry_time,
            # so it never matched the reconciler before and could be held forever. Surface
            # it (with its real entry timestamp) so the reconciler can ADOPT it (if the
            # kernel still holds that direction) or CONVERGE-CLOSE it (if the kernel is
            # flat). Skip operator-controlled positions — those are never auto-managed.
            if sd.get("manual_pause") or str(sd.get("source") or "").strip().lower() == "manual":
                continue
            entry_ref = sd.get("entry_time") or row.get("opened_at") or row.get("created_at") or ""
            out.append({
                "direction": str(row.get("direction") or "long").strip().lower(),
                "entry_time": str(entry_ref),
                "status": "open",
                "_row": row,
                "_orphan": True,
            })
        # CLOSED without kernel_entry_time → irrelevant to the kernel view; skip.
    return out


def _kernel_trade_exists(strat_id: str, direction: str, kernel_entry_time: str, *, asset: str | None = None) -> bool:
    """True if ANY recorded trade (open or closed) already carries this ``kernel_entry_time``
    for this strategy+direction. An UNCAPPED existence check (independent of the reconciler
    snapshot's row cap) used to dedupe backfills, so the same kernel round-trip can never be
    re-recorded twice. Fails open (returns False) on a query hiccup — the snapshot cap above
    is sized to make a genuine miss impossible, so this is belt-and-suspenders."""
    try:
        sql = (
            f"SELECT 1 FROM trades WHERE {_TRADES_FOR_STRATEGY_SQL} "
            "AND lower(COALESCE(direction, 'long')) = ? "
            "AND json_extract(signal_data, '$.kernel_entry_time') = ?"
        )
        args: list = [strat_id, strat_id, str(direction or "long").strip().lower(), str(kernel_entry_time)]
        if asset:
            # A container's legs share the candle grid: the same entry bar on two
            # coins is two trades.
            sql += " AND UPPER(COALESCE(asset, '')) = ?"
            args.append(str(asset).strip().upper())
        with get_db() as conn:
            hit = conn.execute(sql + " LIMIT 1", tuple(args)).fetchone()
        return hit is not None
    except Exception:
        return False


def _kernel_open_paper_trade(strat_id: str, strat: dict, action, *, sizing_equity: float, leverage: float,
                             current_price: float | None = None, current_time: str | None = None,
                             opened_ids: list[str] | None = None) -> str | None:
    from forven.strategies import sizing as _sizing

    p = dict(strat.get("params") or {})
    asset = str(strat.get("asset") or "")
    direction = action.direction
    pos, kernel_entry_price, late = _kernel_entry_geometry(strat, action, current_price)
    # LATE "hop-in": the kernel has held this position since before the recording window
    # (a still-active signal we missed while off). Open it at the CURRENT price/time and
    # re-anchor the stop/target to that price, PRESERVING the kernel position's risk
    # geometry (stop/target distance as a fraction of entry) so the 1%-risk sizing still
    # holds at the late entry. Otherwise: faithful open at the kernel's own entry.
    if late:
        entry_price = float(current_price)
        stop_price = pos.get("stop_price")
        target_price = pos.get("target_price")
        opened_at_val = str(current_time) if current_time else action.entry_time
    else:
        entry_price = kernel_entry_price
        stop_price = pos.get("stop_price")
        target_price = pos.get("target_price")
        opened_at_val = action.entry_time
    if entry_price <= 0 or not asset:
        return None
    size_fraction = _kernel_entry_fraction(strat_id, strat, pos, float(sizing_equity), leverage)
    units = _sizing.position_units(
        equity=float(sizing_equity), size_fraction=size_fraction,
        leverage=leverage, entry_price=entry_price,
    )
    if units <= 0:
        return None
    alloc_risk = (
        _coerce_positive_float((p.get("execution_profile") or {}).get("risk_per_trade"))
        or min(float(size_fraction), 1.0)
    )
    # Entry-leg fee at open (fee_bps on the entry notional) so the position shows its
    # fee immediately, like an exchange fill. The close overwrites both legs with the
    # close-time breakdown; this stamp is display-only (the drag is charged at close).
    assumptions = _kernel_execution_assumptions(strat)
    _fee_bps_open = float(assumptions["fee_bps"])
    signal_data = {
        "execution_assumptions": assumptions,
        "validation_result_id": (strat.get("execution_contract") or {}).get("result_id"),
        "validation_timeframe": (strat.get("execution_contract") or {}).get("timeframe"),
        "validation_asset": (strat.get("execution_contract") or {}).get("asset"),
        "validation_engine": (strat.get("execution_contract") or {}).get("engine_version"),
        "validation_params_hash": (strat.get("execution_contract") or {}).get("params_hash"),
        "kernel_managed": True,
        # Match key is ALWAYS the kernel's historical entry_time, even for a late hop-in,
        # so the next scan reconciles it as a REFRESH of the still-held kernel position.
        "kernel_entry_time": action.entry_time,
        "kernel_entry_bar": int(pos.get("entry_bar") or 0),
        "kernel_size_fraction": float(size_fraction),
        "kernel_requested_size_fraction": float(pos.get("requested_size_fraction", pos.get("size_fraction")) or 0.0),
        "kernel_backtest_size_fraction": None if getattr(action, "pending", False) else _coerce_positive_float(
            pos.get("backtest_size_fraction", pos.get("size_fraction")),
        ),
        "kernel_equity_at_entry": float(sizing_equity),
        "fee_bps": _fee_bps_open,
        "entry_fee_usd": round((_fee_bps_open / 10000.0) * float(sizing_equity) * float(leverage) * float(size_fraction), 6),
        "kernel_regime": pos.get("regime"),
        "price": entry_price,
        "direction": direction,
        "stop_loss": stop_price,
        "stop_loss_price": stop_price,
        "initial_stop_price": stop_price,
        "take_profit": target_price,
        "take_profit_price": target_price,
        "source": "scanner.kernel" if not late else "scanner.kernel.fill_now",
        # Tag late hop-ins so the close path keeps the entry-based PnL (the recorded entry
        # differs from the kernel's historical entry) and the refresh path leaves the
        # re-anchored stop/target alone.
        "late_entry": late,
        "kernel_historical_entry_price": (pos.get("expected_entry_price") if getattr(action, "pending", False)
                                          else round(kernel_entry_price, 8) if late else None),
        "expected_entry_price": (pos.get("expected_entry_price") if getattr(action, "pending", False) else kernel_entry_price),
        "entry_reference_unavailable": bool(getattr(action, "pending", False) and pos.get("expected_entry_price") is None),
        "pending_entry": bool(getattr(action, "pending", False)),
        "sizing": {
            "method": "kernel", "size_fraction": round(float(size_fraction), 8),
            "units": units, "portfolio_equity": round(float(sizing_equity), 4),
            "leverage": leverage, "mirror_sized": True,
        },
    }
    if strat.get("paper_test_simulation"):
        signal_data["paper_test_simulation"] = True
    if strat.get("container_coins"):
        # One leg of a multi-coin container: sized on this share of the strategy's
        # equity, which the gates use to pool its record per day (forven.multi_coin).
        signal_data["container_weight"] = float(strat.get("container_weight") or 1.0)
        signal_data["container_coins"] = list(strat["container_coins"])
    try:
        trade_id = _open_trade_db(
            strat_id, asset, direction, entry_price, units,
            float(alloc_risk), float(leverage), signal_data, execution_type="paper",
            opened_at=opened_at_val,  # late hop-in: current bar time; else the kernel entry-BAR time
        )
    except CrossStrategyDuplicateSignal as dup_exc:
        # PORT-DEDUP-1: another strategy already recorded this identical bet
        # inside the dedup window — skip the clone leg, keep the kernel loop
        # alive. log_activity (not just log): with min_paper_trades armed,
        # censored opens are promotion evidence someone will ask about.
        log.warning("[%s] kernel paper: %s", strat_id, dup_exc)
        log_activity(
            "warning", "scanner",
            f"Cross-strategy duplicate signal blocked for {strat_id} {asset} "
            f"{direction}: {dup_exc.blocking_strategy} already recorded "
            f"{dup_exc.blocking_trade_id} within {int(dup_exc.window_seconds)}s "
            "(PORT-DEDUP-1).",
        )
        return None
    except sqlite3.IntegrityError:
        # A position for this strategy/asset/direction is already OPEN (the unique-open
        # partial index). Don't crash the scan loop and drop the cycle — the existing
        # position stands; skip this duplicate open. (Mirrors the live opener's guard.)
        log.warning("[%s] kernel paper: duplicate open blocked for %s %s (already open)", strat_id, asset, direction)
        return None
    try:
        register(trade_id, asset, direction, strat_id, float(alloc_risk), entry_price, execution_type="paper")
    except Exception:
        pass
    # Expected-vs-actual: the backtest-EXPECTED entry is the kernel's historical
    # next-bar-open (kernel_entry_price), NOT the recorded fill — passing the fill
    # as its own reference (the old behavior) made paper skew 0 by construction.
    # A fill-now hop-in's entry_slippage_bps now records the real lag skew; a
    # faithful open fills AT the expected price, so its 0 is a true measurement.
    _update_trade_fill(
        trade_id=trade_id, fill_price=entry_price, fill_kind="entry",
        signal_price=kernel_entry_price if kernel_entry_price > 0 else entry_price,
        mark_price=entry_price,
    )
    if opened_ids is not None:
        opened_ids.append(trade_id)
    return f"KERNEL-OPEN{' (fill-now)' if late else ''} {asset} {direction} @ {entry_price:.6g} size={units}"


def _paper_holding_funding(
    df: pd.DataFrame | None, asset: str, start: pd.Timestamp, end: pd.Timestamp, hours: float,
    evidence: dict | None = None,
) -> tuple[float, bool]:
    """Return the observed unit cost on the real [fill, close) interval and whether it is complete."""
    from forven.strategies.funding import align_funding, funding_intervals

    if start == end:
        return 0., True
    if end < start or pd.isna(start) or pd.isna(end) or not math.isfinite(hours) or hours <= 0:
        return 0., False
    available = df is not None and not df.empty and "funding_rate" in df
    integrated = available and ("_funding_accrued_prior" in df or "_funding_covered_hours_prior" in df)
    if available:
        index = pd.to_datetime(df.index, utc=True)
        if not index.is_unique or not index.is_monotonic_increasing:
            return 0., False
        if integrated and start in index and end in index:
            charges, valid = funding_intervals(df, hours)
            span = (index >= start) & (index < end)
            if evidence is not None:
                evidence.update(bar_timestamps_ms=[t.value // 1_000_000 for t in index[span]])
            return float(charges[span].sum()), bool(valid[span].all()) and int(span.sum()) * pd.Timedelta(hours=hours) == end - start
        if not integrated:
            # Legacy frames have one per-hour observation per bar. Charge
            # only the actual overlap and never fill a missing bar.
            rates = pd.to_numeric(df["funding_rate"], errors="coerce").to_numpy(dtype=float, na_value=np.nan)
            step = pd.Timedelta(hours=hours)
            if evidence is not None:
                evidence.update(method="hourly_rate_bars", bar_timestamps_ms=[
                    t.value // 1_000_000 for t in index if t < end and t+step > start])
            cursor, charge, complete = start, 0., True
            for t, rate in zip(index, rates):
                left, right = max(t, start), min(t + step, end)
                if right <= left:
                    continue
                if left < cursor:
                    return 0., False
                if not np.isfinite(rate):
                    complete = False
                else:
                    charge += rate * ((right - left) / pd.Timedelta(hours=1))
                complete = complete and left == cursor
                cursor = right
            return float(charge), complete and cursor == end

    # A partial candle can contain multiple rates. Read the original
    # settlement timestamps locally, without a download or market order.
    if asset:
        from forven.strategies.backtest import _offline_example_series

        records, _, limit = _offline_example_series(asset, start.value // 1_000_000, end.value // 1_000_000)
        if evidence is not None:
            from forven.funding_observations import fingerprint

            evidence.update(method="local_prints", settlement_timestamps_ms=[int(t) for t, _ in records],
                            prints_digest=fingerprint(records), max_interval_hours=limit.total_seconds() / 3600)
            if not records:
                evidence["reason"] = "no_local_prints"
        if records:
            stamps, values = zip(*records)
            prints = pd.Series(values, index=pd.to_datetime(stamps, unit="ms", utc=True))
            frame = align_funding(pd.DatetimeIndex([start, end]), prints, limit)
            charges, valid = funding_intervals(frame, (end - start) / pd.Timedelta(hours=1))
            return float(charges[0]), bool(valid[0])
    if integrated:
        # Retain measured full intervals for risk accounting. The partial
        # fill remains unresolved until the missing evidence is reconciled.
        charges, _ = funding_intervals(df, hours)
        span = (index >= start) & (index + pd.Timedelta(hours=hours) <= end)
        return float(charges[span].sum()), False
    return 0., False


def _late_trade_funding(
    df: pd.DataFrame | None, direction: str, opened_at: object, closed_at: object,
    leverage: float, size_fraction: float, timeframe: str, *, asset: str = "", evidence: dict | None = None,
) -> tuple[float, bool]:
    """Funding in equity units, using the observed fill dates even for a delayed entry."""
    from forven.strategies.backtest import _hours_per_bar

    try:
        start, end = pd.to_datetime([opened_at, closed_at], utc=True, format="mixed")
        cost, complete = _paper_holding_funding(df, asset, start, end, _hours_per_bar(timeframe), evidence)
        if evidence is not None and not complete:
            evidence.setdefault("reason", "incomplete_interval")
        sign = 1.0 if str(direction).strip().lower() == "long" else -1.0
        gain = -sign * cost * max(float(leverage), 0.0) * max(float(size_fraction), 0.0)
        if math.isfinite(gain):
            return gain, complete
    except Exception:
        if evidence is not None:
            evidence["reason"] = "measurement_error"
        log.debug("Could not measure paper funding for %s", asset, exc_info=True)
    # Missing funding must never prevent closing a position.
    return 0., False


def _late_trade_funding_pct(
    df: pd.DataFrame | None, direction: str, opened_at: object, closed_at: object,
    leverage: float, size_fraction: float, timeframe: str,
) -> float:
    """Compatibility view for callers that only display the measured amount."""
    return round(_late_trade_funding(df, direction, opened_at, closed_at, leverage, size_fraction, timeframe)[0], 6)


def _price_exit_bar_close_stamp(exit_time_value, timeframe: str) -> str | None:
    """Bar-CLOSE stamp for an intrabar PRICE exit (stop/TP/trailing).

    The kernel's exit_time is the breach bar's index LABEL — its OPEN time. A price
    level is touched mid-bar, so stamping the label backdates the close to before the
    touch was even possible (E0010: TP touched ~10:45Z, stamped 10:00Z). The earliest
    moment the engine can know an intrabar breach from closed candles is the bar's
    CLOSE — label + bar duration. None when the label won't parse (caller keeps the
    raw label rather than dropping the stamp)."""
    dt = _parse_iso_ts(exit_time_value)
    if dt is None:
        return None
    try:
        from forven.strategies.backtest import _hours_per_bar

        hours = float(_hours_per_bar(str(timeframe or "1h")))
    except Exception:
        hours = 1.0
    from datetime import timedelta

    return (dt + timedelta(hours=hours)).isoformat()


def _kernel_close_recorded(
    strat_id: str, strat: dict, row: dict, trade: dict, direction: str,
    *, closed_at_override: str | None = None,
    current_price: float | None = None, current_time: str | None = None,
    funding_df: "pd.DataFrame | None" = None, timeframe: str | None = None,
    pending: bool = False, mark_fill: bool = False,
) -> str | None:
    trade_id = str(row.get("id"))
    sd = parse_trade_signal_data(row.get("signal_data"))
    # This is a paper-only writer. A price from a different replay is
    # never an exit for this row. Its own leg remains independently managed.
    if (str(row.get("execution_type") or "paper").lower() != "paper"
            or (row.get("strategy_id") and row["strategy_id"] != strat_id)
            or (row.get("direction") and row["direction"].lower() != direction.lower())
            or (strat.get("asset") and str(row.get("asset") or "").upper() != str(strat["asset"]).upper())):
        log.error("Paper close identity mismatch for %s on %s", trade_id, strat_id)
        return None
    late = bool(sd.get("late_entry"))
    exit_price = float(trade.get("exit_price") or 0.0)
    # Backtest-EXPECTED exit (the kernel's own fill), captured BEFORE the fill-now
    # override below so exit_slippage_bps measures expected-vs-actual, not fill-vs-fill.
    # A mark-watcher close may carry a separate expected level (expected_exit_price)
    # when its actual fill diverged from the armed level.
    kernel_exit_price = _coerce_positive_float(trade.get("expected_exit_price")) or exit_price
    if "exit_reference_unavailable" in trade:
        _update_trade_signal_data(trade_id, {
            "exit_reference_unavailable": trade["exit_reference_unavailable"],
            "expected_exit_price": trade.get("expected_exit_price"),
        })
    pnl_pct_net = float(trade.get("pnl_pct") or 0.0)  # kernel net, equity-fraction
    equity_at_entry = _coerce_positive_float(sd.get("kernel_equity_at_entry")) or _PAPER_SANDBOX_INITIAL_CAPITAL
    pnl_usd = round(float(equity_at_entry) * pnl_pct_net, 4)
    exit_reason = str(trade.get("exit_reason") or "signal")
    # FILL-NOW exit: a late hop-in's SIGNAL/time-stop exit is a decision the kernel just
    # made on the most-recently-closed bar — fill it at the CURRENT mark/time, exactly like
    # its fill-now ENTRY, instead of the kernel's historical exit-bar price (which can be
    # delayed up to ~1 bar by the backtest's own fill convention). A PENDING (signal-bar-
    # close) exit is by construction such a decision, whatever the row's provenance. PRICE
    # exits (stop/target/trailing) are excluded: those are owned by the re-anchored intrabar
    # monitor (_kernel_handle_late_entry_exits), which already fills realistically
    # bar-by-bar and never passes current_price here.
    fresh_exit = (
        (late or pending) and exit_reason not in _KERNEL_PRICE_EXIT_REASONS
        and current_price is not None and float(current_price) > 0
    )
    if fresh_exit:
        exit_price = float(current_price)
    _update_trade_fill(
        trade_id=trade_id, fill_price=exit_price, fill_kind="exit",
        signal_price=kernel_exit_price if kernel_exit_price > 0 else exit_price,
        # A mark-fill close fills at the LEVEL while the venue mark is the tick that
        # touched it — record the real mark so the lag/slippage split stays honest.
        mark_price=float(current_price) if (mark_fill and current_price) else exit_price,
    )
    # closed_at = when the trade really closed. For a SIGNAL/time-stop exit the kernel's
    # exit_time (bar label) IS the fill moment (market-on-open fills at the label). For a
    # PRICE exit (stop/TP/trailing) the breach is INTRABAR — the label backdates it to the
    # bar OPEN, before the level was even touched — so stamp the bar CLOSE instead.
    # closed_at_override clamps it (used when a fill-now exit lands at/before the fill time)
    # so the trade is never negative-duration while still realizing the kernel exit PRICE.
    _exit_time = trade.get("exit_time")
    _closed_at = str(_exit_time).replace(" ", "T") if _exit_time else None
    if _closed_at and not mark_fill and exit_reason in _KERNEL_PRICE_EXIT_REASONS:
        _resolved_tf = timeframe or str(
            strat.get("timeframe") or (strat.get("params") or {}).get("timeframe") or "1h"
        ).strip().lower() or "1h"
        _closed_at = _price_exit_bar_close_stamp(_exit_time, _resolved_tf) or _closed_at
    if (fresh_exit or mark_fill) and current_time:
        # mark_fill: the daemon's tick watcher saw the level touched NOW — the stamp is
        # the touch moment itself, exactly like a real resting order's fill time.
        _closed_at = str(current_time).replace(" ", "T")
    if closed_at_override:
        _closed_at = str(closed_at_override).replace(" ", "T")
    if late or pending or mark_fill or sd.get("kernel_managed"):
        # FILL-NOW entry: the recorded entry is the current-mark fill price, NOT the kernel's
        # historical entry — so the kernel's historical-entry pnl_pct does NOT describe this
        # position (a PENDING close likewise has no kernel pnl at all — the kernel hasn't
        # exited yet). Recompute the NET equity-fraction PnL from OUR actual entry, using the
        # kernel's own convention ((price_return*sign*lev - round_trip_drag) * size_fraction),
        # and write it equity-fraction-flagged via pnl_override so this close is COUNTED by the
        # promotion gate (which filters on pnl_is_equity_fraction). Omitting the flag — as the
        # old late path did — would silently drop EVERY fill-now close from the gate, leaving
        # nothing to promote on. One atomic close stamps the kernel exit-bar time.
        _our_entry = _coerce_positive_float(
            row.get("fill_entry_price") or row.get("entry_price") or row.get("signal_entry_price")
        ) or 0.0
        _lev = float(row.get("leverage") or 1.0)
        _sgn = 1.0 if str(direction).strip().lower() == "long" else -1.0
        _units = _coerce_positive_float(row.get("size")) or 0.0
        # New kernel rows carry sizing metadata and must account from the
        # confirmed units.  Older paper rows only persisted the kernel fraction;
        # retain that accepted value when no sizing snapshot exists.
        if any(key in sd for key in ("sizing", "sizing_filled_units", "sizing_submitted_units")):
            _size_frac = (_units * _our_entry / (equity_at_entry * _lev)
                          if equity_at_entry > 0 and _lev > 0 else 0.0)
        else:
            _size_frac = _coerce_positive_float(sd.get("kernel_size_fraction")) or (
                _units * _our_entry / (equity_at_entry * _lev)
                if equity_at_entry > 0 and _lev > 0 else 0.0
            )
        assumptions = _recorded_execution_assumptions(strat, sd)
        _fee_bps = float(assumptions["fee_bps"])
        _slip_bps = float(assumptions["slippage_bps"])
        _drag_at_entry = 2.0 * (_fee_bps + _slip_bps) / 10000.0 * max(_lev, 0.0)
        _exit_notional_ratio = (exit_price / _our_entry) if _our_entry > 0 else 1.0
        _drag = _drag_at_entry * 0.5 * (1.0 + _exit_notional_ratio)
        # Funding over the ACTUAL holding window — the kernel's own funding pass
        # (_apply_funding_to_trades) only covers a FAITHFUL trade's historical bar range,
        # which doesn't describe a fill-now position's real (current-mark) entry/exit.
        _funding_pct = 0.0
        _funding_complete = True
        from forven.funding_observations import observation
        from forven.market_data import resolve_market_data_source

        _funding_asset = str(row.get("asset") or strat.get("asset") or "")
        evidence = observation(row.get("opened_at"), _closed_at, _funding_asset)
        if assumptions["include_funding"]:
            evidence["venue"] = resolve_market_data_source()
            if not (late or pending or mark_fill) and trade.get("funding_applied"):
                evidence["method"] = "kernel_aggregate"
                evidence["timestamps_available"] = False
                _kernel_fraction = float(trade.get("size_fraction_raw", trade.get("size_fraction")) or 0)
                _funding_complete = trade.get("funding_complete") is True and _kernel_fraction > 0
                _funding_pct = (float(trade.get("funding_cost_pct_raw", trade.get("funding_cost_pct")) or 0)
                                * _size_frac / _kernel_fraction if _kernel_fraction > 0 else 0.0)
            else:
                _funding_pct, _funding_complete = _late_trade_funding(
                    funding_df, direction, row.get("opened_at"), _closed_at, _lev, _size_frac,
                    timeframe or "1h", asset=_funding_asset, evidence=evidence,
                )
        else:
            evidence["method"] = "disabled"
        evidence.setdefault("reason", "covered" if _funding_complete else "incomplete_kernel_interval")
        if _our_entry > 0:
            _pnl_eq = (((exit_price - _our_entry) / _our_entry) * _sgn * _lev - _drag) * _size_frac + _funding_pct
        else:
            _pnl_eq = 0.0
        _pnl_usd_eq = round(float(equity_at_entry) * _pnl_eq, 4)
        close_trade_record(
            # signal_exit_price = the backtest-EXPECTED exit; the actual fill-now
            # exit is carried by exit_price/fill_exit_price (which win the close's
            # price resolution), so PnL is unchanged and the skew columns survive.
            trade_id, signal_exit_price=kernel_exit_price if kernel_exit_price > 0 else exit_price,
            exit_price=exit_price,
            close_reason=exit_reason,
            close_price_source="mark_watcher" if mark_fill else "kernel",
            closed_at=_closed_at,
            extra_signal_data={
                "kernel_exit_time": trade.get("exit_time"), "kernel_managed": bool(sd.get("kernel_managed", True)),
                "close_fill_now": fresh_exit, "close_mark_fill": mark_fill,
                "funding_cost_pct": _funding_pct,
                "funding_complete": _funding_complete,
                "funding_evidence": evidence,
                # Itemize the costs the net _pnl_eq already charged (drag + funding)
                # so reporting can show paper fees/slippage/funding, not a bare net.
                **_kernel_cost_breakdown_usd(
                    equity_at_entry=equity_at_entry, leverage=_lev, size_fraction=_size_frac,
                    fee_bps=_fee_bps, slippage_bps=_slip_bps,
                    funding_gain_pct=_funding_pct, net_pnl_usd=_pnl_usd_eq,
                    exit_notional_ratio=_exit_notional_ratio,
                ),
            },
            pnl_override={
                "pnl_pct": round(_pnl_eq, 8), "net_pnl_pct": round(_pnl_eq, 8),
                "pnl_usd": _pnl_usd_eq, "equity_fraction": True,
            },
        )
        if mark_fill:
            _tag = "mark-fill"
        elif fresh_exit:
            _tag = "fill-now"
        elif late:
            _tag = "fill-now entry, historical exit"
        else:
            _tag = "recorded units"
        return f"KERNEL-CLOSE ({_tag}) {strat.get('asset')} {direction} @ {exit_price:.6g} pnl={_pnl_eq * 100:.2f}% ({exit_reason})"
    # Faithful kernel trade: write the kernel's NET equity-fraction values (the kernel
    # pnl_pct is net-of-drag, size-scaled equity impact — close_trade_record's own pnl is a
    # gross MARGIN return). DB-1 / SCANAPPLY-2 + PROMOTION-GATE-PARITY-2/3: pass them via
    # pnl_override so close_trade_record writes status=CLOSED + pnl/pnl_pct/net_pnl_pct/
    # pnl_usd + closed_at + the pnl_is_equity_fraction flag in ONE atomic transaction (no
    # separate override UPDATE that a crash could tear, leaving a wrong-scale unflagged row).
    # Itemize the drag/funding the kernel already netted out of pnl_pct: the same
    # backtest_* settings drove this scan's simulate() call, size_fraction_raw is the
    # exact fraction the price/funding legs used, and funding_cost_pct is the kernel's
    # gain-positive funding term (_apply_funding_to_trades).
    assumptions = _recorded_execution_assumptions(strat, sd)
    _fee_bps_f = float(assumptions["fee_bps"])
    _slip_bps_f = float(assumptions["slippage_bps"])
    _size_frac_f = (
        _coerce_positive_float(trade.get("size_fraction_raw"))
        or _coerce_positive_float(trade.get("size_fraction"))
        or _coerce_positive_float(sd.get("kernel_size_fraction"))
        or 1.0
    )
    close_trade_record(
        trade_id, signal_exit_price=exit_price, exit_price=exit_price,
        close_reason=exit_reason, close_price_source="kernel", closed_at=_closed_at,
        extra_signal_data={
            "kernel_exit_time": trade.get("exit_time"), "kernel_managed": True,
            "funding_complete": not assumptions["include_funding"] or trade.get("funding_complete") is True,
            **_kernel_cost_breakdown_usd(
                equity_at_entry=equity_at_entry,
                leverage=float(row.get("leverage") or 1.0),
                size_fraction=_size_frac_f,
                fee_bps=_fee_bps_f, slippage_bps=_slip_bps_f,
                funding_gain_pct=float(trade.get("funding_cost_pct") or 0.0),
                net_pnl_usd=pnl_usd,
                exit_notional_ratio=(exit_price / float(trade.get("entry_price") or exit_price)),
            ),
        },
        pnl_override={
            "pnl_pct": round(pnl_pct_net, 8), "net_pnl_pct": round(pnl_pct_net, 8),
            "pnl_usd": pnl_usd, "equity_fraction": True,
        },
    )
    return f"KERNEL-CLOSE {strat.get('asset')} {direction} @ {exit_price:.6g} pnl={pnl_pct_net * 100:.2f}% ({exit_reason})"


def _kernel_close_paper_trade(
    strat_id: str, strat: dict, action,
    *, current_price: float | None = None, current_time: str | None = None,
    funding_df: "pd.DataFrame | None" = None, timeframe: str | None = None,
) -> str | None:
    trade = action.trade or {}
    pending = bool(getattr(action, "pending", False))
    if action.recorded and action.recorded.get("_row"):
        row = action.recorded["_row"]
        sd = parse_trade_signal_data(row.get("signal_data"))
        if sd.get("manual_pause"):
            # MANUAL-1: a manually PAUSED kernel position is detached from auto-management;
            # the reconciler must not auto-close it (the operator closes it manually, and a
            # partial-close while paused must not be re-closed at full size = double-count).
            return None
        if sd.get("late_entry"):
            # A replay price exit may precede our fill or belong to its partial
            # bar. Only the monitor can establish a post-fill breach against the
            # re-anchored levels. Check ownership BEFORE the signal/time clamp.
            # Trailing-only positions without a replacement level still need
            # their kernel exit. Never change the live close path here.
            if str(trade.get("exit_reason") or "") in _KERNEL_PRICE_EXIT_REASONS and any(
                _coerce_positive_float(sd.get(key)) is not None
                for key in ("stop_loss_price", "take_profit_price")
            ):
                return None
            # The kernel's signal/time exit lands AT/BEFORE our fill-now entry: the signal
            # round-tripped within the bar we filled into. We must NOT stamp closed_at <=
            # opened_at (a backwards, negative-duration trade). The OLD code deferred (return
            # None) — but for a fast-exit (≈1-bar-hold) strategy the kernel exit_time is fixed
            # and always ≤ opened_at, so it deferred on EVERY scan FOREVER: the position
            # stranded OPEN and, via the unique-open index, froze the strategy's whole book
            # (no re-entry). Instead, resolve it now — close at the kernel exit PRICE (the move
            # from our fill IS realized, recomputed from our entry in _kernel_close_recorded)
            # but CLAMP closed_at to our fill time so duration is never negative.
            _ex_t, _op_t = _parse_iso_ts(trade.get("exit_time")), _parse_iso_ts(row.get("opened_at"))
            if _ex_t is not None and _op_t is not None and _ex_t <= _op_t:
                return _kernel_close_recorded(
                    strat_id, strat, row, trade, action.direction,
                    closed_at_override=row.get("opened_at"),
                    funding_df=funding_df, timeframe=timeframe, pending=pending,
                )

        return _kernel_close_recorded(
            strat_id, strat, row, trade, action.direction,
            current_price=current_price, current_time=current_time,
            funding_df=funding_df, timeframe=timeframe, pending=pending,
        )
    # Backfill: opened AND closed between scans — record the completed trade. Guard against
    # re-recording one already booked: if ANY trade already carries this kernel_entry_time,
    # it IS recorded (just absent from the capped reconciler snapshot) — skip, so a busy book
    # can't duplicate-count it (and inflate paper equity) on every subsequent scan.
    if _kernel_trade_exists(strat_id, action.direction, action.entry_time, asset=_container_leg_asset(strat)):
        return None
    from forven.strategies.paper_reconcile import ReconcileAction
    sizing_equity = _paper_sizing_equity(strat_id, strat)
    leverage = float((strat.get("execution_contract") or {}).get("leverage") or trade.get("leverage")
                     or (strat.get("params") or {}).get("leverage", 1.0) or 1.0)
    open_pos = {
        "entry_price": trade.get("entry_price"), "entry_bar": trade.get("entry_bar"),
        "size_fraction": trade.get("size_fraction_raw", trade.get("size_fraction")), "regime": trade.get("regime"),
        "stop_price": None, "target_price": None,
    }
    # Sibling coins can open on the same bar and side. A duplicate/refused
    # open must never borrow another leg's row, even on replay after restart.
    opened: list[str] = []
    _kernel_open_paper_trade(strat_id, strat, ReconcileAction("open", action.direction, action.entry_time, position=open_pos),
                             sizing_equity=sizing_equity, leverage=leverage, opened_ids=opened)
    if not opened:
        return None
    with get_db() as conn:
        found = conn.execute(
            f"SELECT * FROM trades WHERE id=? AND {_TRADES_FOR_STRATEGY_SQL} "
            "AND status='OPEN' AND execution_type='paper' AND asset=? AND direction=?",
            (opened[0], strat_id, strat_id, strat["asset"], action.direction),
        ).fetchone()
    if not found or parse_trade_signal_data(found["signal_data"]).get("kernel_entry_time") != action.entry_time:
        return None
    return _kernel_close_recorded(strat_id, strat, dict(found), trade, action.direction,
                                  funding_df=funding_df, timeframe=timeframe)


def _capture_pending_replay_size(action: "ReconcileAction", result: "KernelResult", contract: dict) -> None:
    """A projected entry has no backtest allocation until its fill bar closes."""
    from forven.db import get_db_best_effort
    from forven.transition_evidence import evidence_timestamp

    row = (action.recorded or {}).get("_row") or {}
    sd = parse_trade_signal_data(row.get("signal_data"))
    if (not sd.get("pending_entry") or sd.get("manual_pause")
            or sd.get("kernel_backtest_size_fraction", 0) is not None
            or not contract.get("result_id") or contract["result_id"] != sd.get("validation_result_id")
            or not contract.get("timeframe") or contract["timeframe"] != sd.get("validation_timeframe")):
        return
    # A pending close still has an open position in the completed-bar replay.
    closed = action.kind == "close" and not action.pending
    replay = (action.trade if closed else result.open_positions.get(action.direction)) or {}
    stamp = evidence_timestamp(sd.get("kernel_entry_time"))
    fraction = _coerce_positive_float(replay.get("size_fraction_raw" if closed else "size_fraction"))
    if (not fraction or fraction > 1 or not stamp or stamp != evidence_timestamp(str(replay.get("entry_time")))
            or action.direction != row.get("direction")):
        return
    # Never block an exit or overwrite a simultaneous order update for analytics.
    with get_db_best_effort(timeout_seconds=0.001) as conn:
        conn.execute(
            """UPDATE trades SET signal_data=json_set(signal_data, '$.kernel_backtest_size_fraction', ?)
               WHERE id=? AND status='OPEN' AND execution_type='live' AND signal_data=?""",
            (fraction, row["id"], row["signal_data"]),
        )


def _kernel_refresh_paper_trade(action) -> str | None:
    row = (action.recorded or {}).get("_row")
    if row is None:
        return None
    sd = parse_trade_signal_data(row.get("signal_data"))
    # MANUAL-1: a manually PAUSED kernel position is detached from auto-management —
    # the reconciler must not refresh (or re-stamp) it. Leave it entirely alone.
    if sd.get("manual_pause"):
        return None
    # A late hop-in entered at a DIFFERENT price than the kernel's historical entry, so its
    # stop/target were re-anchored to the hop-in price. The kernel's pos still carries the
    # OLD (historical-entry) levels — don't clobber the re-anchored ones with them; leave
    # the late trade's own SL/TP intact.
    if bool(sd.get("late_entry")):
        return None
    pos = action.position or {}
    updates: dict = {}
    # MANUAL-2: an operator-set SL/TP on a kernel-managed position must be ENFORCED, not
    # silently reverted to the kernel's level by the next refresh. Skip the side(s) the
    # operator owns (stop_loss_source / take_profit_source == 'manual'); still refresh the
    # un-owned side and the orphan-adopt entry stamp.
    if str(sd.get("stop_loss_source") or "").strip().lower() != "manual":
        updates["stop_loss"] = pos.get("stop_price")
        updates["stop_loss_price"] = pos.get("stop_price")
        # The kernel's EFFECTIVE protective level (fixed stop ∨ ratcheted trailing) —
        # persisted so the daemon's mark watcher can arm it like a real resting stop
        # order. The trailing ratchet previously lived only inside scan-time replay
        # (enforced but unpersisted); None clears a stale level when the trail is gone.
        updates["effective_stop_price"] = _kernel_effective_stop(pos, action.direction)
    if str(sd.get("take_profit_source") or "").strip().lower() != "manual":
        updates["take_profit"] = pos.get("target_price")
        updates["take_profit_price"] = pos.get("target_price")
    # When ADOPTING a drifted orphan (its kernel_entry_time no longer matches), stamp
    # the kernel's current entry_time so it reconciles cleanly from now on.
    if (action.recorded or {}).get("_orphan") and action.entry_time:
        updates["kernel_entry_time"] = str(action.entry_time)
    if updates:
        _update_trade_signal_data(str(row.get("id")), updates)
    return None


def _kernel_effective_stop(pos: dict, direction: str) -> float | None:
    """The kernel position's EFFECTIVE protective level right now: the tighter of the
    fixed stop and the ratcheted trailing level (extreme through the last closed bar) —
    the same combination simulate() checks intrabar. This is the level a real resting
    stop order must sit at for the exchange to reproduce the kernel's exit."""
    sign = -1.0 if str(direction or "long").strip().lower() == "short" else 1.0
    eff = _coerce_positive_float(pos.get("stop_price"))
    trail_pct = pos.get("trail_pct")
    extreme = _coerce_positive_float(pos.get("extreme"))
    if trail_pct and extreme:
        trail_level = extreme * (1.0 - sign * float(trail_pct))
        if eff is None:
            eff = trail_level
        else:
            eff = max(eff, trail_level) if sign > 0 else min(eff, trail_level)
    return eff


def _kernel_refresh_live_trade(strat_id: str, action) -> str | None:
    """LIVE-TRAIL-1: mirror the kernel's stop — INCLUDING the ratcheted trailing level —
    onto the LIVE position's resting exchange stop order.

    Before this, only the INITIAL stop/TP became real exchange trigger orders; the
    kernel's trailing stop existed solely inside the scan-time replay, so a live
    reversal through a trailed-up level was only detected a full bar + scan-lag later
    and closed at market from far below it. Each refresh now compares the kernel's
    effective level against the resting stop and, when it has TIGHTENED, replaces the
    exchange order place-before-cancel (never leave the position unprotected on a
    rejected replacement — the old stop stays). Stops are only ever tightened here; a
    manual stop (stop_loss_source='manual') is the operator's and is never touched."""
    row = (action.recorded or {}).get("_row")
    if row is None:
        return None
    sd = parse_trade_signal_data(row.get("signal_data"))
    if sd.get("manual_pause"):
        return None  # MANUAL-1: detached from auto-management
    pos = action.position or {}
    direction = str(row.get("direction") or action.direction or "long").strip().lower()
    sign = -1.0 if direction == "short" else 1.0
    updates: dict = {}
    if str(sd.get("stop_loss_source") or "").strip().lower() != "manual":
        eff = _kernel_effective_stop(pos, direction)
        old = _coerce_positive_float(
            sd.get("stop_loss_price") if sd.get("stop_loss_price") is not None else sd.get("stop_loss")
        )
        # Replace only on a genuine TIGHTENING move (long: up, short: down) beyond float
        # dust — the trailing ratchet moves at most once per closed bar, so this stays a
        # low-rate cancel/replace, never a churn.
        tightened = eff is not None and (
            old is None or (eff - old) * sign > max(abs(old), 1e-9) * 1e-4
        )
        if tightened and sd.get("netting"):
            # NETTING-1: this trade has no resting stop of its own. Forven's mark
            # watcher enforces the level, so the ratchet is a stored value; the
            # coin's disaster stop follows it on the next engine sweep.
            updates.update({
                "stop_loss": float(eff), "stop_loss_price": float(eff), "effective_stop_price": float(eff),
                "stop_loss_source": "kernel_trailing" if pos.get("trail_pct") else "kernel",
                "sl_adjusted_at": get_now().isoformat(),
            })
            try:
                from forven.mark_watcher import invalidate_armed_cache

                invalidate_armed_cache()
            except Exception:
                pass
        elif tightened:
            trade_id = str(row.get("id"))
            asset = str(row.get("asset") or "").strip().upper()
            size = abs(_coerce_positive_float(row.get("size")) or 0.0)
            if asset and size > 0:
                from forven.exchange.hyperliquid import cancel_order, place_protective_stop
                vault = None
                try:
                    vault = _resolve_trade_vault_address(trade_id)
                except Exception:
                    vault = None
                old_oid = sd.get("exchange_stop_order_id")
                new_oid = None
                try:
                    result = place_protective_stop(
                        asset, direction, size, float(eff),
                        testnet=_resolve_hyperliquid_testnet(), vault_address=vault,
                    )
                    if isinstance(result, dict) and not result.get("error"):
                        new_oid = result.get("stop_order_id") or result.get("order_id")
                except Exception as exc:
                    log.warning("[%s] live trailing-stop replace failed for %s (%s); keeping the existing stop",
                                strat_id, asset, exc)
                if new_oid:
                    if old_oid:
                        try:
                            cancel_order(asset, int(old_oid), testnet=_resolve_hyperliquid_testnet(),
                                         vault_address=vault, protective_cleanup=True)
                        except Exception:  # a stale/already-filled order is fine to ignore
                            log.warning("[%s] old stop cancel failed for %s oid=%s", strat_id, asset, old_oid, exc_info=True)
                    updates.update({
                        "stop_loss": float(eff), "stop_loss_price": float(eff),
                        "stop_loss_source": "kernel_trailing" if pos.get("trail_pct") else "kernel",
                        "exchange_stop_order_id": str(new_oid), "sl_adjusted_at": get_now().isoformat(),
                    })
                else:
                    updates["stop_loss_replace_failed"] = True
                    updates["stop_loss_replace_failed_at"] = get_now().isoformat()
    # Display-refresh the un-owned TP side like the paper refresh does (the resting TP
    # order itself is static — placed at open, level never moves).
    if str(sd.get("take_profit_source") or "").strip().lower() != "manual" and pos.get("target_price") is not None:
        updates.setdefault("take_profit", pos.get("target_price"))
        updates.setdefault("take_profit_price", pos.get("target_price"))
    if (action.recorded or {}).get("_orphan") and action.entry_time:
        updates["kernel_entry_time"] = str(action.entry_time)
    if updates:
        _update_trade_signal_data(str(row.get("id")), updates)
    if updates.get("exchange_stop_order_id") or (sd.get("netting") and updates.get("sl_adjusted_at")):
        return f"LIVE-STOP-RATCHET {row.get('asset')} {direction} → {float(updates['stop_loss']):.6g}"
    return None


def _kernel_close_orphan(action, *, last_close: float, last_time: str) -> str | None:
    """Converge-close a recorded OPEN paper trade the kernel can no longer see and is
    now FLAT on — it was opened on a different data source (the HL→Binance switch) or a
    non-kernel path, so the reconciler's (direction, entry_time) match broke and it would
    otherwise be held forever. Closes at the latest bar so paper stops holding a trade the
    strategy/kernel already exited."""
    row = (action.recorded or {}).get("_row")
    if row is None or not last_close or last_close <= 0:
        return None
    # LANE-1: never locally flat-close a LIVE-typed row — the exchange position would
    # survive the local "close" and sit unmanaged. Hold it for operator review.
    if _recorded_row_execution_lane(row) == "live":
        log.warning(
            "KERNEL-CONVERGE: recorded OPEN %s (%s) is live-typed — never flat-closed "
            "locally; held for operator review", row.get("asset"), row.get("id"),
        )
        return None
    # A LATE hop-in is owned by the re-anchored stop/target monitor, never the converge
    # path: flattening it at the last bar would bypass its real (re-anchored) stop and
    # close at an arbitrary current price. Leave it for _kernel_handle_late_entry_exits.
    if parse_trade_signal_data(row.get("signal_data")).get("late_entry"):
        return None
    trade_id = str(row.get("id"))
    direction = str(action.direction or "long")
    close_trade_record(
        trade_id, signal_exit_price=last_close, exit_price=last_close,
        close_reason="reconcile_flat", close_price_source="kernel_converge",
        extra_signal_data={"kernel_converge_exit": True, "kernel_exit_time": last_time},
    )
    return f"KERNEL-CONVERGE-CLOSE {row.get('asset')} {direction} @ {last_close:.6g} (kernel flat)"


def _kernel_close_cross_asset_orphan(row: dict) -> str | None:
    """Flat-close a recorded OPEN PAPER trade whose asset no longer matches the
    strategy's CURRENT asset — a leftover from a symbol/asset flip while a position
    was open (e.g. a pinned-backtest sync in update_strategy_default_params that
    changed the strategy's symbol).

    The reconciler matches only on (direction, entry_time) and never checks asset, so
    it would ADOPT/refresh this stale-asset open against the new asset's kernel
    position — splicing the new asset's stop/target onto the old asset's entry, which
    the UI then mis-values against the new asset's price (the S04545 ETH-entry /
    SOL-stop / fake -95% corruption). We hold these out of reconcile and close them
    FLAT at their OWN entry (PnL 0): the position is a config-flip artifact, so zeroing
    it clears the phantom without inventing a gain or loss.
    """
    trade_id = row.get("id")
    entry_price = _coerce_positive_float(row.get("fill_entry_price")) or _coerce_positive_float(row.get("entry_price"))
    if not trade_id or entry_price is None:
        return None
    # LANE-1: a live-typed row is a REAL position — a local flat-close would strand it
    # on-exchange. Hold it (the live lane's cross-asset branch surfaces these).
    if _recorded_row_execution_lane(row) == "live":
        log.warning(
            "KERNEL-CROSS-ASSET: recorded OPEN %s (%s) is live-typed — never flat-closed "
            "locally; held for operator review", row.get("asset"), trade_id,
        )
        return None
    # A late hop-in is owned by its own re-anchored stop monitor — never auto-flatten it here.
    if parse_trade_signal_data(row.get("signal_data")).get("late_entry"):
        return None
    close_trade_record(
        str(trade_id), signal_exit_price=float(entry_price), exit_price=float(entry_price),
        close_reason="cross_asset_orphan", close_price_source="cross_asset_cleanup",
        extra_signal_data={"cross_asset_orphan": True, "recorded_asset": row.get("asset")},
    )
    return (
        f"KERNEL-CROSS-ASSET-CLOSE {row.get('asset')} (flat @ {float(entry_price):.6g}; "
        "strategy asset changed — phantom cleared)"
    )


def _kernel_handle_manual_exits(strat_id: str, current_price: float, *, asset: str | None = None) -> list[str]:
    """Enforce operator-set ABSOLUTE stop/take-profit on MANUAL positions of a
    kernel-managed strategy.

    The kernel reconciler only manages kernel-opened trades (those carrying
    kernel_entry_time); and because manage_positions_via_kernel short-circuits the
    legacy manage_positions, a manually-opened position would otherwise have its
    manual SL/TP silently ignored. This closes that gap for paper positions
    (manual_pause still detaches a position entirely)."""
    out: list[str] = []
    price = _coerce_positive_float(current_price)
    if price is None:
        return out
    leg = str(asset or "").strip().upper()
    for trade in _get_open_trades(strat_id):
        if leg and str(trade.get("asset") or "").strip().upper() != leg:
            continue  # another coin of a multi-coin container: priced on its own leg
        sd = parse_trade_signal_data(trade.get("signal_data"))
        if sd.get("kernel_managed") or sd.get("manual_pause"):
            continue  # reconciler owns kernel trades; manual_pause = fully detached
        direction = str(trade.get("direction") or "long").strip().lower()
        reason = _manual_price_exit_reason(price, direction, sd)
        if not reason:
            continue
        trade_id = str(trade.get("id"))
        entry_price = _coerce_positive_float(
            trade.get("fill_entry_price") or trade.get("entry_price") or trade.get("signal_entry_price")
        ) or price
        leverage = _coerce_positive_float(trade.get("leverage")) or 1.0
        size = _coerce_positive_float(trade.get("size")) or 0.0
        signed = 1.0 if direction != "short" else -1.0
        pnl_pct = ((price - entry_price) / entry_price) * signed * leverage
        pnl_usd = (price - entry_price) * size * signed  # units embed leverage
        _update_trade_fill(trade_id=trade_id, fill_price=price, fill_kind="exit", signal_price=price)
        _close_trade_db(trade_id, price, pnl_pct, pnl_usd, close_reason=reason)
        out.append(f"MANUAL-{reason.upper()} {trade.get('asset')} @ {price:.6g}")
    return out


def _kernel_handle_late_entry_exits(
    strat_id: str, strat: dict, df: "pd.DataFrame", timeframe: str | None = None,
    *, kernel_result: "KernelResult | None" = None,
) -> list[str]:
    """Enforce a LATE hop-in's RE-ANCHORED stop / take-profit — the live-faithful exit.

    A late hop-in (see late-entry-hop-in) enters at the CURRENT price with its stop and
    target re-anchored to that price (preserving the kernel position's risk-distance so
    1% sizing still holds). But the shared kernel only ever reproduces the HISTORICAL
    position's geometry (its original entry/stop), so it NEVER triggers the hop-in's
    re-anchored levels. Without this, the re-anchored stop is display-only and the trade
    actually rides to the kernel's historical stop — a far larger real loss than the 1%
    the position was sized for.

    This closes that gap exactly as a live resting stop/target would: each scan, check the
    re-anchored levels intrabar against every bar that has CLOSED since the hop-in, filling
    at the FIRST breach (stop checked before target; gap-through fills at the level — the
    same conventions as ``execution_kernel.simulate``). The partial bar we entered during
    is skipped (its path relative to our entry is unknown), matching the engine's
    closed-bars-only philosophy. Retained closed-bar signals and a time stop measured
    from the actual entry also apply after the historical replay becomes flat. The
    first actual price breach or subsequent strategy/time exit wins. Paper-only.
    """
    out: list[str] = []
    if df is None or getattr(df, "empty", True) or len(df) == 0:
        return out
    resolved_timeframe = timeframe or str(
        strat.get("timeframe") or (strat.get("params") or {}).get("timeframe") or "1h"
    ).strip().lower() or "1h"
    try:
        idx = df.index
        opens = df["open"].astype(float)
        highs = df["high"].astype(float)
        lows = df["low"].astype(float)
    except Exception:
        return out

    for trade in _get_open_trades(strat_id):
        sd = parse_trade_signal_data(trade.get("signal_data"))
        if not sd.get("late_entry") or sd.get("manual_pause"):
            continue
        if str(trade.get("execution_type") or "paper").lower() != "paper":
            continue
        if trade.get("asset") and strat.get("asset") and trade["asset"] != strat["asset"]:
            continue
        direction = str(trade.get("direction") or "long").strip().lower()
        is_long = direction != "short"
        stop = _coerce_positive_float(sd.get("stop_loss_price"))
        target = _coerce_positive_float(sd.get("take_profit_price"))
        hop_raw = trade.get("opened_at") or sd.get("opened_at")
        try:
            hop_ts = pd.Timestamp(hop_raw)
            if hop_ts.tzinfo is None:
                hop_ts = hop_ts.tz_localize("UTC")
            mask = (idx > hop_ts).to_numpy() if hasattr(idx > hop_ts, "to_numpy") else (idx > hop_ts)
        except Exception:
            continue
        # Keep the first strategy/time exit even if the historical replay stopped
        # earlier. Its effective time is the next bar's open, never the signal bar.
        bar_delta = pd.Timedelta(seconds=_TIMEFRAME_SECONDS.get(resolved_timeframe, 3600))
        signal_exit_at = None
        signal_reason = "signal"
        if kernel_result is not None:
            for raw in (getattr(kernel_result, "exit_signals", {}) or {}).get(direction, []):
                effective_at = pd.Timestamp(raw) + bar_delta
                if effective_at > hop_ts:
                    signal_exit_at = effective_at
                    break
            time_stop = (getattr(kernel_result, "ec", None) or {}).get("time_stop_bars")
            if time_stop:
                entry_bar = hop_ts.floor(bar_delta)
                deadline = entry_bar + int(time_stop) * bar_delta
                if deadline <= idx[-1] + bar_delta and (signal_exit_at is None or deadline < signal_exit_at):
                    signal_exit_at, signal_reason = deadline, "time_stop"

        sub_opens = opens[mask].to_numpy()
        sub_highs = highs[mask].to_numpy()
        sub_lows = lows[mask].to_numpy()
        sub_idx = idx[mask]

        exit_price: float | None = None
        exit_reason = ""
        exit_time = ""
        for i in range(len(sub_idx)):
            o, h, l = float(sub_opens[i]), float(sub_highs[i]), float(sub_lows[i])
            if signal_exit_at is not None and signal_exit_at <= sub_idx[i]:
                exit_price, exit_reason, exit_time = o, signal_reason, str(signal_exit_at)
                break
            if is_long:
                if stop is not None and l <= stop:
                    exit_price, exit_reason = min(o, stop), "stop_loss"  # gap-through fills at open
                elif target is not None and h >= target:
                    exit_price, exit_reason = target, "take_profit"
            else:
                if stop is not None and h >= stop:
                    exit_price, exit_reason = max(o, stop), "stop_loss"
                elif target is not None and l <= target:
                    exit_price, exit_reason = target, "take_profit"
            if exit_price is not None:
                exit_time = str(sub_idx[i])
                break
        if exit_price is None and signal_exit_at is not None and signal_exit_at <= idx[-1] + bar_delta:
            exit_price, exit_reason, exit_time = float(df["close"].iloc[-1]), signal_reason, str(signal_exit_at)
        if exit_price is None or exit_price <= 0:
            continue

        # Route through the SAME late-close path the reconciler uses (entry-based PnL from
        # the hop-in price, breach-bar CLOSE timestamp — an intrabar breach is only knowable
        # at bar close), passing the re-anchored breach as a synthetic kernel trade.
        # pnl_pct is ignored for late closes (recomputed from entry).
        synthetic = {
            "exit_price": float(exit_price),
            "pnl_pct": 0.0,
            "exit_reason": exit_reason,
            "exit_time": exit_time,
        }
        msg = _kernel_close_recorded(
            strat_id, strat, dict(trade), synthetic, direction,
            funding_df=df, timeframe=resolved_timeframe,
            current_price=(_fill_now_mark(str(strat.get("asset") or trade.get("asset") or ""), float(df["close"].iloc[-1]))
                           if exit_reason not in _KERNEL_PRICE_EXIT_REASONS else None),
            current_time=get_now().isoformat(),
        )
        if msg:
            out.append(msg)
    return out


def _live_kernel_execution_enabled() -> bool:
    """Gate for routing LIVE-stage strategies through the kernel (same decisions as
    paper/backtest, REAL fills).

    Default ON: deployed strategies execute on the SAME validated parity kernel that
    drives the backtest and paper, so live behaviour matches the results the
    promotion gate approved (the legacy engine's entry-timing/exit/PnL conventions
    diverge from the backtest — "achievable backtest returns" requires the kernel).
    Live still trades Hyperliquid TESTNET unless FORVEN_ALLOW_MAINNET=1, so the
    default-on blast radius is testnet-bounded. An operator can set
    live_kernel_execution=false to fall back to the legacy live engine.
    """
    return _scanner_bool_setting("live_kernel_execution", True)


# LANE-1: execution lanes for RECORDED trade rows. An action that targets an
# existing row must follow the ROW's execution_type, not the strategy's current
# stage: a strategy promoted to live with an open paper trade (or demoted to paper
# with an open live one) otherwise gets the wrong applier — a REAL reduce-only
# order fired at a local-only paper row (rejected while the wallet is flat, but
# REDUCING an unrelated real position when one exists), or a real position
# "closed" locally and stranded on the exchange.
_PAPER_LANE_EXECUTION_TYPES = ("paper", "paper_challenger", "simulation")


def _recorded_row_execution_lane(row) -> str | None:
    """'paper' | 'live' for a recorded trade row; None for missing/unknown types
    (legacy rows predate the stamp — those keep the strategy-lane behavior)."""
    if not isinstance(row, dict):
        return None
    exec_type = str(row.get("execution_type") or "").strip().lower()
    if exec_type in _PAPER_LANE_EXECUTION_TYPES:
        return "paper"
    if exec_type == "live":
        return "live"
    return None


def _kernel_action_execution_lane(action) -> str | None:
    rec = getattr(action, "recorded", None)
    row = rec.get("_row") if isinstance(rec, dict) else None
    return _recorded_row_execution_lane(row)


def _kernel_row_dispatch(action, is_live: bool) -> str:
    """'paper' | 'live' | 'hold' — which applier a close/backfill/refresh action gets.

    The row's lane wins over the strategy's lane. The one asymmetry: a live-typed
    row in the PAPER lane is HELD, not closed — the paper lane must never place a
    real order (the paper-test "no real orders" contract), and a local close would
    strand the exchange position, which is strictly worse than holding it for the
    operator."""
    row_lane = _kernel_action_execution_lane(action)
    if row_lane == "paper" and is_live:
        return "paper"
    if row_lane == "live" and not is_live:
        return "hold"
    return "live" if is_live else "paper"


def _is_live_kernel_stage(strat: dict) -> bool:
    stage = str(strat.get("stage") or strat.get("status") or "").strip().lower()
    return stage in ("live", "live_graduated", "deployed") or bool(strat.get("manage_live_exits_only"))


def _kernel_open_live_trade(strat_id: str, strat: dict, action, *, sizing_equity: float, leverage: float,
                            current_price: float | None = None, current_time: str | None = None) -> str | None:
    """Place a REAL Hyperliquid order on a kernel 'open' decision (gated live path).

    The kernel DECIDES (same signal/stop/trailing/time-stop as paper+backtest); the
    EXCHANGE determines the price. Reuses _execute_direct (halt re-assert, leverage,
    market order + resting SL/TP, real avgPx fill) and the can_open safety gate;
    sizes via the kernel's size_fraction off live account equity."""
    from forven.exchange.risk import can_open
    from forven.exchange import books
    from forven.strategies import sizing as _sizing

    asset = str(strat.get("asset") or "")
    stage = str(strat.get("stage") or strat.get("status") or "").strip().lower()
    if strat.get("manage_live_exits_only") or (stage and stage not in {"live", "deployed", "live_graduated"}):
        return f"BLOCKED {asset} open — live admission required. Existing exits stay available."
    if strat.get("execution_identity_error"):
        return f"BLOCKED {asset} open — {strat['execution_identity_error']}"
    if _paper_test_local_execution_for(strat):
        return f"BLOCKED {asset} open — a simulation cannot place a live order."
    direction = action.direction
    pos, kernel_entry_price, _late = _kernel_entry_geometry(strat, action, current_price)
    ref_price = _coerce_positive_float(pos.get("entry_price"))
    if not asset or ref_price is None:
        return None
    # LIQ-2: a coin under the live volume floor can't fill (the order-time
    # guard refuses it). Skip BEFORE recording a trade so the refusal doesn't
    # become a FAILED row that trips the failed-open breaker every hour, and
    # move the strategy back to paper once (forven.live_liquidity).
    from forven import live_liquidity as _live_liq

    _vol = _live_liq.volume_floor(asset, include_pending=True)
    if _vol is not None and _vol["ok"] is None:
        return f"BLOCKED {asset} live — 24h volume unavailable. Check public market data and retry."
    if _vol is not None and _vol["ok"] is False:
        _thin = _live_liq.handle_thin_coin(strat_id, asset, _vol)
        log.warning("[%s] %s", strat_id, _thin)
        return _thin
    # LEV-EXACT-1: the venue only takes whole-number leverage, but there it sets
    # MARGIN, not size. Units below still come from the VALIDATED leverage, so a
    # 1.3x strategy trades its validated notional at 2x exchange margin (see
    # _exchange_margin_leverage); only the liquidation distance moves, checked below.
    exchange_leverage = _exchange_margin_leverage(leverage)
    if exchange_leverage is None:
        return f"BLOCKED {asset} live — validated leverage {leverage} is not a usable leverage"

    # DIRECTION-BOOKS-1 / LIVE-4: route the NEW live position to its direction
    # sub-account (Approach C), exactly like the legacy live path. Books OFF =>
    # ("main", None) => master wallet (unchanged behaviour). Long-only mode skips a
    # short with an operator-facing warning; a dedicated sub-account sizes off ITS
    # balance (fail closed if unreadable, never mis-size off the master wallet); and
    # the M7 cross-book self-trade guard defers an entry that could cross.
    # SLICE-1 provenance for the trade row. `sizing_equity` arriving here is
    # ALREADY this strategy's slice (the caller sliced the master wallet); if a
    # direction book narrows the base below, that call replaces this.
    _live_slice_meta: dict | None = None
    try:
        from forven.exchange.risk import live_cohort_ids as _cohort

        _c = _cohort()
        if _c is not None:
            _live_slice_meta = {
                "cohort_size": max(len(_c), 1),
                "slice_usd": round(float(sizing_equity), 4),
                "base": "master",
            }
    except Exception:  # noqa: BLE001 — provenance only; never block an order on it
        _live_slice_meta = None

    try:
        books_on = books.books_enabled()
        open_book, book_skip_reason = (books.resolve_open_book(direction) if books_on else (None, None))
    except Exception:
        return f"BLOCKED {asset} live — account routing unavailable. Check the direction books."
    if books_on:
        if open_book is None:
            log.warning("[%s] LONG-ONLY: skipping %s live short — %s", strat_id, asset, book_skip_reason)
            _notify_long_only_mode(asset)
            return f"SKIPPED {asset} short — long-only (no short book)"
        _book_addr = books.book_address(open_book)
        if _book_addr:
            # SLICE-BASE-1: mandatory routed-book read, COMBINED-pool sizing
            # base — see _book_sizing_equity.
            _book_eq = _book_sizing_equity(open_book)
            if _book_eq and _book_eq > 0:
                sizing_equity, _book_slice_meta = _live_sizing_slice(_book_eq)
                if sizing_equity is None or sizing_equity <= 0:
                    _why = (
                        f"live capital slice unavailable for the {open_book} book "
                        f"({_book_slice_meta.get('reason') or 'unknown'})"
                    )
                    log.warning("[%s] BLOCKED %s live — %s", strat_id, asset, _why)
                    _notify_live_open_blocked(strat_id, asset, _why, "slice_unavailable")
                    return f"BLOCKED {asset} — {_why}"
                _live_slice_meta = {**_book_slice_meta, "base": "combined_books"}
            else:
                log.warning(
                    "[%s] BLOCKED %s live — could not read %s-book sub-account balance; "
                    "not sizing a real order off the master wallet", strat_id, asset, open_book,
                )
                _notify_live_open_blocked(
                    strat_id, asset,
                    f"{open_book}-book sub-account balance unavailable for sizing (fail closed)",
                    "book_balance_unavailable",
                )
                return f"BLOCKED {asset} live — {open_book}-book balance unavailable for sizing"
        if books.short_book_available():
            _cross, _cross_reason = _opposite_book_would_cross(asset, open_book)
            if _cross:
                log.warning("[%s] DEFERRED %s live — %s", strat_id, asset, _cross_reason)
                return f"SKIPPED {asset} — {_cross_reason}"

    # Keep the live safety gates (kill-switch/daily-halt/one-per-asset/cooldown),
    # scoped to the routed book; size authoritatively from the kernel
    # (enforce_risk_caps=False keeps gates, drops the cap).
    allowed, alloc_risk, why = can_open(asset, direction, strat_id, execution_type="live", book=open_book, enforce_risk_caps=False)
    if not allowed:
        return f"BLOCKED {asset} live — {why}"
    # REGIME-GATE-1 (live lane): direction×regime entry gate, before any sizing
    # or exchange work. Observe mode shadow-logs and falls through.
    _rg_ok, _rg_why = check_direction_regime_gate(
        strat_id, asset, direction,
        ref_price=ref_price,
        kernel_regime=pos.get("regime"),
        execution_type="live",
    )
    if not _rg_ok:
        _notify_live_open_blocked(strat_id, asset, _rg_why, "regime_gate")
        return f"BLOCKED {asset} live — {_rg_why}"
    # The pool may adjust only a verified account and complete open inventory.
    # The prior routed balance is authoritative even when the master is larger.
    from forven import shared_pool as _live_pool

    _dyn_corr_meta: dict | None = None
    _authorized_slice = float(sizing_equity)

    def _review_pool(
        conn: sqlite3.Connection, *, exclude: str | None = None, preflight: tuple[str, str] | None = None,
    ) -> tuple[float, dict]:
        from forven import daemon, live_netting

        testnet = _resolve_hyperliquid_testnet()
        contract = strat.get("execution_contract") or {}
        if contract.get("timeframe") and strat.get("timeframe") and contract["timeframe"] != strat["timeframe"]:
            raise ValueError("candidate_timeframe_changed")
        basis, receipt = _live_pool.reviewed_sizing(
            conn, strat_id, network="testnet" if testnet else "mainnet",
            candidate_asset=asset, candidate_result_id=contract.get("result_id"),
            candidate_timeframe=contract.get("timeframe"),
            account_scope=daemon.account_scope(testnet), book=open_book or "main",
            routed_equity=_book_eq if books_on and _book_addr else None,
            authorized_slice=_authorized_slice, netted=live_netting.active_for(_book_addr if books_on else None),
            exclude_trade_id=exclude, preflight=preflight,
        )
        return float(basis), receipt

    try:
        if _live_pool.pool_active():
            with get_db_best_effort() as _dyn_conn:
                _dyn_conn.execute("BEGIN")
                sizing_equity, _dyn_corr_meta = _review_pool(_dyn_conn)
            _live_slice_meta = {
                **(_live_slice_meta or {}), "slice_usd": round(sizing_equity, 4), "open_corr_sizing": _dyn_corr_meta,
            }
    except Exception as exc:
        log.warning("[%s] Pool sizing unavailable: %s", strat_id, exc)
        return f"BLOCKED {asset} live — cannot verify pool sizing and open inventory"
    size_fraction = _kernel_entry_fraction(strat_id, strat, pos, float(sizing_equity), leverage, execution_type="live")
    # Stage and strategy ceilings are independent upper bounds, applied once.
    from forven import probation as _probation

    _probation_block, probation_scale, probation_meta = _probation.entry_permission(strat_id)
    if _probation_block:
        return f"SKIPPED {asset} live — {_probation_block}"
    full_units = _sizing.position_units(equity=float(sizing_equity), size_fraction=size_fraction, leverage=leverage, entry_price=ref_price)
    requested_fraction = float(pos.get("requested_size_fraction", pos.get("size_fraction")) or 0.0)
    units = stage_ceiling(full_units, probation_scale)
    # SLICE-1: the slice is the default allocation; an operator-typed go-live
    # ceiling is an optional TIGHTER cap and the smaller wins. Clamped, not
    # refused — a ceiling that refuses disables the strategy instead of limiting
    # it, which is exactly how S05665 sat idle for three days.
    from forven.exchange.risk import apply_go_live_ceiling as _apply_ceiling

    _ceiling_clamp = None
    if not _live_pool.pool_active():
        units, _ceiling_clamp = _apply_ceiling(strat_id, units, ref_price)
        if _ceiling_clamp:
            # Re-derive the fraction from the units ACTUALLY placed. kernel_size_fraction
            # is the equity-fraction basis the trade's PnL is computed from, so leaving
            # the pre-clamp value there would overstate a clamped position's returns.
            _eq = float(sizing_equity) or 0.0
            _lev = float(leverage) or 1.0
            if _eq > 0 and _lev > 0 and ref_price > 0:
                size_fraction = max(0.0, min(1.0, (units * float(ref_price)) / (_eq * _lev)))
            log.info(
                "[%s] SLICE-1: %s clamped to the $%.0f go-live ceiling (%.6f -> %.6f units)",
                strat_id, asset, _ceiling_clamp["ceiling_usd"],
                _ceiling_clamp.get("requested_units", 0.0), units,
            )
    if units <= 0:
        return None
    stop_price = pos.get("stop_price")
    target_price = pos.get("target_price")
    kernel_trail_pct = pos.get("trail_pct")
    if stop_price is None and kernel_trail_pct:
        # LIVE-TRAIL-1: a trailing-only profile carries no fixed stop, which the
        # no-stop-no-open guard in _execute_direct would refuse. Its protective level
        # DOES exist — the initial trailing level off the entry — so place the resting
        # stop there; each refresh then ratchets it with the kernel's extreme.
        _sgn = -1.0 if direction == "short" else 1.0
        stop_price = round(float(ref_price) * (1.0 - _sgn * float(kernel_trail_pct)), 8)
    if stop_price is None:
        # Mirror _execute_direct before reserving a trade or a risk slot. A
        # signal exit or time limit cannot protect a resting live position.
        from forven.sim.clock import is_sim_active

        if not is_sim_active():
            _why = "missing protective stop price. Verify and revalidate the execution settings."
            log.warning("[%s] BLOCKED %s live open — %s", strat_id, asset, _why)
            _notify_live_open_blocked(strat_id, asset, _why, "protective_stop_missing")
            return f"BLOCKED {asset} live — {_why}"
    # Use the same trigger tick as the exchange when measuring loss at stop.
    # Rounding an outward stop after the risk clamp would exceed that clamp.
    from forven.exchange import hyperliquid as _hl

    _venue_url = _hl.constants.TESTNET_API_URL if _resolve_hyperliquid_testnet() else _hl.constants.MAINNET_API_URL
    _stop_reference = stop_price
    if stop_price is not None:
        stop_price = _hl.round_to_tick(float(stop_price), asset, _venue_url)
    if target_price is not None:
        target_price = _hl.round_to_tick(float(target_price), asset, _venue_url)
    # LEV-EXACT-1: rounding the venue leverage UP moves liquidation nearer than the
    # kernel modeled at the validated leverage. Hyperliquid's maintenance margin is
    # half the initial margin at the asset's max leverage, and the venue refuses a
    # leverage above that max, so maintenance is at most 1/(2L): an ISOLATED
    # position at L survives at least 1/(2L+1) of adverse move either way. A stop
    # beyond that could be pre-empted by liquidation, so the validated exit might
    # not happen. The bound is venue-agnostic and deliberately conservative (BTC at
    # 2x really liquidates near 49%, not 20%); cross margin is account-wide and not
    # modeled. Integer leverage is untouched: the venue then holds exactly L.
    if stop_price is not None and exchange_leverage > float(leverage) + 1e-9:
        _stop_move = abs(float(ref_price) - float(stop_price)) / float(ref_price)
        _liquidation_move = 1.0 / (2.0 * exchange_leverage + 1.0)
        if _stop_move >= _liquidation_move:
            _why = (
                f"protective stop {_stop_move:.1%} from entry is beyond the ~{_liquidation_move:.1%} "
                f"adverse move that can liquidate the position at {exchange_leverage}x exchange "
                f"margin (validated leverage {float(leverage):g}x rounds up to a whole number)"
            )
            log.warning("[%s] BLOCKED %s live open — %s", strat_id, asset, _why)
            _notify_live_open_blocked(strat_id, asset, _why, "leverage_liquidation")
            return f"BLOCKED {asset} live — {_why}"
    # PORT-1 (precise gate): admission against the ACCOUNT-level budget with this
    # order's actual risk (distance to its stop x units) and notional. Uses the
    # AGGREGATE account equity, not the direction-book slice sizing_equity may have
    # been narrowed to — the budget bounds the whole account. Not skippable by
    # enforce_risk_caps; the coarse total-risk check in can_open covers non-kernel
    # paths, this one owns per-asset / correlated-group net exposure.
    from forven.exchange.risk import check_live_portfolio_budget
    _add_notional = float(units) * float(ref_price)
    if stop_price:
        _add_risk = abs(float(ref_price) - float(stop_price)) * float(units)
    else:
        _add_risk = _add_notional * 0.03  # no stop known — conservative floor (mirrors risk._BUDGET_NO_STOP_RISK_FRAC)
    # LIVE-CLAMP-1: per-trade risk cap at live order entry. Kernel mirror-parity
    # sizing deliberately skips the risk-budget caps (enforce_risk_caps=False
    # above), so nothing else bounds a single order's loss-at-stop as a fraction
    # of real equity — the notional ceiling and aggregate budget bound exposure,
    # not per-trade risk. Scale units down so loss-at-stop <= max_risk_per_trade
    # of REAL account equity; fail closed when the cap or equity can't resolve.
    _real_equity = _coerce_positive_float(_get_real_account_equity())
    try:
        _rc_cap = _coerce_positive_float((get_risk_status().get("limits") or {}).get("max_risk_per_trade"))
    except Exception:
        _rc_cap = None
    if not _rc_cap:
        _rc_cap = _LIVE_PER_TRADE_RISK_CAP_DEFAULT
    if not _real_equity:
        _why = "live per-trade risk clamp cannot resolve real account equity — fail closed"
        log.warning("[%s] BLOCKED %s live open — %s", strat_id, asset, _why)
        _notify_live_open_blocked(strat_id, asset, _why, "risk_clamp_unresolved")
        return f"BLOCKED {asset} live — {_why}"
    _risk_budget_usd = float(_rc_cap) * float(_real_equity)
    _live_clamp_meta = None
    if _add_risk > _risk_budget_usd + 1e-9:
        if _live_pool.pool_active():
            _why = (
                f"per-trade risk exceeded (loss-at-stop ${_add_risk:,.2f} > "
                f"cap ${_risk_budget_usd:,.2f} = {_rc_cap:.2%} of equity; shared pool never trims)"
            )
            log.warning("[%s] BLOCKED %s live open — %s", strat_id, asset, _why)
            _notify_live_open_blocked(strat_id, asset, _why, "risk_cap")
            return f"BLOCKED {asset} live — {_why}"
        _scale = _risk_budget_usd / _add_risk
        _clamped_units = float(units) * _scale
        if _clamped_units <= 0:
            _why = (
                f"per-trade risk clamp reduced size to zero (loss-at-stop "
                f"${_add_risk:,.2f} vs cap ${_risk_budget_usd:,.2f})"
            )
            log.warning("[%s] BLOCKED %s live open — %s", strat_id, asset, _why)
            _notify_live_open_blocked(strat_id, asset, _why, "risk_clamp")
            return f"BLOCKED {asset} live — {_why}"
        _live_clamp_meta = {
            "planned_units": float(units),
            "clamped_units": _clamped_units,
            "loss_at_stop_usd": round(_add_risk, 4),
            "cap_usd": round(_risk_budget_usd, 4),
            "max_risk_per_trade": float(_rc_cap),
        }
        log.warning(
            "[%s] LIVE-CLAMP-1: %s units %.6f -> %.6f (loss-at-stop $%.2f > cap $%.2f = %.2f%% of $%.2f)",
            strat_id, asset, units, _clamped_units, _add_risk, _risk_budget_usd,
            _rc_cap * 100, _real_equity,
        )
        try:
            log_activity(
                "warning", "scanner",
                f"LIVE-CLAMP-1: {asset} ({strat_id}) size clamped to the per-trade "
                f"risk cap ({_rc_cap:.2%} of real equity)",
            )
        except Exception:
            pass
        units = _clamped_units
        _add_notional = float(units) * float(ref_price)
        if stop_price:
            _add_risk = abs(float(ref_price) - float(stop_price)) * float(units)
        else:
            _add_risk = _add_notional * 0.03
    units, _size_reason = _strict_live_size(
        asset, units, full_units, ref_price, probation=probation_meta, venue_url=_venue_url,
        sid=strat_id, side=direction, stop=stop_price, target=target_price, risk_budget_usd=_risk_budget_usd,
    )
    if units is None:
        if probation_meta is not None:
            _probation.record_skip(strat_id, asset, str(_size_reason))
        return f"SKIPPED {asset} live — {_size_reason}"
    _add_notional = units * ref_price
    _add_risk = abs(ref_price - float(stop_price)) * units if stop_price else _add_notional * 0.03
    # BOOK-BUDGET-1: the order draws on ONE wallet — pass the routed book and its
    # balance (sizing_equity was narrowed to exactly that above) so admission is
    # also checked against the wallet's own capacity, not just the aggregate.
    _routed_equity = None
    if books_on and open_book and books.book_address(open_book):
        _routed_equity = _book_account_equity(books.book_address(open_book))
        if not _coerce_positive_float(_routed_equity):
            return f"BLOCKED {asset} live — routed book balance unavailable for admission"
    _proposal = None
    from forven import shared_pool as _pool_policy
    if _venue_url == _hl.constants.MAINNET_API_URL and _pool_policy.pool_active():
        try:
            _worst,_upper=_hl.entry_prices(asset,ref_price,buy=direction=="long",url=_venue_url,stop=stop_price)
            _proposal={"mark_price":_worst,"units":units,"stop_price":stop_price,"target_price":target_price,
                       "size_decimals":_hl._get_sz_decimals(_venue_url).get(asset)}
            _add_notional=units*_upper
            _add_risk=units*abs(_worst-stop_price)
        except Exception:
            return f"BLOCKED {asset} live — cannot verify legal order prices"
    _pb_ok, _pb_why = check_live_portfolio_budget(
        asset, direction, add_risk_usd=_add_risk, add_notional_usd=_add_notional,
        equity=_real_equity,
        book=open_book,
        **({"proposal":_proposal} if _proposal else {}),
        book_equity_usd=_routed_equity,
        leverage=exchange_leverage,
    )
    if not _pb_ok:
        log.warning("[%s] BLOCKED %s live open — %s", strat_id, asset, _pb_why)
        _notify_live_open_blocked(strat_id, asset, _pb_why, "portfolio_budget")
        return f"BLOCKED {asset} live — {_pb_why}"
    # GO-LIVE-1: the per-strategy notional ceiling the operator accepted at the
    # go-live confirmation. One position per asset + asset pinned to the container
    # means this per-order bound IS the strategy's per-asset exposure bound.
    from forven.exchange.risk import check_live_strategy_ceiling
    _cl_ok, _cl_why = check_live_strategy_ceiling(strat_id, _add_notional)
    if not _cl_ok:
        log.warning("[%s] BLOCKED %s live open — %s", strat_id, asset, _cl_why)
        _notify_live_open_blocked(strat_id, asset, _cl_why, "go_live_ceiling")
        return f"BLOCKED {asset} live — {_cl_why}"
    # Every clamp must flow into recorded intent; fills may reduce it again.
    size_fraction = units * ref_price / (float(sizing_equity) * float(leverage))
    risk_pct = _add_risk / float(sizing_equity)
    signal_data = {
        "kernel_managed": True, "kernel_entry_time": action.entry_time,
        "portfolio_signal_bar": action.entry_time,
        "portfolio_timeframe": (strat.get("timeframe") or (strat.get("params") or {}).get("timeframe")
                                or (strat.get("execution_contract") or {}).get("timeframe") or "1h"),
        "validation_result_id": (strat.get("execution_contract") or {}).get("result_id"),
        "validation_timeframe": (strat.get("execution_contract") or {}).get("timeframe"),
        "validation_asset": (strat.get("execution_contract") or {}).get("asset"),
        "validation_engine": (strat.get("execution_contract") or {}).get("engine_version"),
        "validation_params_hash": (strat.get("execution_contract") or {}).get("params_hash"),
        "execution_assumptions": _kernel_execution_assumptions(strat),
        "kernel_requested_size_fraction": requested_fraction,
        "kernel_backtest_size_fraction": None if getattr(action, "pending", False) else _coerce_positive_float(
            pos.get("backtest_size_fraction", pos.get("size_fraction")),
        ),
        "execution_allocation_ratio": (float(size_fraction) / requested_fraction if requested_fraction else None),
        "kernel_size_fraction": float(size_fraction), "kernel_equity_at_entry": float(sizing_equity),
        "sizing_requested_units": _sizing.position_units(equity=float(sizing_equity), size_fraction=requested_fraction,
                                                        leverage=leverage, entry_price=ref_price),
        "sizing_submitted_units": units,
        "sizing_planned_units": units,
        "sizing_reference_price": ref_price,
        "sizing_notional_usd": units * ref_price,
        "sizing_margin_usd": units * ref_price / leverage,
        # LEV-EXACT-1: what the venue actually holds. sizing_* stays the backtest's
        # margin model (notional / validated leverage); these differ only when the
        # validated leverage is fractional and the venue's integer is rounded up.
        "exchange_leverage": exchange_leverage,
        "exchange_margin_usd": units * ref_price / exchange_leverage,
        "sizing_loss_at_stop_usd": _add_risk,
        "sizing_stop_reference_price": _stop_reference,
        "sizing_stop_price": stop_price,
        **({"pool_open_corr_sizing": _dyn_corr_meta} if _dyn_corr_meta else {}),
        "stop_loss": stop_price, "stop_loss_price": stop_price,
        "take_profit": target_price, "take_profit_price": target_price,
        "kernel_trail_pct": float(kernel_trail_pct) if kernel_trail_pct else None,
        "kernel_regime": pos.get("regime"),
        "direction": direction, "source": "scanner.kernel.live",
        "entry_finalization_state": "order_pending",
        "expected_entry_price": pos.get("expected_entry_price") if getattr(action, "pending", False) else kernel_entry_price,
        "entry_reference_unavailable": bool(getattr(action, "pending", False) and pos.get("expected_entry_price") is None),
        "pending_entry": bool(getattr(action, "pending", False)),
    }
    if probation_meta is not None:
        signal_data["probation"] = probation_meta
    if _live_clamp_meta:
        signal_data["live_risk_clamp"] = _live_clamp_meta
    # SLICE-1: record the base this order was sized against. `kernel_equity_at_entry`
    # is now the SLICE, not the account, and it is the PnL basis — without this a
    # reader cannot tell a $166 slice of a $999 account from a $166 account.
    if _live_slice_meta:
        signal_data["live_capital_slice"] = _live_slice_meta
    if _ceiling_clamp:
        signal_data["go_live_ceiling_clamp"] = _ceiling_clamp
    # Pass book only when direction books are active so the books-off path keeps the
    # exact prior signature (book stays NULL = master wallet).
    if _live_entry_already_claimed(strat_id, asset, direction, signal_data, open_book):
        return None
    _open_extra = {"book": open_book} if open_book is not None else {}

    _registered_generation: str | None = None

    def _assert_current_sizing(
        conn: sqlite3.Connection, *, exclude: str | None = None, preflight: tuple[str, str] | None = None,
    ) -> None:
        if _dyn_corr_meta is None:
            return
        expected = _dyn_corr_meta if not exclude else {**_dyn_corr_meta, "generation": _registered_generation}
        try:
            actual_basis, actual_meta = _review_pool(conn, exclude=exclude, preflight=preflight)
            ok, changed = _live_pool.sizing_plan_matches(actual_meta, expected)
            basis_ok = (
                (actual_basis == 0.0 if sizing_equity == 0.0
                 else abs(actual_basis - sizing_equity) / abs(sizing_equity) <= _live_pool.POOL_MTM_MAX_REL_DRIFT)
            )
            if ok and basis_ok:
                return
            if not basis_ok:
                changed.append(f"basis({sizing_equity:.4f}->{actual_basis:.4f})")
            log.warning("[%s] Pool sizing drift rejected before submission: changed=%s", strat_id, changed)
        except Exception as exc:
            log.warning("[%s] Pool sizing recheck failed: %s", strat_id, exc)
        raise _SizingChanged("Pool sizing, exposure or account changed. Re-evaluate before entry.")

    def _create_entry(conn: sqlite3.Connection) -> str:
        _assert_current_sizing(conn)
        return _open_trade_db(
            strat_id, asset, direction, ref_price, units, risk_pct, float(leverage), signal_data,
            execution_type="live", _conn=conn, **_open_extra,
        )

    def _register_entry(tid: str, conn: sqlite3.Connection) -> None:
        nonlocal _registered_generation
        register(tid, asset, direction, strat_id, risk_pct, ref_price, execution_type="live", _conn=conn, **_open_extra)
        if _dyn_corr_meta is not None:
            from forven.portfolio.guards import generation

            _registered_generation = generation(conn, strat_id)

    try:
        trade_id = bind_position(_create_entry, _register_entry)
    except LiveOpenRefused as exc:
        return f"BLOCKED {asset} live — {exc}"
    except sqlite3.IntegrityError:
        return None  # duplicate-open guard (concurrent scan / pending reconcile)
    except binding.RegistrationFailure as exc:
        return f"BLOCKED {asset} live — {exc}"
    def _before_pool_order(preflight: tuple[str, str] | None = None) -> None:
        try:
            with get_db_best_effort() as conn:
                conn.execute("BEGIN")
                _assert_current_sizing(conn, exclude=trade_id, preflight=preflight)
        except Exception as exc:
            raise _SizingChanged("Pool sizing changed before submission") from exc

    failure = None
    try:
        # Recheck before venue I/O and again after leverage, immediately
        # before the order. A lost order reply always goes to reconciliation.
        if _dyn_corr_meta is not None:
            _before_pool_order()
            revision = _live_pool.structural_plan_revision(_dyn_corr_meta, generation=_registered_generation)
        _execute_direct("open", trade_id, strat_id, asset, direction, units, ref_price,
                        stop_loss=stop_price, take_profit=target_price, leverage=float(leverage),
                        **({"recheck_pool": _before_pool_order, "pool_revision": revision}
                           if _dyn_corr_meta is not None else {}))
    except _SizingChanged as exc:
        log.warning("[%s] Refusing unsubmitted pool entry: %s", strat_id, exc)
        _fail_unfilled_open_trade(trade_id, str(exc))
        return f"BLOCKED {asset} live — pool sizing changed before submission"
    except LiveOpenRefused as exc:
        _report_execution_failure(strat_id, "open", trade_id, str(exc))
        return f"LIVE-KERNEL-OPEN {asset} FAILED — {exc}"
    except Exception as exc:
        failure = f"Entry response unavailable ({type(exc).__name__}). Wait for reconciliation."
        log.warning("[%s] live entry %s: %s", strat_id, trade_id, failure)

    confirmed = confirm_live_entry(trade_id, error=failure)
    if confirmed is None:
        return f"LIVE-KERNEL-OPEN {asset} pending reconciliation — verify entry {trade_id} before retrying"
    _, filled_units = confirmed
    _book_tag = f" [{open_book}]" if open_book and open_book != books.MAIN_BOOK else ""
    return f"LIVE-KERNEL-OPEN {asset} {direction} x{filled_units}{_book_tag}"


def _kernel_close_live_trade(
    strat_id: str, strat: dict, action,
    *, current_price: float | None = None, current_time: str | None = None,
    funding_df: "pd.DataFrame | None" = None, timeframe: str | None = None,
) -> str | None:
    """Close a live position on a kernel 'close' decision via a REAL reduce-only order,
    then finalize like the legacy path (pnl from the real fill, retire protection
    orders, release the risk slot).

    ``current_price``/``current_time``/``funding_df``/``timeframe`` are accepted only for
    call-site uniformity with the paper applier — a real exchange close always fills at
    whatever the exchange gives it right now and the exchange charges/credits real funding
    automatically, so there is nothing to simulate here (late hop-ins never occur on the
    live path)."""
    row = (action.recorded or {}).get("_row")
    if row is None:
        return None  # backfill of a live trade we never recorded — cannot replay a real order
    if parse_trade_signal_data(row.get("signal_data")).get("manual_pause"):
        # MANUAL-1: a manually PAUSED live position is detached — never fire a real
        # reduce-only close on it (the operator manages it by hand).
        return None
    trade = action.trade or {}
    trade_id = str(row.get("id"))
    asset = str(row.get("asset") or strat.get("asset") or "")
    direction = str(row.get("direction") or "long").strip().lower()
    size = _coerce_positive_float(row.get("size")) or 0.0
    ref_price = _coerce_positive_float(trade.get("exit_price")) or 0.0
    reason = str(trade.get("exit_reason") or "signal")

    if "exit_reference_unavailable" in trade:
        _update_trade_signal_data(trade_id, {
            "exit_reference_unavailable": trade["exit_reference_unavailable"],
            "expected_exit_price": trade.get("expected_exit_price"),
        })

    # DB-4 / RACE-2: a prior live close that left no confirmed fill is marked
    # pending_close_reconcile but stays OPEN for the periodic reconcile sweep to
    # finalize. Do NOT re-issue a fresh reduce-only close every scan (and don't let
    # a concurrent scan double-fire) — hold it. (Mirror of the legacy guard.)
    if _trade_pending_close_reconcile(row) or _close_held_for_reconcile(row):
        return f"LIVE-KERNEL-CLOSE {asset} pending-reconcile (held)"

    # LIVE-2: a failed real reduce-only close must surface to the operator and keep
    # the trade OPEN for retry, mirroring the legacy _close_via_execution path (the
    # kernel path previously let the exception propagate to a bare log.error with no
    # operator notification).
    # NETTING-1: on a shared position "nothing left to reduce" does not mean this
    # trade is closed, and the trade owns no resting order to retire.
    from forven import live_netting as _netting

    _netted = bool(parse_trade_signal_data(row.get("signal_data")).get("netting")) and _netting.enabled()
    try:
        result = _execute_direct("close", trade_id, strat_id, asset, direction, size, ref_price, close_reason=reason)
    except Exception as exc:
        if _close_refused_position_gone(exc) and not _netted:
            _hold_close_for_reconcile(strat_id, trade_id, asset, exc)
            return f"LIVE-KERNEL-CLOSE {asset} position already closed on the exchange (held for reconcile)"
        if _netted and _netting.is_hold(exc):
            log.info("[%s] live close of %s trade=%s waiting: %s", strat_id, asset, trade_id, exc)
            return f"LIVE-KERNEL-CLOSE {asset} held for retry — {exc}"
        log.error("[%s] live kernel close failed for %s trade=%s: %s", strat_id, asset, trade_id, exc)
        _report_execution_failure(strat_id, "close", trade_id, str(exc))
        return f"LIVE-KERNEL-CLOSE {asset} FAILED — {exc} (held for retry)"
    state = str(result.get("_close_reconcile_state") or "").strip().lower() if isinstance(result, dict) else ""
    if state in ("pending", "partial"):
        return f"LIVE-KERNEL-CLOSE {asset} {state}"

    entry_price = _coerce_positive_float(
        row.get("fill_entry_price") or row.get("entry_price") or row.get("signal_entry_price")
    ) or ref_price
    leverage = _coerce_positive_float(row.get("leverage")) or 1.0
    signed = 1.0 if direction != "short" else -1.0
    # close_trade_record prefers the recorded fill_exit_price; these are post-mortem
    # fallbacks. units embed leverage → pnl_usd is lev-free (double-count already fixed).
    pnl_pct = ((ref_price - entry_price) / entry_price) * signed * leverage if entry_price else 0.0
    pnl_usd = (ref_price - entry_price) * size * signed
    persisted = _close_trade_db(
        trade_id, ref_price, pnl_pct, pnl_usd, close_reason=reason,
        expected_close_client_id=result.get("maker_close_client_id") if isinstance(result, dict) else None,
    )
    if persisted is False:
        return f"LIVE-KERNEL-CLOSE {asset} pending"
    if _netted:
        _netting.after_fill(asset)
    else:
        _retire_confirmed_protection(row, result)
    try:
        release(trade_id)
    except Exception:
        pass
    return f"LIVE-KERNEL-CLOSE {asset} {reason}"


def _pending_bar_open(frame: "pd.DataFrame", label: str | None, asset: str) -> float | None:
    """Read a forming bar's observed open solely as execution-price evidence."""
    if not label:
        return None
    try:
        stamp = pd.Timestamp(label)
        if stamp in frame.index:
            return _coerce_positive_float(frame.loc[stamp, "open"])
        # The daemon's minute cache often has the opening minute even when the
        # strategy frame deliberately contains closed candles only.
        cached = kv_get(f"market:candles:{asset}:1m") or {}
        if isinstance(cached, str):
            cached = json.loads(cached)
        for row in cached.get("rows", []):
            if pd.Timestamp(row.get("t")) == stamp:
                return _coerce_positive_float(row.get("open"))
    except Exception:
        pass
    return None


def _instantiate_kernel_strategy(
    strat_id: str, strat: dict, contract: dict, params: dict, asset: str,
) -> tuple[object | None, str | None]:
    try:
        from forven.strategies.registry import _TYPE_MAP, get_active, resolve_runtime_type
        from forven.strategies.sandbox_proxy import is_sandbox_only_type as _is_sandbox_only_type
        # A registry cache entry can predate promotion or an operator edit.
        # Instantiate the accepted configuration fresh when one is available.
        instance = None if contract else get_active().get(strat_id)
        if instance is None:
            runtime_type, _meta = resolve_runtime_type(str(strat.get("type") or ""), strat.get("runtime_type"))
            cls = _TYPE_MAP.get(runtime_type or "")
            cp = dict(contract.get("params", params))
            if not contract:
                cp.setdefault("_asset", asset)
            if cls is not None:
                instance = cls(strat_id, cp)
            elif _meta.get("sandbox_only") or _is_sandbox_only_type(runtime_type):
                # Untrusted-origin: the proxy carries type+params; run_strategy_execution
                # force-routes its kernel signal generation to the sandbox worker.
                from forven.strategies.sandbox_proxy import SandboxOnlyStrategy

                instance = SandboxOnlyStrategy(strat_id, cp, runtime_type=runtime_type)
        return instance, None
    except Exception as exc:  # noqa: BLE001 — surfaced in the caller's skip reason
        return None, f"{type(exc).__name__}: {exc}"


def _resolve_kernel_strategy_instance(
    strat_id: str, strat: dict, contract: dict, params: dict, asset: str,
) -> tuple[object | None, str | None]:
    """The strategy object the kernel runs, or (None, error).

    REG-RACE-1: a registry rebuild elsewhere can hide the class for ~30s, so a
    miss triggers discover() — which waits out a rebuild in progress or
    repopulates a cleared registry — and one retry.
    """
    instance, error = _instantiate_kernel_strategy(strat_id, strat, contract, params, asset)
    if instance is not None:
        return instance, None
    try:
        from forven.strategies.registry import discover as _discover_strategies

        _discover_strategies()
    except Exception as exc:  # noqa: BLE001 — the retry below decides
        log.warning("[%s] strategy registry discovery failed: %s", strat_id, exc)
    return _instantiate_kernel_strategy(strat_id, strat, contract, params, asset)


# Paper kernel walks keyed on their inputs, reused while no new bar has closed.
# Each paper strategy re-ran the full ~1500-bar kernel walk every 5-minute scan:
# ~1 s each, ~200 s of CPU per scan for 180 strategies (2026-10-30 timings), though
# an hourly strategy's closed candles change once an hour. The walk reads only
# closed bars and its settings, so the same key gives the same result; what
# depends on the live mark (fills, stops, refreshes) still runs every scan.
# Live strategies always walk fresh. The TTL bounds staleness from anything the
# key cannot see, such as newly downloaded supplementary data.
#
# The TTL is at least one bar of the strategy's timeframe. A flat hour made every
# 4h strategy walk twice per bar: once at the close and again when the hour ran
# out, so on an install with ~340 4h paper strategies the hour-old walks all
# expired together and the execution scan ran past its limit on a chain of
# passes ~65 minutes apart after every 4h close (2026-11-05: 15 a day). A new
# bar changes the key anyway, so staleness stays bounded by one bar.
# Each coin in a paper container has its own walk. A sweep of ~1,700
# legs evicted the previous sweep in order with a 1,024-entry LRU, forcing
# unchanged bars to be simulated again before processing new signals.
_KERNEL_WALK_CACHE_MAX_ENTRIES = 2048
_KERNEL_WALK_CACHE: OrderedDict[tuple, tuple[float, tuple, pd.DataFrame, object]] = OrderedDict()
_KERNEL_WALK_CACHE_LOCK = threading.Lock()
_KERNEL_WALK_CACHE_TTL_SECONDS = 3600.0
# Lookups since start, read as a per-scan delta in the scan timings log line.
_KERNEL_WALK_CACHE_STATS = {"hit": 0, "miss": 0, "expired": 0}


def _kernel_walk_cache_ttl(timeframe: str) -> float:
    bar_seconds = float(_TIMEFRAME_SECONDS.get(str(timeframe or "").strip().lower(), 0))
    return max(float(_KERNEL_WALK_CACHE_TTL_SECONDS), bar_seconds)


def _kernel_walk_cache_stats() -> dict[str, int]:
    with _KERNEL_WALK_CACHE_LOCK:
        return dict(_KERNEL_WALK_CACHE_STATS)


def _kernel_walk_cache_key(
    strat_id: str, strat: dict, contract: dict, params: dict, asset: str, timeframe: str,
    closed_frame: "pd.DataFrame", *, leverage: float | None = None, assumptions: dict | None = None,
) -> tuple | None:
    if closed_frame is None or closed_frame.empty:
        return None
    try:
        if leverage is None:
            from forven.strategies.backtest import resolve_leverage

            leverage = float(contract["leverage"]) if contract else resolve_leverage(params)
        bars = _scan_frame_signature(closed_frame)
        inputs = json.dumps(
            {
                "params": params, "contract": contract, "assumptions": assumptions or _kernel_execution_assumptions(strat),
                "type": strat.get("runtime_type") or strat.get("type"), "symbol": strat.get("symbol"),
                "trade_mode": strat.get("trade_mode"), "resolved_leverage": leverage,
                "per_bar_kernel_adapter": _scanner_bool_setting("per_bar_kernel_adapter", True),
                "identity_error": strat.get("execution_identity_error"),
            },
            sort_keys=True, default=str,
        )
    except Exception:
        return None
    return (strat_id, asset.upper(), timeframe, bars, inputs)


_SCALAR_TRADE_TYPES = frozenset((type(None), str, int, float, bool))


def _copy_walk_result(result: object) -> object:
    """Copy mutable positions, orders and trades without recursively visiting every scalar."""
    # Realized kernel trade dictionaries normally contain only scalar values.
    # Seed deepcopy's memo with those safe copies. Nested or custom payloads
    # still use its ordinary recursive copy and preserve reference sharing.
    memo = {
        id(trade): trade.copy()
        for trade in getattr(result, "closed_trades", ()) or ()
        if type(trade) is dict and all(type(v) in _SCALAR_TRADE_TYPES for v in trade.values())
    }
    return copy.deepcopy(result, memo)


def _kernel_walk_cache_get(key: tuple | None) -> tuple["pd.DataFrame", object] | None:
    if key is None:
        return None
    leg = key[:3]
    with _KERNEL_WALK_CACHE_LOCK:
        hit = _KERNEL_WALK_CACHE.get(leg)
        if hit is None or hit[1] != key[3:]:
            _KERNEL_WALK_CACHE_STATS["miss"] += 1
            return None
        if (time.monotonic() - hit[0]) > _kernel_walk_cache_ttl(key[2]):
            del _KERNEL_WALK_CACHE[leg]
            _KERNEL_WALK_CACHE_STATS["expired"] += 1
            return None
        _KERNEL_WALK_CACHE.move_to_end(leg)
        _KERNEL_WALK_CACHE_STATS["hit"] += 1
    # Callers mutate pending entries and closed trades. Keep the snapshot private.
    return hit[2].copy(), _copy_walk_result(hit[3])


def _kernel_walk_cache_put(key: tuple | None, df: "pd.DataFrame", res: object) -> None:
    if key is None or res is None:
        return
    leg = key[:3]
    entry = (time.monotonic(), key[3:], df.copy(), _copy_walk_result(res))
    with _KERNEL_WALK_CACHE_LOCK:
        # Replacing a leg is constant-time, independent of the number of other
        # strategies. Retired legs cannot accumulate without bound.
        _KERNEL_WALK_CACHE[leg] = entry
        _KERNEL_WALK_CACHE.move_to_end(leg)
        if len(_KERNEL_WALK_CACHE) > _KERNEL_WALK_CACHE_MAX_ENTRIES:
            _KERNEL_WALK_CACHE.popitem(last=False)


def manage_positions_via_kernel(
    strat_id: str, strat: dict, *, account_equity: float | None = None, execution_type: str = "paper",
    diagnostics: dict | None = None, observe_only: Callable[[pd.DataFrame, "KernelResult"], None] | None = None,
) -> list[str] | None:
    """Kernel-driven paper execution: run the shared engine over the strategy's history
    and reconcile its open/closed positions into paper trades. Returns the action
    strings, or ``None`` when the strategy exposes no vectorized signals (the caller
    falls back to the legacy per-bar ``manage_positions``)."""
    from forven.strategies import backtest as _bt
    from forven.strategies.execution_contract import EXECUTION_WARMUP
    from forven.strategies.paper_reconcile import reconcile

    def _skip(reason: str) -> object:
        """Transient kernel failure → skip this scan (do NOT run the divergent legacy
        engine); surface the reason so the operator sees which strategies aren't on
        the parity path and why."""
        if diagnostics is not None:
            diagnostics[strat_id] = {
                "strategy_id": strat_id, "execution_decision": "kernel_skip_transient",
                "reason": reason, "runtime_type": str(strat.get("runtime_type") or strat.get("type") or ""),
            }
        return KERNEL_SKIP_SCAN

    # An engine upgrade freezes entries. Preserve the approved settings only
    # inside the management walk and never expose them as an entry binding.
    exit_settings = strat.get("exit_only_settings")
    if (exit_settings and strat.get("execution_identity_error") and not strat.get("execution_contract")
            and (not strat.get("container_coins") or execution_type == "paper")
            and exit_settings.get("runtime_type") == strat.get("runtime_type")
            and exit_settings.get("asset") == strat.get("asset")
            and exit_settings.get("timeframe") == strat.get("timeframe")):
        strat = {**strat, "execution_contract": exit_settings}
    try:
        p = dict(strat.get("params") or {})
        contract = strat.get("execution_contract") or {}
        # Use the same resolved inputs for both the cache key and the walk.
        # In particular the operator default applies to undeclared leverage.
        leverage = float(contract["leverage"]) if contract else _bt.resolve_leverage(p)
        assumptions = _kernel_execution_assumptions(strat)
        fee_bps = float(assumptions["fee_bps"])
        slippage_bps = float(assumptions["slippage_bps"])
        initial_capital = float(contract.get("initial_capital", _PAPER_SANDBOX_INITIAL_CAPITAL))
        KERNEL_WARMUP = int(contract.get("warmup", EXECUTION_WARMUP))
        if (
            not all(math.isfinite(value) for value in (leverage, fee_bps, slippage_bps, initial_capital))
            or leverage <= 0 or initial_capital <= 0 or fee_bps < 0 or slippage_bps < 0 or KERNEL_WARMUP < 0
            or not isinstance(contract.get("params", p), dict)
        ):
            raise ValueError("invalid execution inputs")
    except (ValueError, TypeError, OverflowError, AttributeError, KeyError):
        return _skip(
            "Invalid execution contract. Check the parameters, leverage and costs, then rerun the confirmation backtest."
        )
    asset = str(strat.get("asset") or "").strip()
    if not asset:
        return _skip("no asset on strategy")
    timeframe = str(strat.get("timeframe") or p.get("timeframe") or "1h").strip().lower() or "1h"

    walk_cache_key = None
    cached_walk = None
    _part_started = time.monotonic()
    try:
        fetch_kwargs = {"venue_fallback": True} if str(execution_type).strip().lower() == "live" else {}
        reference_frame = fetch_candles(asset, bars=_paper_kernel_history_bars(), interval=timeframe, **fetch_kwargs)
        if str(execution_type).strip().lower() == "paper":
            walk_cache_key = _kernel_walk_cache_key(
                strat_id, strat, contract, p, asset, timeframe,
                _trim_unclosed_latest_candle(reference_frame, timeframe),
                leverage=leverage, assumptions=assumptions,
            )
            cached_walk = _kernel_walk_cache_get(walk_cache_key)
        if cached_walk is not None:
            df = cached_walk[0]
        else:
            enrich_started = time.monotonic()
            df = _shared_enriched_scan_frame(reference_frame, asset, timeframe)
            _add_item_part("kernel_enrich", enrich_started)
            df = _trim_unclosed_latest_candle(df, timeframe)
    except Exception as exc:
        log.warning("[%s] kernel paper: candle fetch failed (%s); SKIP scan (no legacy)", strat_id, exc)
        return _skip(f"candle fetch failed: {exc}")
    _part_started = _add_item_part("kernel_candles", _part_started)
    if df is None or df.empty or len(df) < 20:
        return _skip("insufficient candle history")

    strategy_instance = None
    if cached_walk is None:
        strategy_instance, resolve_error = _resolve_kernel_strategy_instance(strat_id, strat, contract, p, asset)
        if strategy_instance is None:
            return _skip(
                "could not resolve strategy instance" + (f" ({resolve_error})" if resolve_error else "")
            )

    p = dict(contract.get("params", p))
    ec = contract.get("execution_controls") or _bt.execution_controls_from_params(p) or None
    strategy_type = str(strat.get("runtime_type") or strat.get("type") or "").strip() or None

    # The kernel's simulate() skips the first KERNEL_WARMUP+1 bars, so the EARLIEST
    # entry it can reproduce is df.index[KERNEL_WARMUP+1]. The orphan-close guard below
    # must use that as window_start — using df.index[0] would treat a still-valid open
    # whose entry fell in the warmup band as an orphan and converge-close it.
    # Fund the kernel walk IN-LINE (same opt-in the backtest uses) so paper's kelly
    # sizing evidence (res.closed_gross) is funding-aware — matching the backtest's
    # funding-aware Kelly instead of learning price-only returns. Each kernel-funded
    # trade is stamped ``_funding_from_kernel``; the post-walk pass below skips those
    # (single-application invariant). Gated on the SAME setting the post-hoc pass reads
    # so paper never funds one way in-walk and the other post-hoc — one funding switch.
    _include_funding = bool(assumptions["include_funding"])
    if cached_walk is not None:
        res = cached_walk[1]
    else:
        trade_mode = contract.get("trade_mode") or _resolve_kernel_trade_mode(strat, strategy_instance)
        sim_started = time.monotonic()
        try:
            res = _bt.run_strategy_execution(
                df, strategy_instance, params=p, warmup=KERNEL_WARMUP, leverage=leverage,
                fee_bps=fee_bps, slippage_bps=slippage_bps, regime_gate=bool(contract.get("regime_gate", False)),
                trade_mode=trade_mode, execution_controls=ec, initial_capital=initial_capital,
                strategy_type=strategy_type,
                # PAIR form (BTC/USDT), not the bare coin: the intrabar resolver
                # loads the lake 1m series, which lives under the pair directory.
                symbol=str(strat.get("symbol") or "").strip() or None, timeframe=timeframe,
                include_funding=_include_funding,
            )
        except Exception as exc:
            log.warning("[%s] kernel paper: run_strategy_execution failed (%s); SKIP scan (no legacy)", strat_id, exc)
            return _skip(f"run_strategy_execution failed: {exc}")
        if res is not None:
            _add_item_part("kernel_sim", sim_started)
        if res is None:
            # KCOPY-3: distinguish a genuinely non-vectorizable strategy (legacy fallback is
            # acceptable) from one the purity guard REFUSED as non-deterministic/stateful. An
            # impure strategy is untrustworthy on ANY engine — it must NEVER be silently
            # downgraded to the legacy per-bar engine and traded on non-reproducible signals
            # (paper OR live). Quarantine it instead. Sandbox-only strategies run in the worker
            # (their in-parent proxy refuses), so don't probe them here.
            from forven.strategies.sandbox_proxy import is_sandbox_only_type as _is_sbx
            if not _is_sbx(strategy_type or "") and _bt.per_bar_strategy_is_impure(
                strategy_instance, df, KERNEL_WARMUP
            ):
                if diagnostics is not None:
                    diagnostics[strat_id] = {
                        "strategy_id": strat_id,
                        "execution_decision": "impure_refused",
                        "reason": "generate_signal is non-deterministic/stateful — refused on every "
                                  "engine; not traded (fix or archive it)",
                        "runtime_type": str(strat.get("runtime_type") or strat.get("type") or ""),
                    }
                log.warning(
                    "[%s] kernel: impure/non-deterministic strategy — NOT traded on any engine (no legacy)",
                    strat_id,
                )
                return KERNEL_IMPURE_REFUSED
            return None  # genuinely non-vectorizable → caller decides (flag vs legacy)

        # Net-costs parity: charge perp funding into the kernel trades' pnl_pct exactly
        # like the backtest. With ``include_funding`` on (above), a FAITHFUL trade the kernel
        # already funded in-walk carries ``_funding_from_kernel`` and _apply_funding_to_trades
        # SKIPS it (single-application invariant) — this pass then only funds any trade the
        # kernel could not (e.g. legacy/adapter producers that don't stamp the flag), so a
        # held perp position's closed PnL matches the backtest rather than overstating it.
        # Runs on the SAME ``df`` the walk ran on, so the post-hoc rates equal the in-walk
        # rates bar-for-bar. Guard on ``_include_funding`` so both paths share one switch.
        if res.closed_trades and _include_funding:
            try:
                _bt._apply_funding_to_trades(res.closed_trades, df, leverage, timeframe)
            except Exception as exc:
                log.warning("[%s] kernel paper: funding application failed (%s); net-of-fees only", strat_id, exc)
        # Cached after funding so a hit never funds the same trades twice.
        _kernel_walk_cache_put(walk_cache_key, df, res)
    _part_started = _add_item_part("kernel_walk", _part_started)

    # A dedicated, credential-free observer can consume exactly the closed-bar
    # walk. It must never enter either reconciliation or order dispatch.
    if observe_only is not None:
        if execution_type != "paper":
            raise ValueError("observation_requires_paper_walk")
        observe_only(df, res)
        return []

    is_live = str(execution_type).strip().lower() == "live"
    if is_live and _paper_test_local_execution_for(strat):
        from forven.config import get_execution_mode

        # Synthetic entries are local only. Keep genuine exits and protection
        # on their original wallet if the operator still permits live execution.
        has_live = any(_recorded_row_execution_lane(row) == "live" for row in _get_open_trades(strat_id))
        is_live = has_live and get_execution_mode() == "live"
        strat = {**strat, "paper_test_simulation": True}
        if has_live:
            strat["manage_live_exits_only"] = True
    # LIVE sizes off REAL equity only; if unavailable, OPENs fail closed below
    # (never size real money off the _ACCOUNT_FALLBACK constant), but close/refresh
    # actions still run so a live position can always be managed/exited.
    live_equity_unavailable = False
    live_slice_meta: dict | None = None
    if is_live:
        # SLICE-1: size against this strategy's EQUAL SHARE of the account, not the
        # whole balance. Sizing against full equity is how six strategies each
        # asked for the entire account and got refused forever (see risk.py's
        # SLICE-1 note). Fails closed exactly like the equity read below it —
        # a slice we cannot compute is not a slice we may guess at.
        sizing_equity, live_slice_meta = _live_sizing_slice()
        live_equity_unavailable = sizing_equity is None or sizing_equity <= 0
    else:
        sizing_equity = _paper_sizing_equity(strat_id, strat)
    # Only RECORD activity from go-live forward — never replay the strategy's entire
    # would-be history as trades (that floods a fresh/reset book). Pre-cutoff trades show
    # on the chart as triggers, not recorded trades; closes/refreshes of already-recorded
    # trades are unaffected. The cutoff is the paper book's GO-LIVE (stage_changed_at or the
    # last reset) so ANY downtime — not just the last few bars — backfills every missed trade
    # since go-live (matched by direction+entry_time, so no duplicates). Falls back to a
    # bounded recent-bars window when there's no go-live anchor (legacy rows / tests).
    _backfill_bars = min(_paper_kernel_backfill_bars(), len(df))
    _default_cutoff = str(df.index[-_backfill_bars]) if len(df) >= 2 else None
    _go_live = _resolve_paper_go_live(strat)
    recent_cutoff = _go_live.isoformat() if _go_live is not None else _default_cutoff
    # Anchor the orphan-close guard to the FIRST bar the kernel can actually replay
    # (df.index[KERNEL_WARMUP+1]), not df.index[0]; otherwise a long-held open whose
    # entry predates the kernel's tradable window is unreproducible and wrongly orphaned.
    window_start = str(df.index[min(KERNEL_WARMUP + 1, len(df) - 1)]) if len(df) else None
    last_close = float(df["close"].iloc[-1]) if len(df) else 0.0
    last_time = str(df.index[-1]) if len(df) else ""
    # FILL-NOW window — how stale a kernel entry may be and still be OPENED, and the way it's
    # opened. A FRESH entry (on/after fresh_cutoff) is filled at the CURRENT mark + wall-clock
    # now, re-anchoring stop/target, exactly as a real market order placed the moment the
    # signal is detected (this is what the live path already does, so paper now MIRRORS live
    # instead of back-stamping the trade onto the historical fill bar — the "opened an hour
    # ago at the low" artifact). A recent-but-older still-held entry (a scan-gap catch-up, or
    # a long-held signal) is NOT opened — it stays a chart trigger only, so we never
    # retroactively stamp an hours-old OPEN position or chase a stale signal at the current
    # price (the failure that got the old auto-"hop-in" disabled). Default 1 = only the entry
    # on the bar that just closed; operator-tunable up for scan-gap tolerance. The bound
    # applies to live too (the shared reconciler), so live also stops chasing stale signals.
    _fill_now_max_bars = max(int(_scanner_float_setting("paper_kernel_fill_now_max_bars", 1)), 1)
    fresh_cutoff = str(df.index[-min(_fill_now_max_bars, len(df))]) if len(df) else None
    # LAG-1 / SIGNAL-CLOSE ACTIONS: the kernel's pending_entries/pending_exits are the
    # orders the LAST closed bar's signal decides for the FORMING bar's open — i.e. NOW.
    # Without acting on them, an entry is only detected after the fill bar CLOSES (the
    # kernel can't hold a position whose fill bar isn't in the frame), so every fill lands
    # a full timeframe bar + scan-lag later than the validated backtest's next-bar-open
    # fill (measured 10-330bps of adverse entry skew). Act on them THIS scan, but only
    # when the forming bar really is the fill bar (wall-clock inside it) — on a stale
    # frame the "next bar" is already history, and acting now would chase a stale signal
    # (the anti-chase stance); the normal fill-now catch-up handles it when data recovers.
    _bar_secs = _TIMEFRAME_SECONDS.get(timeframe, 3600)
    _pending_next_label: str | None = None
    _pending_live = False
    if (res.pending_entries or res.pending_exits) and _scanner_bool_setting("kernel_signal_close_actions", True):
        try:
            _last_label_ts = float(df.index[-1].timestamp())
            _now_s = get_now().timestamp()
            _pending_live = _last_label_ts + _bar_secs <= _now_s < _last_label_ts + 2.0 * _bar_secs
        except Exception:
            _pending_live = False
    if _pending_live:
        try:
            # The projected fill-bar label, in the kernel's own entry_time format
            # (str(pd.Timestamp)) — the match key every subsequent scan REFRESHes on.
            _pending_next_label = str(df.index[-1] + pd.Timedelta(seconds=_bar_secs))
            for _pe in res.pending_entries.values():
                _pe["entry_time"] = _pending_next_label
        except Exception:
            _pending_live, _pending_next_label = False, None
    if not _pending_live:
        res.pending_entries, res.pending_exits = {}, {}
    # Cross-asset guard: a recorded OPEN whose asset != the strategy's CURRENT asset is a
    # leftover from a symbol/asset flip while a position was open. The reconciler matches
    # only on (direction, entry_time) and would splice the new asset's stop/target onto the
    # stale-asset entry (corrupting it — see _kernel_close_cross_asset_orphan / S04545). Hold
    # those out of reconcile so they can never be adopted/refreshed across assets.
    _strat_asset_u = asset.strip().upper()
    # Close actual paper holdings before planning new entries and reload their
    # state, so an ignored historical stop cannot leave a slot occupied forever.
    held_exit_actions: list[str] = []
    if not is_live:
        held_exit_actions = _kernel_handle_late_entry_exits(
            strat_id, strat, df, timeframe, kernel_result=res,
        )
    _recorded = _kernel_recorded_trades(strat_id)
    same_asset_recorded: list[dict] = []
    cross_asset_open_rows: list[dict] = []
    # A multi-coin container's other coins belong to their own legs; rows on a
    # coin outside the container are cross-asset orphans, handled once (home leg).
    _container = [str(c).strip().upper() for c in strat.get("container_coins") or []]
    for _rec in _recorded:
        _rec_asset = str((_rec.get("_row") or {}).get("asset") or "").strip().upper()
        if _container and _rec_asset != _strat_asset_u and (
            _rec_asset in _container or _strat_asset_u != _container[0]
        ):
            continue
        _cross_asset = bool(_rec_asset and _strat_asset_u and _rec_asset != _strat_asset_u)
        if _cross_asset and _rec.get("status") == "open":
            cross_asset_open_rows.append(_rec["_row"])
        elif _cross_asset:
            # RECON-1: a cross-asset CLOSED row (leftover from a symbol/asset flip) must
            # NOT enter the reconciler snapshot. Both assets share the candle grid, so its
            # (direction, bar-timestamp) can collide with the CURRENT asset's kernel open/
            # close and either suppress a real entry or mis-bind a close. It's already
            # closed — just drop it from this asset's reconcile view.
            continue
        else:
            same_asset_recorded.append(_rec)
    actions_plan = reconcile(
        res, same_asset_recorded, recent_cutoff=recent_cutoff, window_start=window_start,
        fresh_cutoff=fresh_cutoff,
    )
    if is_live:
        for planned in actions_plan:
            if planned.kind == "open":
                _portfolio.note("candidate", strat_id, strat, asset, planned.direction, planned.entry_time,
                                planned.position or {}, last_close, sizing_equity, leverage, "kernel")
    # Converge-close (orphan rescue) is paper-only and operator-gateable. Drop those
    # actions when disabled or on the live path (the gated live path handles its own).
    if is_live or not _scanner_bool_setting("paper_kernel_converge_orphans", True):
        actions_plan = [a for a in actions_plan if a.kind != "orphan_close"]
    # A paused leg or an entry hold can only manage recorded positions.
    # In particular, a missed round trip must not manufacture a fresh fill.
    if (strat.get("paper_exits_only") or strat.get("manage_live_exits_only")
            or strat.get("execution_identity_error") or exit_settings):
        actions_plan = [a for a in actions_plan if a.recorded is not None and a.kind not in {"open", "backfill"}]
    open_applier = _kernel_open_live_trade if is_live else _kernel_open_paper_trade
    label = "live" if is_live else "paper"

    # DATA-2 / LIVE-5 / FREEZE-2: the kernel execution path (the DEFAULT for paper
    # AND live real fills) had no bar-staleness gate — only the legacy signal path
    # did (DI-1). On a feed stall (cache serving old candles, an outage on thaw) it
    # could OPEN a real order off an hours-old signal bar. Fail CLOSED on NEW entries
    # when the last closed bar is stale; still manage (close/refresh/orphan) existing
    # positions so a live position can always be exited.
    data_is_stale = False
    try:
        _last_bar = df.index[-1]
        _last_ts = float(_last_bar.timestamp()) if hasattr(_last_bar, "timestamp") else None
    except Exception:
        _last_ts = None
    if _last_ts is not None:
        _bar_secs = _TIMEFRAME_SECONDS.get(timeframe, 3600)
        try:
            _max_bars = float(_scanner_settings().get("scanner_max_candle_staleness_bars", 2) or 2)
        except Exception:
            _max_bars = 2.0
        _age_since_close = get_now().timestamp() - (_last_ts + _bar_secs)
        if _max_bars > 0 and _age_since_close > _max_bars * _bar_secs:
            data_is_stale = True
            log.warning(
                "[%s] kernel %s: last closed %s bar is %.0fs past close (> %g bars) — "
                "blocking NEW entries (stale feed), still managing existing positions",
                strat_id, label, timeframe, _age_since_close, _max_bars,
            )

    # A bar-count cutoff can leave a pending 4h order eligible for hours.
    # Match recorded positions first (a pending entry can identify a held
    # trade), then expire only unfilled paper entries. Do not let a later
    # catch-up or completed round trip recreate a missed entry as evidence.
    expired_entries: list[dict] = []
    if not is_live:
        fresh_plan = []
        for action in actions_plan:
            if action.kind in {"open", "backfill"} and not check_signal_freshness(action.entry_time)[0]:
                expired_entries.append({"direction": action.direction, "entry_time": action.entry_time})
                continue
            fresh_plan.append(action)
        actions_plan = fresh_plan
    else:
        from forven import shared_pool as _sp_win
        if _sp_win.pool_active():
            from forven.portfolio.execution_view import signal_window as _signal_window
            now_ms = int(get_now().timestamp() * 1000)
            fresh_plan = []
            for action in actions_plan:
                if action.kind == "open" and action.entry_time:
                    try:
                        _signal_window(
                            {"portfolio_signal_bar": action.entry_time, "portfolio_timeframe": timeframe},
                            now_ms,
                        )
                    except ValueError as exc:
                        if str(exc) == "signal_outside_entry_window":
                            expired_entries.append({"direction": action.direction, "entry_time": action.entry_time})
                            log.info(
                                "[%s] kernel live: skipping expired %s entry on %s %s (bar=%s outside entry window)",
                                strat_id, action.direction, asset, timeframe, action.entry_time,
                            )
                            continue
                fresh_plan.append(action)
            actions_plan = fresh_plan

    # A FILL-NOW entry opens at the REAL current price + wall-clock NOW (a market order placed
    # the moment we detect the signal), NOT the historical fill bar. The TIME is ALWAYS now; the
    # PRICE comes from _fill_now_mark, which anchors to the CANDLE feed (the chart's price) and
    # REJECTS a lagging live-price snapshot — the snapshot's updated_at is its PUBLISH time, so a
    # stale price VALUE passes the 120s age gate (the ~6-min lag that put a short's fill ~$80
    # above the candle it opened on). Faithful back-stamp opens (fresh_cutoff None) never reach here.
    # A SIGNAL/time-stop close of a late (fill-now) trade needs the same fresh mark — see
    # _kernel_close_recorded's fresh_exit branch — so also compute it for that case, not just
    # for fresh opens.
    hop_time = get_now().isoformat()
    hop_price = last_close
    _has_fresh_open = any(a.kind == "open" and getattr(a, "late_entry", False) for a in actions_plan)
    _has_late_close = any(
        a.kind == "close" and (
            getattr(a, "pending", False)
            or (a.recorded and a.recorded.get("_row")
                and parse_trade_signal_data(a.recorded["_row"].get("signal_data")).get("late_entry"))
        )
        for a in actions_plan
    )
    if _has_fresh_open or _has_late_close:
        hop_price = _fill_now_mark(asset, last_close)

    # Check before dropping pending actions with unavailable marks or controls.
    # An empty result after such a drop still needs a retry.
    flat_no_action = not actions_plan and not data_is_stale and math.isfinite(last_close) and last_close > 0

    # Materialize PENDING (signal-bar-close) actions at the actual fill mark. A pending
    # OPEN arrives as the kernel's raw payload (signal-bar ATR + regime); size and stop it
    # here with the EXACT controls the kernel ran with (res.ec — including the
    # default_controls fallback resolved inside the pipeline) so the position the kernel
    # materializes once the fill bar closes has the same geometry. A pending CLOSE gets
    # its reference exit stamped at the mark (the paper applier fills fresh exits at
    # current_price; the live applier's real reduce-only order fills at the exchange).
    if any(getattr(a, "pending", False) for a in actions_plan):
        from forven.strategies import sizing as _psizing
        _mark_ok = _coerce_positive_float(hop_price) is not None
        expected_pending_price = _pending_bar_open(reference_frame, _pending_next_label, asset)
        _plan: list = []
        for a in actions_plan:
            if not getattr(a, "pending", False):
                _plan.append(a)
                continue
            if not _mark_ok or (a.kind == "open" and res.ec is None):
                continue  # no usable mark/controls → drop; the fill-now catch-up covers it next scan
            if a.kind == "open":
                pe = a.position or {}
                _sgn = 1.0 if a.direction == "long" else -1.0
                _stop_dist = _psizing.entry_stop_dist_pct(
                    res.ec, entry_price=float(hop_price), atr_value=pe.get("atr_value"),
                )
                _stop_price = None
                if _stop_dist is not None and (res.ec.get("stop_loss_pct") is not None or res.ec.get("sizing_mode") == "atr"):
                    _stop_price = float(hop_price) * (1.0 - _sgn * _stop_dist)
                _target_price = None
                if res.ec.get("take_profit_pct") is not None:
                    _target_price = float(hop_price) * (1.0 + _sgn * res.ec["take_profit_pct"] / 100.0)
                a.position = {
                    "entry_price": float(hop_price), "entry_bar": len(df), "entry_time": a.entry_time,
                    "expected_entry_price": expected_pending_price,
                    "regime": pe.get("regime"),
                    "atr_value": pe.get("atr_value"),
                    "size_fraction": _psizing.size_fraction(
                        res.ec, _stop_dist, leverage=max(float(leverage), 1e-9),
                        initial_capital=initial_capital, closed_gross=res.closed_gross,
                        current_equity=sizing_equity,
                    ),
                    "stop_price": _stop_price, "target_price": _target_price,
                    "trail_pct": (res.ec["trailing_stop_pct"] / 100.0) if res.ec.get("trailing_stop_pct") is not None else None,
                    "extreme": float(hop_price),
                }
            elif a.kind == "close":
                a.trade = dict(a.trade or {})
                a.trade.setdefault("exit_price", float(hop_price))
                a.trade["expected_exit_price"] = expected_pending_price
                a.trade["exit_reference_unavailable"] = expected_pending_price is None
                if _pending_next_label:
                    a.trade.setdefault("exit_time", _pending_next_label)
            _plan.append(a)
        actions_plan = _plan

    out: list[str] = list(held_exit_actions)
    # Resolve cross-asset orphans held out of reconcile above. Paper: flat-close the
    # phantom (no real order). Live: never auto-flatten a REAL position off the wrong
    # asset's price — hold it out of reconcile and surface it for operator review.
    _live_container_coins: set[str] = set()
    if is_live and cross_asset_open_rows:
        _live_container = _paper_container(strat_id, strat)
        _live_container_coins = set(_live_container[0]) if _live_container else set()
    for _row in cross_asset_open_rows:
        try:
            if is_live and _recorded_row_execution_lane(_row) == "paper":
                # A paper row costs nothing to settle. One on another coin of the
                # strategy's container is closed by its paused leg
                # (_manage_paused_paper_legs); any other is a phantom.
                if str(_row.get("asset") or "").strip().upper() not in _live_container_coins:
                    _msg = _kernel_close_cross_asset_orphan(_row)
                    if _msg:
                        out.append(_msg)
            elif is_live:
                log.warning(
                    "[%s] kernel live: recorded OPEN on %s != strategy asset %s — held out of "
                    "reconcile (not auto-closed); operator should review the stale-asset position",
                    strat_id, _row.get("asset"), _strat_asset_u,
                )
            else:
                _msg = _kernel_close_cross_asset_orphan(_row)
                if _msg:
                    out.append(_msg)
        except Exception as exc:
            log.error("[%s] kernel %s cross-asset orphan handling failed: %s", strat_id, label, exc, exc_info=True)
    allocated_entry_times: set[str] = set()
    for a in actions_plan:
        if is_live and a.kind in {"refresh", "close"}:
            try:
                _capture_pending_replay_size(a, res, contract)
            except Exception:
                log.warning("[%s] Missing replay allocation for attribution", strat_id, exc_info=True)
        try:
            if a.kind == "open":
                if a.entry_time not in allocated_entry_times:
                    # Reconcile orders closes before opens. Realized close PnL
                    # must reach the next size, and both directions share one
                    # pre-entry allocation rather than taking turns spending it.
                    if not is_live:
                        sizing_equity = _paper_sizing_equity(strat_id, strat)
                    batch = [entry for entry in actions_plan if entry.kind == "open" and entry.entry_time == a.entry_time]
                    for entry in batch:
                        _kernel_entry_geometry(strat, entry, hop_price)
                    _kernel_allocate_entry_batch(
                        strat_id, strat, batch, equity=float(sizing_equity or 0), leverage=leverage,
                        execution_type="live" if is_live else "paper",
                    )
                    allocated_entry_times.add(a.entry_time)
                if strat.get("execution_identity_error"):
                    out.append(f"BLOCKED {asset} open — {strat['execution_identity_error']}")
                    continue
                if strat.get("from_db"):
                    from forven.strategies.execution_contract import current_execution_error

                    entry_error = current_execution_error(strat_id, contract.get("result_id"))
                    if entry_error:
                        out.append(f"BLOCKED {asset} open — {entry_error}")
                        continue
                if data_is_stale:
                    out.append(f"BLOCKED {asset} {label} open — stale candle data (feed may be down)")
                    continue
                if not is_live:
                    # RISK-1: honor the paper-scope safety gates (per-strategy
                    # concurrency, one-per-asset, cooldown) on the now-default
                    # kernel paper open path (the legacy paper path gates via
                    # can_open; this one did not). Backfill opens (historical
                    # completed trades) go straight to the applier, NOT through
                    # this branch, so the recorded paper history stays faithful.
                    # NOTE (PAPER-HALT-1): can_open deliberately does NOT apply
                    # the real-capital halts (kill-switch / daily-loss / recovery
                    # / operator pause) to paper scope — paper is fully decoupled
                    # and keeps trading through a halt so its track record has no
                    # drawdown-induced gaps.
                    try:
                        from forven.exchange.risk import can_open as _can_open_gate
                        _g_ok, _g_alloc, _g_why = _can_open_gate(
                            asset, a.direction, strat_id, execution_type="paper", enforce_risk_caps=False,
                        )
                    except Exception:
                        _g_ok, _g_why = True, ""  # a transient gate-read error must not wedge paper management
                    if not _g_ok:
                        out.append(f"BLOCKED {asset} paper open — {_g_why}")
                        continue
                    # REGIME-GATE-1 (paper lane): direction×regime entry gate.
                    # In observe mode this only shadow-logs; a transient error
                    # must not wedge paper management, same as RISK-1 above.
                    try:
                        _rg_ok, _rg_why = check_direction_regime_gate(
                            strat_id, asset, a.direction,
                            ref_price=hop_price,
                            kernel_regime=(getattr(a, "position", None) or {}).get("regime"),
                            execution_type="paper",
                        )
                    except Exception:
                        _rg_ok, _rg_why = True, ""
                    if not _rg_ok:
                        out.append(f"BLOCKED {asset} paper open — {_rg_why}")
                        continue
                if is_live and live_equity_unavailable:
                    log.warning(
                        "[%s] kernel live: real account equity unavailable — skipping OPEN %s "
                        "to avoid sizing off a fabricated fallback",
                        strat_id, asset,
                    )
                    _notify_live_open_blocked(
                        strat_id, asset,
                        "real account equity unavailable — live opens fail closed until the "
                        "daemon equity snapshot recovers",
                        "equity_unavailable",
                    )
                    out.append(f"BLOCKED {asset} — real account equity unavailable for live sizing")
                    continue
                # Fetching a mark, closing a prior trade or waiting for the
                # ledger can consume the remaining entry window.
                if not is_live and not check_signal_freshness(a.entry_time)[0]:
                    expired_entries.append({"direction": a.direction, "entry_time": a.entry_time})
                    continue
                msg = open_applier(strat_id, strat, a, sizing_equity=sizing_equity, leverage=leverage,
                                   current_price=hop_price, current_time=hop_time)
                # Same-bar sequential live opens or a 15s daemon sweep can bump the book
                # generation mid-preflight BEFORE any venue order is sent ("book_changed").
                # Retry ONCE immediately with a fresh mark, fresh EntryBound, and full re-gate
                # instead of leaving the strategy idle until the next 20-minute scan.
                if is_live and isinstance(msg, str) and "book_changed" in msg and "FAILED" in msg:
                    log.info(
                        "[%s] kernel live: transient book_changed on %s %s — retrying once with fresh book state",
                        strat_id, asset, a.direction,
                    )
                    time.sleep(0.5)
                    retry_time = get_now().isoformat()
                    retry_price = _fill_now_mark(asset, last_close) if getattr(a, "late_entry", False) else hop_price
                    msg = open_applier(strat_id, strat, a, sizing_equity=sizing_equity, leverage=leverage,
                                       current_price=retry_price, current_time=retry_time)
            elif a.kind in ("close", "backfill"):
                # LANE-1: a close that targets a RECORDED row follows the ROW's
                # execution lane, not the strategy's stage — a promotion/demotion
                # with an open position would otherwise cross the paper/live order
                # paths (a real reduce-only order fired at a paper row, or a real
                # position closed locally and stranded).
                _dispatch = _kernel_row_dispatch(a, is_live)
                if _dispatch == "hold":
                    log.warning(
                        "[%s] kernel paper: recorded OPEN %s row is live-typed — a local close "
                        "would strand the exchange position; held for operator review",
                        strat_id, asset,
                    )
                    msg = f"HELD {asset} close — live-typed row in the paper lane (close it via the live flow)"
                else:
                    if is_live and _dispatch == "paper":
                        log.warning(
                            "[%s] kernel live: recorded %s row is paper-typed — routing close via "
                            "the paper path (no real order)",
                            strat_id, asset,
                        )
                    msg = (_kernel_close_live_trade if _dispatch == "live" else _kernel_close_paper_trade)(
                        strat_id, strat, a, current_price=hop_price, current_time=hop_time,
                        funding_df=df, timeframe=timeframe,
                    )
            elif a.kind == "refresh":
                # LIVE-TRAIL-1: the live refresh mirrors the kernel's ratcheted trailing
                # stop onto the resting exchange order; the paper refresh is display-only.
                # LANE-1: same row-lane dispatch as closes — never touch a real resting
                # order for a paper row, never locally re-stamp a live row from paper.
                _dispatch = _kernel_row_dispatch(a, is_live)
                if _dispatch == "hold":
                    msg = None
                else:
                    msg = _kernel_refresh_live_trade(strat_id, a) if _dispatch == "live" else _kernel_refresh_paper_trade(a)
            elif a.kind == "orphan_close":
                msg = _kernel_close_orphan(a, last_close=last_close, last_time=last_time)
            else:
                msg = None
            if msg:
                out.append(msg)
        except Exception as exc:
            log.error("[%s] kernel %s %s action failed: %s", strat_id, label, a.kind, exc, exc_info=True)
            out.append(f"FAILED {asset} {a.kind} — {exc}")

    # Operator-set manual SL/TP on manually-opened PAPER positions (the reconciler
    # ignores non-kernel trades, and the legacy manual-exit path is short-circuited
    # here). Live manual positions still need a real reduce-only order — deferred with
    # the gated live path.
    if not is_live:
        try:
            out.extend(_kernel_handle_manual_exits(
                strat_id, float(df["close"].iloc[-1]), asset=_container_leg_asset(strat),
            ))
        except Exception as exc:
            flat_no_action = False
            log.error("[%s] kernel paper manual-exit check failed: %s", strat_id, exc, exc_info=True)

    if diagnostics is not None:
        diagnostics[strat_id] = {
            "strategy_id": strat_id,
            "execution_decision": "manage_existing_only" if strat.get("execution_identity_error") else "kernel_managed",
            "blocked_reason": strat.get("execution_identity_error"),
            "runtime_type": strategy_type, "actions": out,
        }
        if expired_entries:
            diagnostics[strat_id]["expired_paper_entries"] = expired_entries
        if not is_live and flat_no_action and not out and _last_ts is not None:
            diagnostics[strat_id]["paper_evaluated_close_ts"] = _last_ts + _bar_secs
    return out


def _scan_asset_group(
    asset: str,
    strategy_items: list[tuple[str, dict]],
    registry_active: dict[str, object],
    regime_state,
    live_prices: dict[str, float] | None = None,
    relaxed_trade_filters: bool = False,
    use_live_price_for_signal_price: bool = True,
) -> list[dict]:
    """Scan all strategies for one asset in a single candle fetch."""
    results: list[dict] = []
    try:
        df = _enrich_scan_frame(fetch_candles(asset, bars=300), asset, "1h")
    except Exception as e:
        log.error("Failed to fetch candles for %s: %s", asset, e)
        for strat_id, strat in strategy_items:
            results.append(
                _blocked_scan_row(
                    strat_id,
                    strat,
                    f"failed to fetch candles for {asset}: {e}",
                    asset=asset,
                    live_prices=live_prices,
                    use_live_price_for_signal_price=use_live_price_for_signal_price,
                )
            )
        return results

    live_regime = getattr(regime_state, "regime", None)
    live_confidence = getattr(regime_state, "confidence", None)
    live_adx = _coerce_non_negative_float(getattr(regime_state, "adx", None))
    # Non-1h frames are fetched (and enriched) once per timeframe, not per strategy.
    frames_by_timeframe: dict[str, pd.DataFrame] = {"1h": df}
    for strat_id, strat in strategy_items:
        try:
            strategy_type = (
                str(strat.get("runtime_type") or "").strip()
                or str(strat.get("type") or "").strip()
                or None
            )
            strategy_params = dict(strat.get("params", {}))
            strategy_for_signal = dict(strat)
            strategy_instance = registry_active.get(strat_id)

            # Regime gate: skip incompatible strategies only. Do not apply
            # regime-specific parameter overlays here; paper/live signals must
            # use the same params that were accepted by the backtest pipeline.
            if strategy_type is not None:
                if relaxed_trade_filters:
                    log.debug("[%s] Relaxed trade filters enabled; skipping regime gate", strat_id)
                else:
                    runtime_compatible, _ = _strategy_regime_profile(strategy_instance)
                    resolved_compatible, adx_min, adx_cap = resolve_regime_gate(
                        strategy_type,
                        strategy_params,
                        compatible_regimes=runtime_compatible,
                    )
                    regime_target = live_regime or asset
                    if not is_strategy_allowed(
                        strategy_type,
                        regime_target,
                        confidence=live_confidence,
                        params=strategy_params,
                        compatible_regimes=resolved_compatible or runtime_compatible,
                    ):
                        regime_label = live_regime or "unknown"
                        log.info(
                            "[%s] SKIPPED — regime gate (%s not allowed, conf=%.2f)",
                            strat_id,
                            regime_label,
                            float(live_confidence or 0.0),
                        )
                        results.append(
                            _blocked_scan_row(
                                strat_id,
                                strategy_for_signal,
                                (
                                    f"regime gate: {regime_label} not allowed "
                                    f"(confidence={float(live_confidence or 0.0):.2f})"
                                ),
                                asset=asset,
                                live_prices=live_prices,
                                use_live_price_for_signal_price=use_live_price_for_signal_price,
                            )
                        )
                        continue

                    # T01099 FIX: Apply BOTH adx_min AND adx_cap bounds (matching backtest.py).
                    # adx_min must gate even WITHOUT a cap — trend strategies set adx_min
                    # alone, and nesting it under the cap check silently dropped it.
                    adx_min_val = adx_min if adx_min is not None else float(strategy_params.get("adx_min", 0) or 0)
                    if live_adx is not None and (adx_cap is not None or adx_min_val > 0):
                        if (adx_cap is not None and live_adx >= adx_cap) or live_adx < adx_min_val:
                            cap_label = f"{adx_cap:.1f}" if adx_cap is not None else "none"
                            log.info(
                                "[%s] SKIPPED — regime ADX bounds (ADX=%.1f, min=%.1f, max=%s)",
                                strat_id,
                                live_adx,
                                adx_min_val,
                                cap_label,
                            )
                            results.append(
                                _blocked_scan_row(
                                    strat_id,
                                    strategy_for_signal,
                                    (
                                        f"regime ADX bounds: ADX={live_adx:.1f}, "
                                        f"min={adx_min_val:.1f}, max={cap_label}"
                                    ),
                                    asset=asset,
                                    live_prices=live_prices,
                                    use_live_price_for_signal_price=use_live_price_for_signal_price,
                                )
                            )
                            continue

            # Use the strategy's configured timeframe for candle data.
            # The shared 1h df is used for strategies without a timeframe or with 1h.
            strat_timeframe = str(strat.get("timeframe") or strategy_params.get("timeframe") or "1h").strip().lower()
            if strat_timeframe != "1h" and strat_timeframe:
                try:
                    strat_df = frames_by_timeframe.get(strat_timeframe)
                    if strat_df is None:
                        strat_df = _enrich_scan_frame(
                            fetch_candles(asset, bars=300, interval=strat_timeframe),
                            asset,
                            strat_timeframe,
                        )
                        frames_by_timeframe[strat_timeframe] = strat_df
                except Exception as exc:
                    # Don't silently scan a 4h strategy on 1h data — its
                    # indicators were calibrated on the configured timeframe
                    # and would fire at wrong times. Skip this strategy until
                    # the data source recovers.
                    log.warning(
                        "[%s] SKIPPED — failed to fetch %s candles for %s: %s",
                        strat_id,
                        strat_timeframe,
                        asset,
                        exc,
                    )
                    results.append(
                        _blocked_scan_row(
                            strat_id,
                            strategy_for_signal,
                            f"failed to fetch {strat_timeframe} candles for {asset}: {exc}",
                            asset=asset,
                            live_prices=live_prices,
                            use_live_price_for_signal_price=use_live_price_for_signal_price,
                        )
                    )
                    continue
            else:
                strat_df = df

            # Only evaluate on closed candles. Live feeds often include the
            # still-forming candle, so use the previous closed bar instead of
            # skipping the strategy for the whole scan cycle.
            strat_df = _trim_unclosed_latest_candle(strat_df, strat_timeframe)
            if strat_df.empty:
                log.info(
                    "[%s] SKIPPED — no closed %s candles available",
                    strat_id,
                    strat_timeframe,
                )
                results.append(
                    _blocked_scan_row(
                        strat_id,
                        strategy_for_signal,
                        f"no closed {strat_timeframe} candles available",
                        asset=asset,
                        live_prices=live_prices,
                        use_live_price_for_signal_price=use_live_price_for_signal_price,
                    )
                )
                continue

            # DI-1: fail-closed bar-staleness gate. Nothing else between the
            # candle fetch and signal generation checks that the latest CLOSED
            # bar is recent, so a data stall (cache serving old candles, a feed
            # outage) would generate live signals and size/stop orders off
            # hours-old prices. Block this strategy for the cycle when the last
            # closed bar is older than N bar-durations past its own close (scales
            # across 1m..1d). Paper entry age is checked separately against
            # the intended fill time. Default 2 bars of headroom
            # past close avoids false blocks during normal once-per-bar cadence.
            try:
                _last_bar = strat_df.index[-1]
                _last_ts = float(_last_bar.timestamp()) if hasattr(_last_bar, "timestamp") else None
            except Exception:
                _last_ts = None
            if _last_ts is not None:
                _bar_secs = _TIMEFRAME_SECONDS.get(str(strat_timeframe or "1h").strip().lower(), 3600)
                try:
                    _max_bars = float(_scanner_settings().get("scanner_max_candle_staleness_bars", 2) or 2)
                except Exception:
                    _max_bars = 2.0
                _age_since_close = get_now().timestamp() - (_last_ts + _bar_secs)
                if _max_bars > 0 and _age_since_close > _max_bars * _bar_secs:
                    log.warning(
                        "[%s] BLOCKED %s — stale candle data: last closed %s bar is %.0fs past close (> %g bars)",
                        strat_id, asset, strat_timeframe, _age_since_close, _max_bars,
                    )
                    try:
                        log_activity(
                            "warning", "scanner",
                            f"STALE-FEED: {asset} ({strat_id}) last {strat_timeframe} bar "
                            f"{int(_age_since_close)}s past close — skipping to avoid trading on old prices",
                        )
                    except Exception:
                        pass
                    results.append(
                        _blocked_scan_row(
                            strat_id,
                            strategy_for_signal,
                            f"stale candle data: last bar {int(_age_since_close)}s past close (> {_max_bars:g} x {strat_timeframe} bars)",
                            asset=asset,
                            live_prices=live_prices,
                            use_live_price_for_signal_price=use_live_price_for_signal_price,
                        )
                    )
                    continue

            # Capture the source independently of the strategy's price and bar marker.
            try:
                source_bar_open = strat_df.index[-1].isoformat()
                source_close = _coerce_positive_float(strat_df["close"].iloc[-1])
            except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                source_bar_open = source_close = None
            panel_row = None
            if (strat_timeframe == "4h" and not use_live_price_for_signal_price
                    and strategy_for_signal.get("stage") == "paper"):
                try:
                    from forven.market_data import resolve_market_data_source
                    from forven.paper_panel import snapshot as paper_snapshot

                    panel_row = paper_snapshot(strat_df, asset, get_now(), resolve_market_data_source(),
                                               _kernel_execution_assumptions({}))
                except Exception:
                    log.debug("Paper study observation unavailable", exc_info=True)
            signal = get_signal(
                strat_id,
                strategy_for_signal,
                strat_df,
                strategy_instance=strategy_instance,
            )
            if not isinstance(signal, dict):
                signal = {"price": 0, "adx": 0, "entry_signal": False, "exit_signal": False}

            try:
                last_bar = strat_df.index[-1]
            except Exception:
                last_bar = None
            if last_bar is not None:
                signal.setdefault(
                    "bar_time",
                    last_bar.isoformat() if hasattr(last_bar, "isoformat") else str(last_bar),
                )

            # Live execution can use daemon-published mids, but paper trading
            # must preserve the closed-candle price that generated the signal.
            # Otherwise paper fills can appear outside the visible candle range
            # and no longer match the backtest contract.
            live_price = None
            if isinstance(live_prices, dict):
                live_price = _coerce_positive_float(live_prices.get(asset))
            if live_price is not None:
                signal["live_price"] = float(live_price)
                signal["live_price_source"] = "daemon_cache"
                if use_live_price_for_signal_price:
                    signal_price = _coerce_positive_float(signal.get("price"))
                    if signal_price is not None:
                        signal.setdefault("candle_price", float(signal_price))
                    signal["price"] = float(live_price)
                    signal["price_source"] = "daemon_cache"
                else:
                    signal.setdefault("price_source", "candle_close")
            else:
                signal.setdefault("price_source", "candle_close")

            results.append({
                "strategy_id": strat_id,
                "strategy": strategy_for_signal,
                "signal": signal,
                "source_bar_open": source_bar_open,
                "source_close": source_close,
                "source_timeframe": strat_timeframe,
                **({"_panel_row": panel_row} if panel_row else {}),
            })
        except Exception as e:
            log.error("Error scanning %s for asset %s: %s", strat_id, asset, e, exc_info=True)
            results.append(
                _blocked_scan_row(
                    strat_id,
                    strat,
                    f"signal evaluation error: {e}",
                    asset=asset,
                    live_prices=live_prices,
                    use_live_price_for_signal_price=use_live_price_for_signal_price,
                )
            )
            continue

    return results


def _btc_paper_scan_regime(state: object) -> dict:
    """Record the market detector separately from any label returned by a strategy."""
    if not isinstance(state, RegimeState) or state.asset != "BTC":
        return {}
    confidence = _coerce_positive_float(state.confidence)
    # Missing history and detector errors use RANGE_BOUND with confidence zero.
    if (not confidence or confidence > 1 or isinstance(state.confidence, bool)
            or _coerce_non_negative_float(state.adx) is None
            or _coerce_positive_float(state.atr_ratio) is None
            or _coerce_non_negative_float(state.rsi) is None):
        return {}
    label = normalize_regime_label(state.regime)
    return {"btc_scan_regime": label, "btc_scan_confidence": confidence} if label else {}


def _evaluate_signal_matrix(
    active_strategies: dict[str, dict],
    registry_active: dict[str, object],
    live_prices_for_scan: dict[str, float],
    asset_regimes: dict[str, object],
    relaxed_trade_filters: bool = False,
    use_live_price_for_signal_price: bool = True,
) -> tuple[dict[str, dict], list[dict]]:
    """Evaluate strategy signals without performing position actions."""
    from forven.execution_observations import scanner_provenance

    all_signals: dict[str, dict] = {}
    signal_rows: list[dict] = []

    # Group strategies by asset to avoid duplicate candle fetches.
    by_asset: dict[str, list[tuple[str, dict]]] = {}
    for strat_id, strat in active_strategies.items():
        by_asset.setdefault(strat["asset"], []).append((strat_id, strat))

    def scan_asset(asset: str, strats: list[tuple[str, dict]]) -> list[dict]:
        # Each regime check reads several settings. Reuse a connection on
        # this worker only, without caching values or pinning a transaction.
        with ExitStack() as stack:
            if not relaxed_trade_filters:
                try:
                    stack.enter_context(kv_read_scope())
                except (sqlite3.Error, OSError):
                    # Preserve ordinary per-read handling on a transient open
                    # failure. Never retry a partially evaluated group.
                    log.debug("Scanner KV connection reuse unavailable", exc_info=True)
            return _scan_asset_group(
                asset, strats, registry_active, asset_regimes.get(asset), live_prices_for_scan,
                relaxed_trade_filters, use_live_price_for_signal_price,
            )

    # Scan asset groups in parallel: each group fetches one candle batch once.
    with ThreadPoolExecutor(max_workers=max(1, len(by_asset))) as pool:
        futures = {pool.submit(scan_asset, asset, strats): asset for asset, strats in by_asset.items()}
        for future in as_completed(futures):
            try:
                scanned = future.result()
            except Exception as e:
                log.error("Asset scan task failed: %s", e, exc_info=True)
                continue

            evaluations: list[dict] = []
            evaluated_items: list[dict] = []
            for item in scanned:
                try:
                    strat_id = item["strategy_id"]
                    strat = item["strategy"]
                    signal = item["signal"]
                    all_signals[strat_id] = signal
                    signal_rows.append(item)

                    entry_mark = "ENTRY" if signal.get("entry_signal") else "-"
                    exit_mark = "EXIT" if signal.get("exit_signal") else "-"
                    # A scan with nothing to act on is recorded in
                    # scanner_signal_results below; logging it too wrote one
                    # line per strategy per scan (about 200k a day on a
                    # 440-strategy fleet, the largest single source in the log).
                    quiet = entry_mark == "-" and exit_mark == "-"
                    log.log(
                        logging.DEBUG if quiet else logging.INFO,
                        "[%s] %s @ $%.2f | ADX=%.1f | entry=%s | exit=%s",
                        strat_id, strat["asset"], signal["price"], signal.get("adx", 0),
                        entry_mark, exit_mark,
                    )

                    # Preserve entry precedence when both signals fire.
                    kind = "entry" if signal.get("entry_signal") else "exit" if signal.get("exit_signal") else "evaluate"
                    evaluation = {
                        "strategy_id": strat_id, "symbol": strat["asset"], "signal_type": kind,
                        "matched": not quiet, "price": signal.get("price"), "adx": signal.get("adx"),
                        "metrics": scanner_provenance(item),
                        "block_reason": (signal.get("block_reason") or "no_signal") if quiet else "evaluation_only",
                    }
                    # A pooled paper execution may run in a different context.
                    # Carry the original simulation status into fallback receipts.
                    if evaluation["metrics"]["simulation"]:
                        item["simulated_scan"] = True
                    # Ordinary paper deliberately bypasses regime gates for
                    # backtest parity. Classification is telemetry only.
                    if (strat["asset"] == "BTC" and strat.get("stage") == "paper"
                            and not strat.get("blocked_reason") and not use_live_price_for_signal_price
                            and not any(evaluation["metrics"][flag] for flag in (
                                "simulation", "paper_test_simulation", "forced_test_signal"
                            ))):
                        classification = _btc_paper_scan_regime(asset_regimes.get("BTC"))
                        if classification:
                            # Preliminary prints alone cannot prove an entry opportunity.
                            # Keep the detector's values outside the strategy's signal for
                            # use by a later kernel receipt, including a pooled fallback.
                            item["_btc_paper_scan"] = classification
                            evaluation["metrics"].update(classification, outcome="pending")
                    if not quiet:
                        evaluation["match_reason"] = signal.get("match_reason") or kind
                        evaluation["metrics"].update({
                            k: signal.get(k) for k in ("rsi", "macd", "bb_z", "regime") if signal.get(k) is not None
                        })
                    evaluations.append(evaluation)
                    evaluated_items.append(item)
                except Exception as e:
                    log.error("[%s] ERROR while recording signal: %s", item.get("strategy_id"), e, exc_info=True)
                    continue

            # Persist one completed asset group at a time. Do not hold a
            # writer open while waiting for other assets or invoking strategies.
            try:
                from forven.db import record_signal_results

                result_ids = record_signal_results(evaluations)
                for item, record, result_id in zip(evaluated_items, evaluations, result_ids, strict=True):
                    # A quiet preliminary evaluation can still be followed by
                    # a live kernel decision. Keep this out of the signal feed.
                    item["evaluation_result_id"] = result_id
                    if record["matched"]:
                        item["signal_result_ids"] = {record["signal_type"]: result_id}
            except Exception:
                log.debug("Failed to record scanner telemetry", exc_info=True)
            for item, record in zip(evaluated_items, evaluations):
                bar = item.pop("_panel_row", None)
                meta = record["metrics"]
                if (bar and meta.get("environment") == "paper" and not any(meta.get(flag) for flag in (
                        "simulation", "paper_test_simulation", "forced_test_signal"))):
                    try:
                        from forven.paper_panel import record as record_paper_bar
                        with get_db_best_effort(.025) as conn:
                            record_paper_bar(conn, bar)
                    except Exception:
                        log.debug("Paper study receipt unavailable", exc_info=True)
                    break

    return all_signals, signal_rows


def _force_high_activity_signals(signal_rows: list[dict]) -> list[dict]:
    """Force alternating entry/exit signals for paper test visualization mode."""
    forced_rows: list[dict] = []
    for item in signal_rows:
        strat_id = str(item.get("strategy_id") or "").strip()
        if not strat_id:
            continue

        signal = dict(item.get("signal") or {})
        open_trades = _get_open_trades(strat_id)
        strategy = {**(item.get("strategy") or {}), "paper_test_simulation": True}
        if any(_recorded_row_execution_lane(row) == "live" for row in open_trades):
            # Leave real exit signals intact. Never manufacture a live exit.
            forced_rows.append({**item, "strategy": strategy, "signal": signal})
            continue
        has_open_trade = len(open_trades) > 0

        price = _coerce_positive_float(signal.get("price"))
        if price is None and has_open_trade:
            first_open = open_trades[0]
            price = _coerce_positive_float(
                first_open.get("fill_entry_price")
                or first_open.get("entry_price")
                or first_open.get("signal_entry_price")
            )
        if price is None:
            # Can't issue deterministic trade actions without a valid price.
            signal["entry_signal"] = False
            signal["exit_signal"] = False
        else:
            signal["price"] = float(price)
            signal["entry_signal"] = not has_open_trade
            signal["exit_signal"] = has_open_trade
            signal["forced_test_signal"] = True

        forced_rows.append(
            {
                "strategy_id": strat_id,
                "strategy": strategy,
                "signal": signal,
                "source_bar_open": item.get("source_bar_open"),
                "source_close": item.get("source_close"),
                "source_timeframe": item.get("source_timeframe"),
                "simulated_scan": item.get("simulated_scan", False),
            }
        )
    return forced_rows


# Bounded worker pool for KERNEL-PAPER execution: each strategy's kernel replay +
# local (DB-only) fills are independent of every other strategy's (unique-open index
# is per strategy/asset/direction; each get_db() call opens its own connection;
# close_trade_record is only-if-open atomic). Live/legacy items are NEVER pooled —
# they share the exchange account and the portfolio-budget check, which must observe
# each prior open before admitting the next.
_EXEC_POOL_WORKERS = 8
# The running execution item's timing parts, so code deep inside dispatch (the
# kernel's candle read and walk) can report its share. Part of dispatch, not extra.
_ITEM_PARTS_LOCAL = threading.local()


def _add_item_part(name: str, started: float) -> float:
    """Add the time since ``started`` to the current item's ``name`` part; returns now."""
    now = time.monotonic()
    parts = getattr(_ITEM_PARTS_LOCAL, "parts", None)
    if isinstance(parts, dict):
        parts[name] = parts.get(name, 0.0) + (now - started)
    return now
# The running scan's execution timings (see _log_scan_timings); None outside a scan.
_SCAN_EXEC_TIMINGS: "contextvars.ContextVar[dict | None]" = contextvars.ContextVar(
    "forven_scan_exec_timings", default=None
)
# When the running scan must stop starting new paper work (time.monotonic()).
# Set only around the execution of strategies with no open position, and only
# when the caller gave the scan a time budget.
_SCAN_DEADLINE: "contextvars.ContextVar[float | None]" = contextvars.ContextVar(
    "forven_scan_deadline", default=None
)
# Paper strategies the last pass ran out of time for. They go first in the next
# pass, so a fleet too large for one pass is worked through in turn.
_DEFERRED_PAPER_IDS: set[str] = set()
_DEFERRED_PAPER_LOCK = threading.Lock()
# Flat higher-timeframe paper strategies already evaluated in the current bar
# bucket: strategy_id -> (timeframe, bar_bucket) where bar_bucket = int(now_ts // interval_s).
# Empty on process start so the first scan after restart always evaluates.
_MIDBAR_SKIP_MIN_INTERVAL_SECONDS = 3600
_PAPER_FLAT_BAR_BUCKET: dict[str, tuple[str, int]] = {}
_PAPER_FLAT_BAR_BUCKET_LOCK = threading.Lock()


def _clear_paper_flat_bar_bucket() -> None:
    """Clear the mid-bar flat-paper skip tracker (primarily for tests)."""
    with _PAPER_FLAT_BAR_BUCKET_LOCK:
        _PAPER_FLAT_BAR_BUCKET.clear()


def _strategy_bar_interval(strat: dict) -> tuple[str, int]:
    """Return ``(timeframe, interval_seconds)`` for a deployed strategy dict.

    Returns ``(tf, 0)`` when the timeframe is absent or not in ``INTERVAL_TO_MS``
    so unrecognized strategies are never skipped mid-bar.
    """
    params = strat.get("params") if isinstance(strat.get("params"), dict) else {}
    tf = str(strat.get("timeframe") or params.get("timeframe") or "").strip().lower()
    if not tf:
        return ("", 0)
    interval_ms = INTERVAL_TO_MS.get(tf, 0)
    if interval_ms <= 0:
        return (tf, 0)
    return (tf, int(interval_ms // 1000))


def _completed_flat_paper_bar(diagnostic: dict, bucket: tuple[str, int]) -> bool:
    """Only cache a finished, idle kernel walk of the latest closed candle on every leg."""
    if diagnostic.get("outcome") != "no_action" or diagnostic.get("blocked_reason") or diagnostic.get("reason"):
        return False
    tf, number = bucket
    expected_close = number * (INTERVAL_TO_MS[tf] // 1000)

    def complete(leg: dict | None) -> bool:
        return bool(
            leg and leg.get("execution_decision") == "kernel_managed"
            and leg.get("paper_evaluated_close_ts") == expected_close
        )

    if diagnostic.get("execution_decision") == "kernel_managed_container":
        coins = diagnostic.get("coins")
        legs = diagnostic.get("legs") or {}
        return bool(coins) and all(complete(legs.get(coin)) for coin in coins)
    return complete(diagnostic)


def _deferred_first(items: list[dict]) -> list[dict]:
    """``items`` with the strategies deferred by the last pass moved to the front."""
    with _DEFERRED_PAPER_LOCK:
        waiting = set(_DEFERRED_PAPER_IDS)
    if not waiting:
        return items
    return sorted(items, key=lambda item: str(item.get("strategy_id") or "") not in waiting)


def _execution_lane_summary(name: str, eligible: int, totals: dict[str, float]) -> str:
    # Worker-seconds, not wall time. Enrichment is part of candles and
    # simulation part of the walk. Only fixed fields belong in this summary.
    return (
        f"{name} started={int(totals.get('started', 0))}/{eligible}"
        f" item_sum={totals.get('item_s', 0.0):.1f}s"
        f" candles={totals.get('kernel_candles', 0.0):.1f}s enrich={totals.get('kernel_enrich', 0.0):.1f}s"
        f" walk={totals.get('kernel_walk', 0.0):.1f}s sim={totals.get('kernel_sim', 0.0):.1f}s"
    )


def _apply_execution_actions(
    signal_rows: list[dict],
    diagnostics_out: dict[str, dict] | None = None,
    timings_out: dict | None = None,
) -> list[str]:
    """Apply execution logic for a previously evaluated signal matrix.

    Kernel-PAPER strategies execute on a bounded thread pool (their work is local and
    per-strategy independent); everything else (live kernel, legacy engines) keeps the
    original sequential semantics on this thread, running CONCURRENTLY with the pool so
    a fresh entry lands seconds after its scan instead of behind the whole sweep.

    While ``_SCAN_DEADLINE`` is set (the scan arms it only for the rows with no
    open position) and that time has passed, the pooled paper strategies not yet
    started are left for the next pass, which takes them first. Live strategies
    and the priority exit lane are never deferred."""
    phase_started = time.monotonic()
    all_actions: list[str] = []
    account_equity = _get_account_equity()

    paper_kernel_enabled = _paper_kernel_execution_enabled()
    pooled: list[dict] = []
    serial: list[dict] = []
    for item in signal_rows:
        strat = item.get("strategy") or {}
        if str(item.get("strategy_id") or "") and paper_kernel_enabled and _is_kernel_paper_strategy(strat):
            pooled.append(item)
        else:
            serial.append(item)

    item_seconds: list[tuple[str, float]] = []
    part_totals: dict[str, float] = {}
    parts_lock = threading.Lock()

    serial_totals: dict[str, float] = {}
    pool_totals: dict[str, float] = {}

    def _timed(item: dict, lane: dict[str, float]) -> list[str]:
        started = time.monotonic()
        parts: dict[str, float] = {}
        _ITEM_PARTS_LOCAL.parts = parts
        try:
            return _apply_execution_action_item(item, account_equity, diagnostics_out, parts)
        finally:
            _ITEM_PARTS_LOCAL.parts = None
            with parts_lock:
                elapsed = time.monotonic() - started
                item_seconds.append((str(item.get("strategy_id") or ""), elapsed))
                lane["started"] = lane.get("started", 0) + 1
                lane["item_s"] = lane.get("item_s", 0.0) + elapsed
                for name, sec in parts.items():
                    lane[name] = lane.get(name, 0.0) + sec
                    # Keep the existing Scan timings item_parts format intact.
                    if name not in ("kernel_enrich", "kernel_sim"):
                        part_totals[name] = part_totals.get(name, 0.0) + sec

    deadline = _SCAN_DEADLINE.get()
    deferred: list[str] = []
    if deadline is not None:
        pooled = _deferred_first(pooled)

    def _pooled(item: dict) -> list[str]:
        # The pool starts its tasks in the order submitted, so once the budget
        # is spent everything still queued is skipped in a few milliseconds.
        if deadline is not None and time.monotonic() >= deadline:
            with parts_lock:
                deferred.append(str(item.get("strategy_id") or ""))
            return []
        return _timed(item, pool_totals)

    serial_started = time.monotonic()
    serial_seconds = 0.0
    if pooled:
        with ThreadPoolExecutor(max_workers=min(_EXEC_POOL_WORKERS, len(pooled))) as pool:
            futures = [pool.submit(_pooled, item) for item in pooled]
            for item in serial:
                all_actions.extend(_timed(item, serial_totals))
            serial_seconds = time.monotonic() - serial_started
            for future in futures:
                try:
                    all_actions.extend(future.result() or [])
                except Exception as e:  # the item fn catches; this is a pool-level fault
                    log.error("Execution pool task failed: %s", e, exc_info=True)
    else:
        for item in serial:
            all_actions.extend(_timed(item, serial_totals))
        serial_seconds = time.monotonic() - serial_started

    pool_tail = time.monotonic() - serial_started - serial_seconds if pooled else 0.0
    if deadline is not None:
        with _DEFERRED_PAPER_LOCK:
            _DEFERRED_PAPER_IDS.clear()
            _DEFERRED_PAPER_IDS.update(sid for sid in deferred if sid)
        if deferred:
            log.info(
                "Execution scan ran out of time: %d of %d paper strategies wait for the next pass, "
                "which takes them first",
                len(deferred), len(pooled),
            )

    if timings_out is None:
        timings_out = _SCAN_EXEC_TIMINGS.get()
    if timings_out is not None:
        # Headroom at submission is independent of thread scheduling. The
        # worker still makes the admission decision when its item starts.
        log.info(
            "Scan lanes (%s) submit_headroom=%s setup=%.1fs serial_thread=%.1fs pool_tail=%.1fs | %s | %s",
            str(timings_out.get("phase") or "ordinary"),
            "none" if deadline is None else f"{deadline - serial_started:+.1f}s",
            serial_started - phase_started, serial_seconds, pool_tail,
            _execution_lane_summary("serial", len(serial), serial_totals),
            _execution_lane_summary("pool", len(pooled), pool_totals),
        )
        timings_out["deferred"] = timings_out.get("deferred", 0) + len(deferred)
        timings_out["pooled"] = timings_out.get("pooled", 0) + len(pooled)
        timings_out["serial"] = timings_out.get("serial", 0) + len(serial)
        timings_out["serial_s"] = timings_out.get("serial_s", 0.0) + serial_seconds
        timings_out["item_s"] = timings_out.get("item_s", 0.0) + sum(sec for _, sec in item_seconds)
        timings_out.setdefault("items", []).extend(item_seconds)
        parts_out = timings_out.setdefault("parts", {})
        for name, sec in part_totals.items():
            parts_out[name] = parts_out.get(name, 0.0) + sec
    return all_actions


def _confirmed_flat_entry_hold(item: dict, before: dict | None) -> str | None:
    """Avoid a historical replay only when it cannot manage or open anything."""
    strat = item.get("strategy") or {}
    sid = str(item.get("strategy_id") or "")
    reason = strat.get("execution_identity_error")
    if (
        not sid or not reason or not strat.get("from_db") or strat.get("manage_live_exits_only")
        or before is None or any(r.get("status") not in {"FAILED", "CLOSED"} for r in before.values())
    ):
        return None
    # The audit snapshot is best effort and intentionally excludes legacy
    # empty IDs. Recheck all coins and both lanes with the exit reader. If the
    # ledger is busy we still have to attempt normal management.
    try:
        return None if _get_open_trades(sid) else str(reason)
    except (sqlite3.Error, OSError):
        return None


def _apply_execution_action_item(
    item: dict, account_equity: float, diagnostics_out: dict[str, dict] | None,
    part_seconds: dict[str, float] | None = None,
) -> list[str]:
    from forven.execution_observations import record_execution_outcome, trade_snapshot

    sid = str(item.get("strategy_id") or "")
    diagnostics = diagnostics_out if diagnostics_out is not None else {}
    marks = [time.monotonic()]
    before = trade_snapshot(sid)
    marks.append(time.monotonic())
    hold = _confirmed_flat_entry_hold(item, before)
    if hold:
        diagnostics[sid] = {
            "strategy_id": sid, "execution_decision": "manage_existing_only", "blocked_reason": hold,
        }
        actions = []
    else:
        actions = _dispatch_execution_action_item(item, account_equity, diagnostics)
    marks.append(time.monotonic())
    actions = [*actions, *_manage_paused_paper_legs(sid, item.get("strategy"), account_equity, diagnostics)]
    marks.append(time.monotonic())
    summary = record_execution_outcome(item, before, trade_snapshot(sid), diagnostics.get(sid, {}), actions)
    marks.append(time.monotonic())
    diagnostics.setdefault(sid, {}).update(summary)
    _portfolio.note("report", sid, diagnostics[sid], actions)
    if part_seconds is not None:
        for name, start, end in zip(("snapshot", "dispatch", "paused_legs", "record"), marks, marks[1:]):
            part_seconds[name] = part_seconds.get(name, 0.0) + (end - start)
    return actions


def _dispatch_execution_action_item(
    item: dict, account_equity: float, diagnostics_out: dict[str, dict] | None
) -> list[str]:
    """Execution dispatch for ONE evaluated strategy row. Never raises."""
    strat_id = str(item.get("strategy_id") or "")
    if not strat_id:
        return []
    try:
        strat = item["strategy"]
        signal = item["signal"]
        actions = None
        kernel_mode: str | None = None  # 'paper' | 'live'
        # Parity path: strategies with vectorized signals are managed by the shared
        # backtest kernel (paper trades == backtest trades; live takes the SAME
        # decisions with real fills).
        if _paper_kernel_execution_enabled() and _is_kernel_paper_strategy(strat):
            kernel_mode = "paper"
            # Keep the reader local to this paper item. KV values, including
            # the paper reset anchor, must reflect commits between reads.
            with ExitStack() as stack:
                try:
                    stack.enter_context(kv_read_scope())
                except (sqlite3.Error, OSError):
                    # Fall back only on entry. Never replay a partial dispatch.
                    log.debug("Paper dispatch KV reader unavailable", exc_info=True)
                container = _paper_container(strat_id, strat)
                if container:
                    actions = manage_container_via_kernel(
                        strat_id, strat, container[0], since=container[1],
                        account_equity=account_equity, diagnostics=diagnostics_out,
                    )
                else:
                    actions = manage_positions_via_kernel(
                        strat_id, strat, account_equity=account_equity, execution_type="paper", diagnostics=diagnostics_out,
                    )
        elif _live_kernel_execution_enabled() and _is_live_kernel_stage(strat):
            kernel_mode = "live"
            actions = manage_positions_via_kernel(
                strat_id, strat, account_equity=account_equity, execution_type="live", diagnostics=diagnostics_out,
            )

        if actions is KERNEL_IMPURE_REFUSED:
            # KCOPY-3: the purity guard refused this strategy as non-deterministic/
            # stateful. It is untrustworthy on ANY engine — never downgrade it to the
            # legacy per-bar engine (paper OR live), regardless of the legacy-fallback
            # flag. Quarantine: skip. (manage_positions_via_kernel already logged +
            # set the diagnostic; _signals_from_per_bar emits the one-shot log_activity
            # so the operator sees it once.)
            return []
        if actions is KERNEL_SKIP_SCAN:
            # Transient kernel failure — skip this strategy this scan. Do NOT fall
            # through to the legacy engine, whose entry timing / exit model / PnL
            # convention diverge from the backtest (would silently break parity).
            return []
        if actions is None:
            if strat.get("execution_contract"):
                # A verified promotion cannot opt into different sizing by
                # disabling the kernel. Legacy exits may still manage holdings.
                strat = {**strat, "execution_identity_error": (
                    strat.get("execution_identity_error")
                    or "Accepted sizing requires the shared execution kernel; legacy new entries are blocked"
                )}
            # actions is None means: kernel not attempted (disabled / not a kernel
            # stage) OR the strategy is genuinely non-vectorizable.
            if kernel_mode == "paper":
                if not _paper_legacy_fallback_enabled():
                    # Strict fail-closed (operator opted OUT of the fallback): a
                    # strategy that cannot run the kernel cannot reproduce its
                    # backtest, so flag non-parity and don't trade it.
                    if diagnostics_out is not None:
                        diagnostics_out[strat_id] = {
                            "strategy_id": strat_id,
                            "execution_decision": "non_vectorizable_no_parity",
                            "reason": "strategy exposes no vectorized generate_signals; "
                                      "not traded (paper_legacy_fallback_enabled is off)",
                            "runtime_type": str(strat.get("runtime_type") or strat.get("type") or ""),
                        }
                    log.warning(
                        "[%s] paper: non-vectorizable strategy has no parity engine; skipping "
                        "(paper_legacy_fallback_enabled is off)",
                        strat_id,
                    )
                    return []
                # Fallback ON (default): trade it on the legacy per-bar engine rather
                # than letting it silently never trade — but FLAG it loudly so the
                # operator knows it is NOT on the backtest-parity path (and must not be
                # promoted to live on these numbers).
                if diagnostics_out is not None:
                    diagnostics_out[strat_id] = {
                        "strategy_id": strat_id,
                        "execution_decision": "non_vectorizable_legacy",
                        "reason": "no vectorized generate_signals; traded on the legacy per-bar "
                                  "engine (NOT kernel/backtest parity)",
                        "runtime_type": str(strat.get("runtime_type") or strat.get("type") or ""),
                    }
                log.warning(
                    "[%s] paper: non-vectorizable strategy has no parity engine; trading on the "
                    "legacy per-bar engine (NOT backtest parity)",
                    strat_id,
                )
                try:
                    log_activity(
                        "warning", "scanner",
                        f"NON-PARITY: {strat_id} has no vectorized signals; traded on the legacy "
                        "per-bar engine (not kernel/backtest parity)",
                    )
                except Exception:
                    pass
            if kernel_mode == "live":
                # LIVE, non-vectorizable: the kernel can't reproduce it, but a REAL
                # open position must stay strategy-managed (entry AND exit) — going
                # dark would leave it protected only by resting exchange SL/TP. Fall
                # through to the legacy live engine (pre-kernel behaviour) and surface
                # the loss of backtest parity to the operator.
                if diagnostics_out is not None:
                    diagnostics_out[strat_id] = {
                        "strategy_id": strat_id,
                        "execution_decision": "live_non_vectorizable_legacy",
                        "reason": "no vectorized generate_signals; managed on the legacy live "
                                  "engine (NOT kernel/backtest parity)",
                        "runtime_type": str(strat.get("runtime_type") or strat.get("type") or ""),
                    }
                log.warning(
                    "[%s] live: non-vectorizable strategy has no parity kernel; managing on the "
                    "legacy live engine (not backtest parity)",
                    strat_id,
                )
                try:
                    log_activity(
                        "warning", "scanner",
                        f"LIVE-NON-PARITY: {strat_id} has no vectorized signals; managed on the "
                        "legacy live engine (not kernel/backtest parity)",
                    )
                except Exception:
                    pass
            actions = manage_positions(
                strat_id,
                strat,
                signal,
                account_equity=account_equity,
                diagnostics=diagnostics_out,
            )
        return list(actions or [])
    except Exception as e:
        log.error("[%s] ERROR while applying execution actions: %s", strat_id, e, exc_info=True)
        if diagnostics_out is not None:
            diagnostics_out.setdefault(strat_id, {}).update(execution_decision="failed", reason=str(e))
        return []


def _scan_trade_summary() -> tuple[int, int, float]:
    with get_db() as conn:
        open_c = conn.execute("SELECT COUNT(*) as c FROM trades WHERE status='OPEN'").fetchone()["c"]
        closed_c = conn.execute("SELECT COUNT(*) as c FROM trades WHERE status='CLOSED'").fetchone()["c"]
        closed_trades = conn.execute(
            f"SELECT pnl_pct FROM trades WHERE status='CLOSED' AND pnl_pct IS NOT NULL AND ({PAPER_EXIT_OK_SQL})"
        ).fetchall()
    total_pnl = sum(t["pnl_pct"] for t in closed_trades) if closed_trades else 0
    return int(open_c), int(closed_c), float(total_pnl)


def _jsonable_signal_map(all_signals: dict[str, dict]) -> dict[str, dict]:
    def _jsonable(v):
        if isinstance(v, (np.bool_, np.integer)):
            return int(v)
        if isinstance(v, np.floating):
            return float(v) if bool(np.isfinite(v)) else None
        if isinstance(v, float):
            return v if bool(np.isfinite(v)) else None
        if isinstance(v, bool):
            return v
        return v

    clean_signals: dict[str, dict] = {}
    for key, sig in all_signals.items():
        clean_signals[key] = {sig_key: _jsonable(sig_val) for sig_key, sig_val in sig.items()}
    return clean_signals


def _jsonable_diagnostics_map(diagnostics: dict[str, dict]) -> dict[str, dict]:
    def _jsonable(value):
        if isinstance(value, dict):
            return {str(k): _jsonable(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_jsonable(v) for v in value]
        if isinstance(value, (np.bool_, np.integer)):
            return int(value)
        if isinstance(value, np.floating):
            return float(value) if bool(np.isfinite(value)) else None
        if isinstance(value, float):
            return value if bool(np.isfinite(value)) else None
        if isinstance(value, bool):
            return value
        return value

    clean: dict[str, dict] = {}
    for key, payload in diagnostics.items():
        if not isinstance(payload, dict):
            continue
        clean[str(key)] = _jsonable(payload)
    return clean


def _build_signal_diagnostics(
    active_strategies: dict[str, dict],
    all_signals: dict[str, dict],
    loader_diagnostics: dict[str, dict],
    *,
    execution_allowed: bool,
) -> dict[str, dict]:
    diagnostics: dict[str, dict] = {str(k): dict(v) for k, v in loader_diagnostics.items() if isinstance(v, dict)}
    for strat_id, strat in active_strategies.items():
        signal = dict(all_signals.get(strat_id) or {})
        existing = diagnostics.get(strat_id, {})
        block_reason = signal.get("block_reason") or existing.get("blocked_reason")
        if block_reason:
            execution_decision = "blocked"
        elif signal:
            execution_decision = existing.get("execution_decision") or ("awaiting_execution" if execution_allowed else "signal_only")
        else:
            execution_decision = "skipped"
            block_reason = existing.get("blocked_reason") or "signal evaluation produced no result"
        diagnostics[strat_id] = {
            "strategy_id": strat_id,
            "runtime_source": signal.get("runtime_source") or strat.get("runtime_source") or existing.get("runtime_source"),
            "runtime_type": signal.get("runtime_type") or strat.get("runtime_type") or existing.get("runtime_type"),
            "family_type": signal.get("family_type") or strat.get("family_type") or existing.get("family_type"),
            "canonical_params": dict(strat.get("params") or existing.get("canonical_params") or {}),
            "bar_time": signal.get("bar_time") or existing.get("bar_time"),
            "direction": signal.get("direction") or existing.get("direction"),
            "entry_signal": bool(signal.get("entry_signal")),
            "exit_signal": bool(signal.get("exit_signal")),
            "execution_decision": execution_decision,
            "blocked_reason": block_reason,
            "last_runtime_error": existing.get("last_runtime_error"),
            "param_alias_resolutions": signal.get("param_alias_resolutions") or strat.get("param_alias_resolutions") or existing.get("param_alias_resolutions") or {},
            "param_unknown_params": signal.get("param_unknown_params") or strat.get("param_unknown_params") or existing.get("param_unknown_params") or [],
            "param_unsupported_rule_blobs": signal.get("param_unsupported_rule_blobs") or strat.get("param_unsupported_rule_blobs") or existing.get("param_unsupported_rule_blobs") or [],
        }
    return diagnostics


# RACE-1: in-process single-flight guard for the EXECUTION phase of a scan.
# run_scan is invoked from several callers that share ONE process (the scheduler
# thread, the API request thread, control_plane ops, the CLI), with no
# coordination — two execution scans could interleave on the same OPEN trade and
# each compute open/close/refresh actions for it. Serialize so only one execution
# scan runs at a time; a concurrent trigger degrades to a signal-only scan rather
# than racing. (Cross-PROCESS overlap is additionally bounded by the scheduler's
# per-job lock and the reduce-only / unique-open-index safety nets.)
_RUN_SCAN_EXEC_LOCK = threading.Lock()
_RUN_SCAN_EXEC_IS_LIVE_ONLY = False


def run_scan(
    *,
    execute_positions: bool = True,
    time_budget_seconds: float | None = None,
    live_only: bool = False,
) -> dict:
    """Run strategy evaluation, optionally applying execution actions.

    `execute_positions=False` performs a signal-only scan that does not open/close trades.

    ``time_budget_seconds`` (the scheduler passes most of the job's limit) is how
    long the pass may keep STARTING paper strategies that hold no position. At a
    bar close every paper walk is cold, and a large fleet then took longer than
    the limit: the job was reported failed, its thread kept the scheduler lock,
    and later passes were skipped (2026-11: 1,104 legs, 12 overruns in 48 h).
    With a budget the pass ends on time and the next one takes the rest first.

    The EXECUTION phase is single-flighted (RACE-1): if another execution scan is
    already running in this process, this call degrades to signal-only so two scans
    never interleave on the same open position. When a scheduled full scan arrives
    while a short bar-close ``live_only`` scan holds the lock, it waits briefly
    for the fast live pass to release so paper execution does not miss the bar's
    signal-freshness window.
    """
    global _RUN_SCAN_EXEC_IS_LIVE_ONLY
    if not (execute_positions and _scanner_execution_enabled()):
        return _run_scan_impl(execute_positions=execute_positions, live_only=live_only)
    acquired = _RUN_SCAN_EXEC_LOCK.acquire(blocking=False)
    if not acquired and not live_only and _RUN_SCAN_EXEC_IS_LIVE_ONLY:
        wait_limit = 60.0
        if time_budget_seconds is not None:
            wait_limit = max(1.0, min(wait_limit, float(time_budget_seconds) * 0.5))
        wait_started = time.monotonic()
        log.info(
            "run_scan: waiting up to %.1fs for bar-close live_only scan to finish before full execution pass.",
            wait_limit,
        )
        acquired = _RUN_SCAN_EXEC_LOCK.acquire(timeout=wait_limit)
        if acquired and time_budget_seconds is not None:
            waited = time.monotonic() - wait_started
            time_budget_seconds = max(1.0, float(time_budget_seconds) - waited)
    if not acquired:
        if live_only:
            log.debug("run_scan(live_only): an execution scan is already in progress — skipping duplicate fast pass.")
            return {"mode": "live_only_skipped", "actions": [], "signals": {}}
        log.warning(
            "run_scan: an execution scan is already in progress in this process — "
            "running SIGNAL-ONLY this tick to avoid interleaving on open positions."
        )
        return _run_scan_impl(execute_positions=False)
    _RUN_SCAN_EXEC_IS_LIVE_ONLY = bool(live_only)
    try:
        if time_budget_seconds is None:
            return _run_scan_impl(execute_positions=True, live_only=live_only)
        return _run_scan_impl(execute_positions=True, time_budget_seconds=time_budget_seconds, live_only=live_only)
    finally:
        _RUN_SCAN_EXEC_IS_LIVE_ONLY = False
        _RUN_SCAN_EXEC_LOCK.release()


def _open_position_strategy_ids() -> set[str] | None:
    """Strategies with an OPEN trade, or None when flatness cannot be established."""
    try:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT DISTINCT COALESCE(NULLIF(strategy_id, ''), strategy) AS sid FROM trades WHERE status = 'OPEN'"
            ).fetchall()
        return {str(r["sid"]) for r in rows if r["sid"]}
    except Exception as exc:
        log.debug("open-position priority lane: id load failed: %s", exc)
        return None


def _run_scan_impl(
    *,
    execute_positions: bool = True,
    time_budget_seconds: float | None = None,
    live_only: bool = False,
) -> dict:
    """Inner scan body. Call ``run_scan`` (the single-flight wrapper) instead."""
    # Per-step wall times, logged with the scan (2026-10-30: execution scans took
    # 220-335 s and no profiler could be attached on the operator's PC).
    step_seconds: dict[str, float] = {}
    exec_timings: dict = {}
    _SCAN_EXEC_TIMINGS.set(exec_timings)
    scan_started = step_started = time.monotonic()
    budget = None
    try:
        if time_budget_seconds is not None and float(time_budget_seconds) > 0:
            budget = float(time_budget_seconds)
    except (TypeError, ValueError):
        budget = None
    scan_deadline = None if budget is None else scan_started + budget
    _SCAN_DEADLINE.set(None)
    exec_timings["walk_cache_start"] = _kernel_walk_cache_stats()

    def _step(name: str) -> None:
        nonlocal step_started
        now = time.monotonic()
        step_seconds[name] = step_seconds.get(name, 0.0) + (now - step_started)
        step_started = now

    ensure_db_initialized()
    requested_execution = bool(execute_positions)
    execution_allowed = bool(requested_execution and _scanner_execution_enabled())
    if execution_allowed:
        scan_mode = "signal_execution"
    elif requested_execution:
        scan_mode = "signal_only_by_policy"
    else:
        scan_mode = "signal_only"

    # Initialize strategy registry (idempotent)
    try:
        from forven.strategies.registry import discover, get_active
        discover()
        registry_active = get_active()
    except Exception as e:
        log.debug("Strategy registry discover skipped: %s", e)
        registry_active = {}

    active_strategies = _load_deployed_strategies()
    if live_only:
        active_strategies = {
            sid: strat for sid, strat in active_strategies.items() if _is_live_priority_strategy(strat)
        }
    _step("load_strategies")
    relaxed_trade_filters = _scanner_bool_setting("relaxed_trade_filters_enabled", False)
    paper_test_mode = _paper_test_mode_enabled()
    if paper_test_mode:
        active_strategies = {
            sid: {**strat, "paper_test_simulation": True} for sid, strat in active_strategies.items()
        }
    paper_test_bypass_gates = _paper_test_bypass_gates_enabled()
    paper_test_high_activity = _paper_test_high_activity_enabled()
    paper_stage_local_execution_only = _paper_stage_local_execution_only_enabled()
    try:
        from forven.config import get_execution_mode

        execution_mode = get_execution_mode()
    except Exception:
        execution_mode = "paper"
    if execution_mode == "paper" and not relaxed_trade_filters:
        # Paper trading is a forward validation of the already-accepted
        # backtest. Regime labels may be displayed as telemetry, but they must
        # not add an unbacktested filter to entry/exit generation.
        relaxed_trade_filters = True
    if paper_test_bypass_gates and not relaxed_trade_filters:
        relaxed_trade_filters = True

    ts = get_now().strftime("%H:%M UTC")
    log.info("=" * 50)
    if execution_allowed:
        mode_detail = "signal+execution (direct)"
    elif requested_execution:
        mode_detail = "signal-only; execution disabled by policy"
    else:
        mode_detail = "signal-only"
    log.info(
        "Multi-strategy scan (%s) — %s (%d strategies)",
        mode_detail,
        ts,
        len(active_strategies),
    )
    if requested_execution and not execution_allowed:
        log.warning("Execution scan requested but scanner execution is disabled by policy.")
    if relaxed_trade_filters:
        if execution_mode == "paper":
            log.info("Paper mode: regime gates are bypassed to preserve backtest parity.")
        else:
            log.warning("Relaxed trade filters enabled: sentiment/regime gates are bypassed for execution testing.")
    if paper_test_high_activity:
        log.warning(
            "Paper test high-activity mode enabled: forcing alternating entry/exit signals for visual validation."
        )

    _step("setup")
    # Sync risk state on each scan cycle.
    sync_from_trades()
    _step("sync_trades")

    live_prices, live_price_age = _load_live_price_cache()
    live_prices_for_scan: dict[str, float] = {}
    use_live_price_for_signal_price = execution_mode != "paper"
    if live_prices and (live_price_age is None or live_price_age <= _PRICE_CACHE_STALE_SECONDS):
        live_prices_for_scan = live_prices
        if use_live_price_for_signal_price:
            log.info("Using daemon live price cache for execution marks (age=%.1fs)", float(live_price_age or 0.0))
        else:
            log.info(
                "Using daemon live price cache as telemetry; paper execution prices stay on closed candles (age=%.1fs)",
                float(live_price_age or 0.0),
            )
    elif live_prices:
        log.warning(
            "Daemon live price cache is stale (age=%.1fs); falling back to candle close prices",
            float(live_price_age or 0.0),
        )

    # Detect market regimes for all assets (cached, 5-min TTL)
    asset_regimes: dict[str, object] = {}
    try:
        from forven.regime import detect_regime

        for asset_name in set(s["asset"] for s in active_strategies.values()):
            asset_regimes[asset_name] = detect_regime(asset_name)
        if asset_regimes:
            regime_strs = [f"{a}={r.regime}" for a, r in asset_regimes.items()]
            log.info("Regimes: %s", " | ".join(regime_strs))
    except Exception as e:
        log.debug("Regime detection skipped: %s", e)
    _step("prices_regimes")

    # LIVE PRIORITY LANE + PAPER EXIT LANE: evaluate and execute ALL real-money live
    # strategies first (open exits before flat entries) so live fills never wait
    # behind the paper fleet's signal matrix or kernel execution pool. Next, run
    # paper strategies holding open positions so bar-close exits stay timely.
    # Disabled in high-activity test mode, whose forced signals rewrite the matrix.
    execution_diagnostics: dict[str, dict] = {}
    live_actions: list[str] = []
    live_signals: dict[str, dict] = {}
    live_rows: list[dict] = []
    live_ids: set[str] = set()
    priority_actions: list[str] = []
    priority_signals: dict[str, dict] = {}
    priority_rows: list[dict] = []
    priority_ids: set[str] = set()
    if execution_allowed and not paper_test_high_activity:
        held = _open_position_strategy_ids()
        # An unavailable ledger cannot certify any strategy as flat. Keep live
        # first and give every possible paper exit its normal priority pass.
        open_ids = set(active_strategies) if held is None else held & set(active_strategies)
        live_ids = {k for k, v in active_strategies.items() if _is_live_priority_strategy(v)}
        priority_ids = open_ids - live_ids
        if live_ids:
            log.info("Live priority lane: %d live strategies (%d open)", len(live_ids), len(live_ids & open_ids))
            live_strats_map = {k: v for k, v in active_strategies.items() if k in live_ids}
            # Pre-warm unique (asset, timeframe) 1500-bar enriched kernel frames in parallel
            # while _evaluate_signal_matrix runs, cutting live_execution kernel_candles from
            # ~25s serial down to ~0.03s of cache hits.
            prewarm_pool = None
            prewarm_futures = []
            from forven.sim.clock import is_sim_active as _is_sim_active

            if not _is_sim_active():
                _live_pairs = sorted({
                    (
                        str(s.get("asset") or "").strip().upper(),
                        str(s.get("timeframe") or (s.get("params") or {}).get("timeframe") or "1h").strip().lower() or "1h",
                    )
                    for s in live_strats_map.values()
                    if str(s.get("asset") or "").strip()
                })
                if _live_pairs:
                    _kb = _paper_kernel_history_bars()

                    def _warm_live_pair(pair: tuple[str, str]) -> None:
                        _a, _tf = pair
                        try:
                            _rf = fetch_candles(_a, bars=_kb, interval=_tf, venue_fallback=True)
                            if _rf is not None and not _rf.empty:
                                _shared_enriched_scan_frame(_rf, _a, _tf)
                        except Exception:
                            pass

                    prewarm_pool = ThreadPoolExecutor(max_workers=min(8, len(_live_pairs)))
                    prewarm_futures = [prewarm_pool.submit(_warm_live_pair, pair) for pair in _live_pairs]
            try:
                live_signals, live_rows = _evaluate_signal_matrix(
                    live_strats_map,
                    registry_active,
                    live_prices_for_scan,
                    asset_regimes,
                    relaxed_trade_filters=relaxed_trade_filters,
                    use_live_price_for_signal_price=use_live_price_for_signal_price,
                )
            finally:
                if prewarm_pool is not None:
                    for _f in prewarm_futures:
                        try:
                            _f.result(timeout=15.0)
                        except Exception:
                            pass
                    prewarm_pool.shutdown(wait=False)
            from forven import shared_pool as _live_pool_sort

            if _live_pool_sort.pool_active():
                _quality_scores = _live_pool_sort.load_strategy_quality_scores(live_ids)
                live_rows = sorted(
                    live_rows,
                    key=lambda r: _live_pool_sort.entry_sort_key(r, open_ids, quality_scores=_quality_scores),
                )
            else:
                live_rows = sorted(
                    live_rows,
                    key=lambda r: (0 if str(r.get("strategy_id") or "") in open_ids else 1),
                )
            _step("live_signals")
            exec_timings["phase"] = "live"
            with _portfolio.observe(live_ids, live_rows, get_db_best_effort):
                live_actions = _apply_execution_actions(live_rows, execution_diagnostics)
            _step("live_execution")
    if priority_ids:
        log.info("Priority exit lane: %d strategies with open positions", len(priority_ids))
        priority_signals, priority_rows = _evaluate_signal_matrix(
            {k: v for k, v in active_strategies.items() if k in priority_ids},
            registry_active,
            live_prices_for_scan,
            asset_regimes,
            relaxed_trade_filters=relaxed_trade_filters,
            use_live_price_for_signal_price=use_live_price_for_signal_price,
        )
        _step("priority_signals")
        exec_timings["phase"] = "priority"
        priority_actions = _apply_execution_actions(priority_rows, execution_diagnostics)
        _step("priority_execution")

    if live_only:
        _SCAN_DEADLINE.set(None)
        _SCAN_EXEC_TIMINGS.set(None)
        return {
            "mode": "live_only",
            "signals": live_signals,
            "actions": live_actions,
            "diagnostics": execution_diagnostics,
            "step_seconds": {k: round(v, 3) for k, v in step_seconds.items()},
        }

    handled_ids = live_ids | priority_ids
    rest_strategies = active_strategies
    if handled_ids:
        rest_strategies = {k: v for k, v in active_strategies.items() if k not in handled_ids}

    # Skip flat higher-timeframe kernel-paper strategies that already ran cleanly
    # inside the current bar bucket. Live/probation strategies, open-position exits,
    # deferred strategies, sub-hourly timeframes, and the first scan after restart
    # (when _PAPER_FLAT_BAR_BUCKET is empty) are never skipped.
    midbar_skipped_ids: set[str] = set()
    midbar_candidates: dict[str, tuple[str, int]] = {}
    midbar_skip_enabled = (
        execution_allowed
        and not paper_test_high_activity
        and _paper_kernel_execution_enabled()
        and _scanner_bool_setting("scanner_skip_flat_paper_midbar", True)
    )
    if midbar_skip_enabled:
        scan_now_ts = get_now().timestamp()
        with _DEFERRED_PAPER_LOCK:
            deferred_ids = set(_DEFERRED_PAPER_IDS)
        with _PAPER_FLAT_BAR_BUCKET_LOCK:
            for stale_sid in list(_PAPER_FLAT_BAR_BUCKET):
                if stale_sid not in rest_strategies:
                    del _PAPER_FLAT_BAR_BUCKET[stale_sid]
            bucket_snapshot = dict(_PAPER_FLAT_BAR_BUCKET)
        filtered_rest: dict[str, dict] = {}
        for sid, strat in rest_strategies.items():
            if _is_kernel_paper_strategy(strat):
                tf, interval_s = _strategy_bar_interval(strat)
                if interval_s >= _MIDBAR_SKIP_MIN_INTERVAL_SECONDS:
                    current_bucket = int(scan_now_ts // interval_s)
                    if sid not in deferred_ids and bucket_snapshot.get(sid) == (tf, current_bucket):
                        midbar_skipped_ids.add(sid)
                        continue
                    midbar_candidates[sid] = (tf, current_bucket)
            filtered_rest[sid] = strat
        rest_strategies = filtered_rest
        if midbar_skipped_ids:
            exec_timings["midbar_skipped"] = len(midbar_skipped_ids)
    else:
        with _PAPER_FLAT_BAR_BUCKET_LOCK:
            for stale_sid in list(_PAPER_FLAT_BAR_BUCKET):
                if stale_sid not in active_strategies:
                    del _PAPER_FLAT_BAR_BUCKET[stale_sid]

    if rest_strategies:
        rest_signals, rest_rows = _evaluate_signal_matrix(
            rest_strategies,
            registry_active,
            live_prices_for_scan,
            asset_regimes,
            relaxed_trade_filters=relaxed_trade_filters,
            use_live_price_for_signal_price=use_live_price_for_signal_price,
        )
    else:
        rest_signals, rest_rows = {}, []
    _step("signals")
    all_signals = {**live_signals, **priority_signals, **rest_signals}
    signal_rows = live_rows + priority_rows + rest_rows

    if paper_test_high_activity:
        signal_rows = _force_high_activity_signals(signal_rows)
        all_signals = {
            str(item.get("strategy_id") or ""): dict(item.get("signal") or {})
            for item in signal_rows
            if str(item.get("strategy_id") or "").strip()
        }
        rest_rows = signal_rows  # priority lane is disabled in this mode

    scan_ts = get_now().isoformat()
    loader_diagnostics = dict(_LAST_STRATEGY_LOAD_DIAGNOSTICS)
    scan_diagnostics = _build_signal_diagnostics(
        active_strategies,
        all_signals,
        loader_diagnostics,
        execution_allowed=execution_allowed,
    )
    if midbar_skipped_ids:
        from forven.execution_observations import SAME_BAR_WAIT

        for sid in midbar_skipped_ids:
            entry = scan_diagnostics.get(sid)
            # An expected wait is independent of any real loader or validation hold.
            if isinstance(entry, dict) and entry.get("execution_decision") == "skipped":
                entry["blocked_reason"] = None
                entry["skip_reason"] = SAME_BAR_WAIT

    _step("diagnostics")
    all_actions: list[str] = list(live_actions) + list(priority_actions)
    if execution_allowed:
        exec_timings["phase"] = "ordinary"
        _SCAN_DEADLINE.set(scan_deadline)
        try:
            all_actions.extend(_apply_execution_actions(rest_rows, execution_diagnostics))
        finally:
            _SCAN_DEADLINE.set(None)
        if midbar_candidates:
            with _DEFERRED_PAPER_LOCK:
                deferred_now = set(_DEFERRED_PAPER_IDS)
            with _PAPER_FLAT_BAR_BUCKET_LOCK:
                for sid, bucket in midbar_candidates.items():
                    if (sid not in deferred_now and rest_signals.get(sid)
                            and not rest_signals[sid].get("block_reason")
                            and _completed_flat_paper_bar(execution_diagnostics.get(sid, {}), bucket)):
                        _PAPER_FLAT_BAR_BUCKET[sid] = bucket
                    else:
                        _PAPER_FLAT_BAR_BUCKET.pop(sid, None)
        _step("execution")
        scan_diagnostics.update(execution_diagnostics)
    elif requested_execution:
        log.info("Execution scan degraded to signal-only by policy; scanner_execution_enabled=false.")
    else:
        log.info("Signal-only scan complete; execution actions skipped.")

    open_c, closed_c, total_pnl = _scan_trade_summary()
    log.info("Open: %d | Closed: %d | Total PnL: %+.1f%%", open_c, closed_c, total_pnl * 100)
    if all_actions:
        log.info("Actions: %s", ", ".join(all_actions))

    prior_state = kv_get("scanner_state", {}) or {}
    if not isinstance(prior_state, dict):
        prior_state = {}

    prior_signal_summary = prior_state.get("signal_summary", {}) if isinstance(prior_state.get("signal_summary"), dict) else {}
    prior_execution_summary = prior_state.get("execution_summary", {}) if isinstance(prior_state.get("execution_summary"), dict) else {}

    signal_summary = dict(prior_signal_summary)
    signal_summary.update(
        {
            "strategies": list(active_strategies.keys()),
            "signals": _jsonable_signal_map(all_signals),
            "price_cache_age_s": None if live_price_age is None else round(float(live_price_age), 3),
            "price_cache_fresh": bool(live_price_age is not None and live_price_age <= _PRICE_CACHE_STALE_SECONDS),
            "last_scan": scan_ts,
            "last_signal_scan": scan_ts,
        }
    )
    paper_test_state = kv_get("paper_service_state", {}) or {}
    paper_test_warning = None
    if paper_test_mode:
        warning_bits = ["Paper test mode is active"]
        if paper_test_bypass_gates:
            warning_bits.append("portfolio/stage gates are bypassed")
        if paper_test_high_activity:
            warning_bits.append("high-activity forcing is enabled")
        expires_at = None
        if isinstance(paper_test_state, dict):
            expires_at = str(paper_test_state.get("high_activity_test_expires_at") or "").strip() or None
        if expires_at:
            warning_bits.append(f"expires at {expires_at}")
        paper_test_warning = "; ".join(warning_bits)
    signal_summary["paper_test_mode"] = paper_test_mode
    signal_summary["paper_test_warning"] = paper_test_warning
    signal_summary["paper_stage_local_execution_only"] = paper_stage_local_execution_only

    execution_summary = dict(prior_execution_summary)
    if requested_execution:
        execution_summary.update(
            {
                "open_positions": open_c,
                "closed_trades": closed_c,
                "total_pnl_pct": round(total_pnl, 4),
                "actions_count": len(all_actions),
                "requested_execution": requested_execution,
                "execution_allowed": execution_allowed,
                "last_execution_scan": scan_ts,
                "last_execution_actions_count": len(all_actions),
                "paper_test_mode": paper_test_mode,
                "paper_test_warning": paper_test_warning,
                "paper_stage_local_execution_only": paper_stage_local_execution_only,
            }
        )

    state = {
        "strategies": signal_summary.get("strategies", []),
        "signals": signal_summary.get("signals", {}),
        "open_positions": execution_summary.get("open_positions", prior_state.get("open_positions", open_c)),
        "closed_trades": execution_summary.get("closed_trades", prior_state.get("closed_trades", closed_c)),
        "total_pnl_pct": execution_summary.get("total_pnl_pct", prior_state.get("total_pnl_pct", round(total_pnl, 4))),
        "price_cache_age_s": signal_summary.get("price_cache_age_s"),
        "price_cache_fresh": signal_summary.get("price_cache_fresh"),
        "requested_execution": requested_execution,
        "execution_requested": requested_execution,
        "execution_allowed": execution_allowed,
        "execution_enabled": execution_allowed,
        "mode": scan_mode,
        "actions_count": len(all_actions),
        "last_scan": scan_ts,
        "last_signal_scan": signal_summary.get("last_signal_scan", prior_state.get("last_signal_scan")),
        "last_execution_scan": execution_summary.get("last_execution_scan", prior_state.get("last_execution_scan")),
        "last_execution_actions_count": execution_summary.get("last_execution_actions_count", prior_state.get("last_execution_actions_count")),
        "paper_test_mode": paper_test_mode,
        "paper_test_warning": paper_test_warning,
        "paper_stage_local_execution_only": paper_stage_local_execution_only,
        "signal_summary": signal_summary,
        "execution_summary": execution_summary,
        "diagnostics": _jsonable_diagnostics_map(scan_diagnostics),
    }

    kv_set("scanner_state", state)
    _step("summary_state")
    _log_scan_timings(scan_mode, time.monotonic() - scan_started, step_seconds, exec_timings)
    _SCAN_EXEC_TIMINGS.set(None)

    log_activity(
        "info",
        "scanner",
        f"Scan complete ({scan_mode}) | {len(active_strategies)} strats | open={open_c} | actions={len(all_actions)}",
    )

    return all_signals


def _log_scan_timings(scan_mode: str, total: float, steps: dict[str, float], exec_timings: dict) -> None:
    """One log line with where a scan spent its time, slowest strategies included."""
    parts = [f"{name}={sec:.1f}s" for name, sec in steps.items() if sec >= 0.05]
    if "pooled" in exec_timings or "serial" in exec_timings:
        parts.append(
            "exec_items={pooled}pooled+{serial}serial serial_thread={serial_s:.1f}s item_sum={item_s:.1f}s".format(
                pooled=exec_timings.get("pooled", 0),
                serial=exec_timings.get("serial", 0),
                serial_s=exec_timings.get("serial_s", 0.0),
                item_s=exec_timings.get("item_s", 0.0),
            )
        )
        item_parts = exec_timings.get("parts") or {}
        if item_parts:
            parts.append("item_parts=" + ",".join(f"{name}:{sec:.1f}s" for name, sec in item_parts.items()))
        start = exec_timings.get("walk_cache_start")
        if isinstance(start, dict):
            now_stats = _kernel_walk_cache_stats()
            parts.append(
                "walk_cache=" + ",".join(
                    f"{name}:{now_stats[name] - int(start.get(name, 0))}" for name in ("hit", "miss", "expired")
                )
            )
        if exec_timings.get("deferred"):
            parts.append(f"deferred={int(exec_timings['deferred'])}")
        slowest = sorted(exec_timings.get("items", []), key=lambda pair: pair[1], reverse=True)[:5]
        if slowest:
            parts.append("slowest=" + ",".join(f"{sid}:{sec:.1f}s" for sid, sec in slowest))
    if exec_timings.get("midbar_skipped"):
        parts.append(f"midbar_skipped={int(exec_timings['midbar_skipped'])}")
    log.info("Scan timings (%s) total=%.1fs | %s", scan_mode, total, " ".join(parts))


def run_signal_scan() -> dict:
    """Run signal evaluation only (no position actions)."""
    return run_scan(execute_positions=False)


# ── P1-11: Pending Close Reconcile Recovery Sweep ───────────────────────────

_RECONCILE_MAX_AGE_MINUTES = 30  # Max age before auto-remediation


def _resolve_local_paper_close_price(asset: str, trade: dict, signal_data: dict) -> float | None:
    """Best-available CURRENT close price for a LOCAL paper trade the sweep must finalize, so
    it never writes an INCOMPLETE close (status CLOSED with no exit_price/pnl — which drops the
    trade from the equity curve AND the promotion gate; the E0006-E0016 "long closed with no
    PnL" rows). A local paper trade never reached an exchange, so there's no fill to wait for:
    price it at the live-cache mark, else the recorded entry (a neutral, COMPLETE 0-PnL close).
    Returns None only when even the entry is unknown (genuinely nothing to price with)."""
    a = str(asset or "").strip().upper()
    try:
        prices, age = _load_live_price_cache()
        mark = _coerce_positive_float((prices or {}).get(a))
        if mark and (age is None or age <= _PRICE_CACHE_STALE_SECONDS):
            return float(mark)
    except Exception:
        pass
    return (
        _coerce_positive_float(trade.get("entry_price"))
        or _coerce_positive_float((signal_data or {}).get("price"))
    )


def _prior_reconcile_size(signal_data: dict) -> float:
    """Confirmed quantity from earlier sweeps, including the original emergency attempt."""
    return _coerce_positive_float(signal_data.get(
        "reconcile_filled_size", signal_data.get("kill_switch_partial_filled_size"),
    )) or 0.0


def _check_sweep_lot(
    conn: sqlite3.Connection, trade: dict, vault: str | None, wallet: tuple[bool, str],
) -> None:
    """Recheck this exact open lot and the wallet behind the position snapshot."""
    from forven import live_netting
    from forven.daemon import account_scope
    from forven.exchange.entry_guard import account_tag
    from forven.exchange.hyperliquid import _configured_main_wallet
    from forven.exchange.risk import _trade_routed_address

    testnet, owner = wallet
    address = vault or _configured_main_wallet()
    current = conn.execute("SELECT * FROM trades WHERE id=? AND status='OPEN'", (trade["id"],)).fetchone()
    signals = parse_trade_signal_data(trade["signal_data"])
    if (not current or any(current[key] != value for key, value in trade.items())
            or not owner or owner != account_tag(address) or _resolve_hyperliquid_testnet() is not testnet
            or _trade_routed_address(trade) != vault or live_netting.active_for(vault)
            or not signals.get("pending_close_reconcile")
            or signals.get("netting_account") not in (None, maker_close.netting_account_tag(address, testnet))
            or signals.get("reconcile_account") not in (None, maker_close.netting_account_tag(address, testnet))):
        raise ValueError("Pending close wallet or lot changed")
    maker_close.require_entry_owner(conn, trade["id"], owner, testnet=testnet, scope_lookup=account_scope)


def _sweep_binding(trade: dict, claim: dict) -> str:
    """Bind the prior fills and emergency metadata through restart and receipt lookup."""
    from forven.portfolio.models import identity

    signals = parse_trade_signal_data(trade["signal_data"])
    signals.pop(maker_close.KEY, None)
    return identity({**trade, "signal_data": signals}, {k: v for k, v in claim.items() if k != "sweep_binding"})


def _finish_reconciled_exit(
    trade: dict, claim: dict, vault: str | None, wallet: tuple[bool, str],
) -> None:
    """Free a settled lot. Retire only its own stops on the original route."""
    from forven import live_netting
    from forven.daemon import account_scope
    from forven.exchange.entry_guard import account_tag
    from forven.exchange.hyperliquid import _configured_main_wallet
    from forven.exchange.risk import _trade_routed_address

    try:
        release(trade["id"])
        stop_oids = _trade_stop_oids(trade)
        if not stop_oids or live_netting.active_for(vault):
            return
        with get_db() as conn:
            row = conn.execute("SELECT * FROM trades WHERE id=? AND status='CLOSED'", (trade["id"],)).fetchone()
            if not row or any(row[k] != trade[k] for k in ("asset", "direction", "size", "book", "opened_at")):
                return
            maker_close.require_entry_owner(
                conn, trade["id"], wallet[1], testnet=wallet[0], scope_lookup=account_scope,
            )
        data = parse_trade_signal_data(row["signal_data"])
        last = data.get("last_maker_close") or {}
        if (data.get("netting") or last.get("client_id") != claim["client_id"]
                or last.get("account") != wallet[1] or _trade_routed_address(dict(row)) != vault
                or _resolve_hyperliquid_testnet() is not wallet[0]
                or account_tag(vault or _configured_main_wallet()) != wallet[1]):
            return
        _retire_trade_protection_orders(trade["asset"], vault, stop_oids=stop_oids, expected_wallet=wallet)
    except Exception:
        log.warning("Review protection cleanup for reconciled trade %s", trade["id"], exc_info=True)


def _retry_pending_close(
    trade: dict, vault: str | None, wallet: tuple[bool, str], close_size: float, exchange_size: float,
) -> str:
    """Reserve the actual signed IOC, including the limit and rounded size, before the first post."""
    from uuid import uuid4

    from forven.db import get_db_immediate
    from forven.exchange.entry_guard import account_tag
    from forven.exchange.hyperliquid import _build_order_cloids, close_position
    from forven.exchange.risk import _trade_routed_address, _UNRESOLVABLE_ROUTE
    from forven.trade_state import _normalize_trade_direction, is_local_only_paper_trade

    key = uuid4().hex
    client = str(_build_order_cloids(key, ["exit"])["exit"])
    buy = _normalize_trade_direction(trade["direction"]) == "short"
    testnet, owner = wallet
    signals = parse_trade_signal_data(trade["signal_data"])

    def check(address: str, network: bool, *, limit: float, units: float) -> None:
        if (network is not testnet or account_tag(address) != owner or not 0 < units <= close_size
                or not math.isfinite(limit) or limit <= 0):
            raise ValueError("Pending close terms changed")
        claim = {
            "network": "testnet" if testnet else "mainnet", "account": owner, "asset": trade["asset"],
            "buy": buy, "lot": trade["size"], "book": trade["book"], "entry": trade["fill_entry_price"],
            "phase": "ioc", "client_id": client, "units": units, "prior_filled": 0.0, "limit_price": limit,
            "sweep_exchange_size": exchange_size, "netting_account": signals.get("netting_account"),
            "sweep_account": maker_close.netting_account_tag(address, testnet),
        }
        claim["sweep_binding"] = _sweep_binding(trade, claim)
        with get_db_immediate() as conn:
            _check_sweep_lot(conn, trade, vault, wallet)
            peers = conn.execute(
                "SELECT * FROM trades WHERE status='OPEN' AND id<>? AND UPPER(TRIM(asset))=?",
                (trade["id"], trade["asset"].strip().upper()),
            )
            if any(not is_local_only_paper_trade(dict(peer))
                   and _trade_routed_address(dict(peer)) in (vault, _UNRESOLVABLE_ROUTE) for peer in peers):
                raise ValueError("Multiple trades claim this wallet position")
            if maker_close.KEY in signals:
                if signals[maker_close.KEY] != claim:
                    raise ValueError("Pending close order changed")
                return
            updated = json.dumps({**signals, maker_close.KEY: claim})
            conn.execute("UPDATE trades SET signal_data=? WHERE id=?", (updated, trade["id"]))
        trade["signal_data"] = updated
        signals[maker_close.KEY] = claim

    result = close_position(
        trade["asset"], close_size, "buy" if buy else "sell", testnet=testnet,
        vault_address=vault, expected_wallet=wallet, idempotency_key=key, sweep_check=check,
    )
    if maker_close.KEY not in signals:
        raise ValueError("Pending close was not submitted")
    return _record_reconcile_retry(trade, vault, wallet, result)


def _record_reconcile_retry(
    trade: dict, vault: str | None, wallet: tuple[bool, str], close_result: object,
) -> str:
    """Consume the owned IOC once, retaining the original lot for weighted emergency settlement."""
    from forven.execution_results import extract_filled_order_ids, parse_close_receipt
    from forven.portfolio.sizing import decimal
    from forven.trade_state import close_trade_record, trade_close_batch

    signal_data = parse_trade_signal_data(trade["signal_data"])
    claim = signal_data.pop(maker_close.KEY)
    if (not isinstance(close_result, dict) or close_result.get("close_pending")
            or close_result.get("close_account", wallet[1]) != wallet[1]
            or close_result.get("close_testnet", wallet[0]) is not wallet[0]
            or close_result.get("client_order_ids") not in (None, {"exit": claim["client_id"]})
            or not maker_close.matches_request(close_result, claim)
            or claim["account"] != wallet[1] or claim["sweep_binding"] != _sweep_binding(trade, claim)):
        return "retry_close_pending"
    refused = close_result.get("status") == "err" and bool(close_result.get("error"))
    if close_result.get("error") and not refused:
        return "retry_close_pending"
    receipt = parse_close_receipt(close_result, claim["units"])
    exchange_size = claim["sweep_exchange_size"]
    if not refused and (not receipt.fill_price or not receipt.filled_size):
        return "retry_close_pending"

    prior_size = _prior_reconcile_size(signal_data)
    prior_price = _coerce_positive_float(signal_data.get(
        "reconcile_fill_price", signal_data.get("kill_switch_partial_fill_price"),
    ))
    prior_ids = signal_data.get("exit_exchange_order_ids") or []
    if not isinstance(prior_ids, list):
        prior_ids = []
    order_ids = [str(oid) for oid in [signal_data.get("exit_exchange_order_id"), *prior_ids] if oid]
    new_ids = extract_filled_order_ids(close_result)
    if refused:
        if new_ids or receipt.filled_size or receipt.fill_price:
            return "retry_close_pending"
    elif (len(new_ids) != 1 or not new_ids[0].isdecimal() or int(new_ids[0]) <= 0
          or new_ids[0] in order_ids
          or (claim["buy"] and receipt.fill_price > claim["limit_price"])
          or (not claim["buy"] and receipt.fill_price < claim["limit_price"])):
        return "retry_close_pending"
    extra: dict[str, object] = {
        "reconcile_retry_outcome": "unfilled" if refused else receipt.outcome,
        "last_maker_close": {**claim, "filled": receipt.filled_size or 0.0},
        "reconcile_account": claim["sweep_account"],
    }
    settle = False
    average = None
    if not refused and receipt.filled_size:
        order_ids.extend(new_ids)
        if len(order_ids) == 1:
            extra["exit_exchange_order_id"] = order_ids[0]
        elif order_ids:
            extra["exit_exchange_order_id"] = None
            extra["exit_exchange_order_ids"] = order_ids

        total = float(decimal(prior_size) + decimal(receipt.filled_size))
        average = receipt.fill_price
        if prior_size:
            average = (
                math.fsum((prior_size / total * prior_price, receipt.filled_size / total * receipt.fill_price))
                if prior_price and receipt.fill_price else None
            )
        trade_size = _coerce_positive_float(trade.get("size"))
        extra.update({
            "reconcile_filled_size": total,
            "reconcile_fill_price": average,
            "reconcile_remaining_size": max(0.0, trade_size - total) if trade_size else None,
        })
        # A receipt for the remaining wallet balance can represent only part
        # of the original lot. Require both quantities to reconcile before
        # booking the weighted price, otherwise wait for a flat ledger read.
        if (
            receipt.outcome == "filled" and average and trade_size
            and math.isclose(receipt.filled_size, exchange_size, rel_tol=1e-12)
            and math.isclose(total, trade_size, rel_tol=1e-12)
        ):
            if signal_data.get("pending_close_reason"):
                extra["reconciled_close_reason"] = signal_data["pending_close_reason"]
            settle = True

    # Keep the original grace period and all earlier fills. Removing the
    # terminal marker and crediting its receipt are one SQLite transaction.
    with trade_close_batch() as batch:
        _check_sweep_lot(batch.connection, trade, vault, wallet)
        updated = json.dumps(signal_data if settle else {**signal_data, **extra})
        batch.connection.execute(
            "UPDATE trades SET signal_data=? WHERE id=?", (updated, trade["id"]),
        )
        if settle:
            closed = close_trade_record(
                trade["id"], exit_price=average, fill_exit_price=average, close_reason="reconcile_sweep_retry_close",
                close_price_source="reconcile_sweep", batch=batch, extra_signal_data=extra,
                expected_open_fields={**trade, "signal_data": updated},
            )
            if not closed or not closed.get("updated"):
                raise ValueError("Pending close lot changed")
    if refused:
        return "retry_close_failed:order refused"
    if settle:
        _finish_reconciled_exit(trade, claim, vault, wallet)
        return "retry_close_succeeded"
    return "retry_close_pending"


def _reconcile_maker_close(trade: dict, claim: dict, *, testnet: bool) -> str:
    """Read the exact signed order after a lost reply. Never issue a replacement here."""
    from forven.exchange.entry_guard import account_tag
    from forven.exchange.hyperliquid import _configured_main_wallet, pending_close_fill
    from forven.exchange.risk import _trade_routed_address, _UNRESOLVABLE_ROUTE

    def same_route() -> bool:
        return (_resolve_hyperliquid_testnet() is testnet and _trade_routed_address(trade) == vault
                and claim.get("network") == ("testnet" if testnet else "mainnet")
                and account_tag(vault or _configured_main_wallet()) == claim["account"])

    try:
        vault = _trade_routed_address(trade)
        if (vault == _UNRESOLVABLE_ROUTE or trade["execution_type"] != "live"
                or claim["asset"] != trade["asset"] or claim["lot"] != trade["size"]
                or claim["book"] != trade.get("book") or claim["entry"] != trade.get("fill_entry_price")
                or trade["direction"] != ("short" if claim["buy"] else "long")):
            return "maker_close_scope_changed"
        outcome = pending_close_fill(claim, testnet=testnet, vault_address=vault)
        if outcome is None:
            return "maker_close_unconfirmed"
        if not same_route():
            return "maker_close_scope_changed"
        filled, price = outcome.amount, outcome.price
        if "sweep_binding" in claim:
            result = (
                {"filled_size": filled, "exit_price": price, "order_id": outcome.legs[0]["oid"]}
                if filled else {"status": "err", "error": "No fill"}
            )
            return _record_reconcile_retry(trade, vault, (testnet, claim["account"]), result)
        if filled == trade["size"] and price:
            closed = close_trade_record(
                trade["id"], exit_price=price, fill_exit_price=price,
                close_reason="pending_close_reconcile_confirmed", close_price_source="maker_close_receipt",
                expected_close_client_id=claim["client_id"], close_receipt=outcome,
                expected_open_fields=trade,
                extra_signal_data={"reconcile_filled_size": filled, "reconcile_fill_price": price, **outcome.metadata()},
            )
            if not closed or not closed.get("updated"):
                return "maker_close_state_changed"
            _finish_reconciled_exit(trade, claim, vault, (testnet, claim["account"]))
            return "maker_close_confirmed"
        _settle_maker_reduction(trade["id"], claim["client_id"], outcome, expected=claim)
        return "maker_close_partial" if filled else "maker_close_no_fill"
    except Exception:
        log.warning("Unable to reconcile pending maker close %s", trade["id"], exc_info=True)
        return "maker_close_unconfirmed"


def sweep_pending_close_reconcile() -> dict:
    """P1-11: Sweep aged pending_close_reconcile trades and auto-remediate.

    For each aged trade:
    1. Query exchange truth state (is position still open?)
    2. If already flat on exchange: close locally.
    3. If still open: retry close.
    4. Record reconciliation outcome telemetry.
    """
    from forven import live_netting as _netting
    from forven.db import get_db, log_activity, kv_set
    from forven.exchange.entry_guard import account_tag
    from forven.exchange.hyperliquid import _configured_main_wallet
    from forven.portfolio.sizing import decimal
    from forven.trade_state import (
        _coerce_optional_float,
        _normalize_trade_direction,
        close_trade_record,
        is_local_only_paper_trade,
        parse_trade_signal_data,
    )
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(minutes=_RECONCILE_MAX_AGE_MINUTES)).isoformat()
    results = []

    # B-38(e): respect the configured network — never default to testnet on a
    # mainnet deployment (mirrors _resolve_hyperliquid_testnet / f08c8fc).
    testnet = _resolve_hyperliquid_testnet()

    # B-38(a)/(b): get_positions() returns {'positions': [...], 'marginSummary': ...}
    # and each entry is an {'position': {...}} assetPositions wrapper. Unwrap both
    # (same pattern as risk.py kill-switch / _normalize_exchange_positions).
    # RECON-1: cache one exchange snapshot PER sub-account (keyed by vault
    # address; None = master). Live positions live in per-direction book
    # sub-accounts (Approach C), so a master-only read reports a routed long/
    # short as ABSENT and would ghost-close a still-live position — the exact
    # bug 28559eb8 fixed in read_open_trades. Read each trade's ROUTED account.
    _positions_cache: dict[tuple[bool, str], dict] = {}

    def _exchange_open_size(
        target_asset: str, vault: str | None, direction: str, wallet: tuple[bool, str],
    ) -> float | None:
        """Absolute open size for ``target_asset`` on the trade's routed account
        (``vault`` sub-account, or master when ``vault`` is None). 0.0 when flat,
        or None when exchange truth is unavailable — callers MUST fail OPEN on
        None (never treat an unreadable account as 'position gone')."""
        snap = _positions_cache.get(wallet)
        if snap is None:
            try:
                from forven.exchange.hyperliquid import get_positions

                payload = get_positions(
                    testnet=testnet, expected_wallet=wallet, **({"account_address": vault} if vault else {})
                )
                # Validate the complete routed wallet. A malformed position is
                # unknown, never confirmation that this pending exit filled.
                positions = _netting.verified_exchange_positions(payload)
                by_asset = {row["asset"]: row for row in positions}
                if len(by_asset) != len(positions):
                    raise ValueError("Ambiguous duplicate wallet positions")
                snap = {"ok": True, "by_asset": by_asset}
            except Exception as exc:
                log.warning(
                    "Reconcile sweep: exchange position query failed (account=%s): %s",
                    vault or "master",
                    exc,
                )
                snap = {"ok": False, "by_asset": {}}
            _positions_cache[wallet] = snap
        if not snap.get("ok"):
            return None
        position = snap["by_asset"].get(target_asset)
        if position is None:
            return 0.0
        if position["direction"] != direction:
            log.warning("Reconcile sweep: %s wallet side differs from the pending lot", target_asset)
            return None
        return float(position["size"])

    with get_db() as conn:
        # Find OPEN trades with pending_close_reconcile flag
        trades = conn.execute(
            """SELECT id, asset, direction, size, execution_type, signal_data, opened_at, book,
                      signal_exit_price, fill_exit_price, entry_price, fill_entry_price,
                      strategy, strategy_id
               FROM trades
               WHERE status = 'OPEN'
               ORDER BY opened_at ASC"""
        ).fetchall()

    for row in trades:
        trade = dict(row)
        signal_data = parse_trade_signal_data(trade.get("signal_data"))
        if not signal_data.get("pending_close_reconcile"):
            continue

        # B-38(d): the writer (mark_trade_pending_close_reconcile) stores
        # 'pending_close_reconcile_at' — read that key so the 30-minute grace
        # period is honored instead of falling back to opened_at.
        requested_at = (
            signal_data.get("pending_close_reconcile_at")
            or signal_data.get("pending_close_reconcile_requested_at")  # legacy key
            or trade.get("opened_at")
        )
        if requested_at and requested_at > cutoff:
            continue  # Not yet aged — skip

        trade_id = trade["id"]
        asset = str(trade.get("asset") or "").strip().upper()
        outcome = "unknown"
        vault: str | None = None

        if "pending_maker_close" in signal_data:
            outcome = _reconcile_maker_close(trade, signal_data["pending_maker_close"], testnet=testnet)
        elif is_local_only_paper_trade(trade):
            # Local-only paper trades never reached the exchange, so there is no
            # exchange truth to reconcile against. Paper closes are local by
            # design: close at the exit price recorded when the close was
            # requested. Resolve it from the pending-close metadata so the close
            # finalizes WITH a price (the recurring "unknown close" was this
            # branch closing with no price while a usable one sat in signal_data).
            # close_trade_record falls back to the row's signal_exit_price when
            # this is None, and only marks the close incomplete when NO price
            # exists anywhere — never fabricated.
            sweep_exit_price = None
            for _exit_key in (
                "pending_close_requested_exit_price",
                "pending_close_requested_execution_price",
                "pending_close_mid_price",
            ):
                sweep_exit_price = _coerce_optional_float(signal_data.get(_exit_key))
                if sweep_exit_price is not None:
                    break
            _local_price_source = "reconcile_sweep_paper_local"
            if sweep_exit_price is None and _coerce_optional_float(trade.get("signal_exit_price")) is None:
                # No pending price AND no recorded signal_exit_price → close_trade_record would
                # write an INCOMPLETE close (status CLOSED, no exit_price/pnl — the E0006-E0016
                # "long closed with no PnL" rows, which also drop from the promotion gate). A
                # local paper trade never reached an exchange, so it can always be priced: use
                # the current mark (live cache), else the entry (a neutral, COMPLETE close).
                sweep_exit_price = _resolve_local_paper_close_price(asset, trade, signal_data)
                _local_price_source = "reconcile_sweep_paper_local_mark"
            close_trade_record(
                trade_id,
                signal_exit_price=sweep_exit_price,
                exit_price=sweep_exit_price,
                close_reason="reconcile_sweep_paper_local_close",
                close_price_source=_local_price_source,
                only_if_open=True,
            )
            outcome = "closed_locally_paper_local"
            exchange_size = None
            has_position = None
        else:
            # RECON-1: resolve the trade's routed sub-account so the exchange
            # truth check reads where the position actually lives, not master.
            from forven.exchange.risk import _UNRESOLVABLE_ROUTE, _trade_routed_address, settle_verified_flat_trade

            vault = _trade_routed_address(trade)
            if vault == _UNRESOLVABLE_ROUTE:
                # An unknown account must never be treated as a flat master wallet.
                has_position = None
            elif _netting.active_for(vault):
                # The netting engine owns reconciliation of shared positions.
                continue
            else:
                try:
                    wallet = (testnet, account_tag(vault or _configured_main_wallet()))
                    with get_db() as conn:
                        _check_sweep_lot(conn, trade, vault, wallet)
                    exchange_size = _exchange_open_size(
                        asset, vault, _normalize_trade_direction(trade.get("direction")), wallet,
                    )
                    with get_db() as conn:
                        _check_sweep_lot(conn, trade, vault, wallet)
                    has_position = None if exchange_size is None else exchange_size > 0
                except Exception:
                    log.warning("Reconcile sweep: wallet or lot changed for %s", trade_id, exc_info=True)
                    has_position = None

        if "pending_maker_close" in signal_data or outcome == "closed_locally_paper_local":
            pass
        elif has_position is False:
            unique_lot = not any(
                peer["id"] != trade_id and str(peer["asset"]).strip().upper() == asset
                and not is_local_only_paper_trade(dict(peer))
                and _trade_routed_address(dict(peer)) in {vault, _UNRESOLVABLE_ROUTE}
                for peer in trades
            )
            closed = settle_verified_flat_trade(
                trade, testnet=testnet, account_address=vault, unique_lot=unique_lot,
                close_reason="reconcile_sweep_exchange_flat", expected_wallet=wallet,
            )
            outcome = "closed_locally_exchange_flat" if closed and closed.get("updated") else "close_state_changed"
        elif has_position is True:
            # Still open on exchange — retry close
            try:
                # B-38(c): close_position requires a size; use the trade's own
                # size (fall back to the exchange position size) and the side
                # that reduces the trade's direction.
                try:
                    trade_size = abs(float(trade.get("size") or 0))
                except (TypeError, ValueError):
                    trade_size = 0.0
                # Bound by both the routed wallet and this lot. A stale or
                # larger wallet snapshot must not authorize a second close
                # for quantity already confirmed by an earlier receipt.
                remaining = float(decimal(trade_size) - decimal(_prior_reconcile_size(signal_data)))
                if trade_size > 0 and remaining <= 0:
                    raise RuntimeError("lot already filled but wallet not flat; reconciliation required")
                close_size = min(remaining, exchange_size) if trade_size > 0 else exchange_size
                # Another pending trade on the same account must not reuse
                # the snapshot taken before this order.
                _positions_cache.pop(wallet, None)
                outcome = _retry_pending_close(trade, vault, wallet, close_size, exchange_size)
            except Exception as exc:
                log.warning("Reconcile retry close failed for %s/%s: %s", trade_id, asset, exc)
                outcome = f"retry_close_failed:{exc}"
        else:
            # RECON-1: exchange truth unavailable (the routed-account read
            # failed). A read failure must NOT be treated as 'position gone' —
            # that is the ghost-close trap. Leave the trade OPEN/pending; the
            # next sweep (every 15 min) retries once the account is readable.
            outcome = "skipped_exchange_unreachable"

        entry = {
            "trade_id": trade_id,
            "asset": asset,
            "strategy_id": trade.get("strategy_id") or trade.get("strategy"),
            "outcome": outcome,
            "age_minutes": round((now - datetime.fromisoformat(requested_at.replace("Z", "+00:00"))).total_seconds() / 60, 1) if requested_at else None,
            "resolved_at": now.isoformat(),
        }
        results.append(entry)
        log.info("Reconcile sweep [%s]: %s — %s", trade_id, asset, outcome)

    resolved = sum(r["outcome"] in {
        "closed_locally_paper_local", "closed_locally_exchange_flat", "retry_close_succeeded",
        "maker_close_confirmed", "maker_close_partial", "maker_close_no_fill",
    } for r in results)
    summary = {
        "swept_at": now.isoformat(),
        "max_age_minutes": _RECONCILE_MAX_AGE_MINUTES,
        "resolved_count": resolved,
        "pending_count": len(results) - resolved,
        "results": results,
    }

    if results:
        log_activity("info", "reconcile-sweep", f"Reconciled {resolved} of {len(results)} pending closes", summary)

    kv_set("reconcile_sweep_state", summary)
    return summary


# ── P4-2: Signal freshness guard ────────────────────────────────────────────

_MAX_SIGNAL_AGE_SECONDS = 300  # 5 minutes — max age before execution skips


def check_signal_freshness(signal_timestamp: str | None, max_age_seconds: int = _MAX_SIGNAL_AGE_SECONDS) -> tuple[bool, float]:
    """P4-2: Check if a signal is fresh enough for execution.

    Returns (is_fresh, age_seconds).
    """
    stamp = _parse_iso_ts(signal_timestamp)
    if stamp is None:
        return False, float("inf")
    age = (get_now() - stamp).total_seconds()
    return 0 <= age <= max_age_seconds, age
