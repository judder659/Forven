"""Portfolio risk manager — enforces position limits, correlation groups, budget caps.

Kill-switch: 10% drawdown from high-water mark → close all, halt trading.
Daily limit: 5% daily loss → done for the day.
Per-trade: 2% max risk per trade.
"""

import json
import math
import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta

from forven import position_caps
from forven.db import (
    _bump_kv_write_generation,
    get_db,
    get_db_immediate,
    kv_get,
    kv_set,
    kv_set_best_effort,
    kv_set_many,
    kv_set_many_best_effort,
    log_activity,
    next_container_id,
    normalize_strategy_symbol_strict,
)
from forven.sim.clock import get_now, get_today, sim_kv_key
from forven.system_pause import is_system_paused
from forven.trade_state import (
    close_trade_record,
    is_local_only_paper_trade,
    mark_trade_pending_close_reconcile,
    parse_trade_signal_data,
)

log = logging.getLogger("forven.exchange.risk")

_POSITION_LOCK = threading.Lock()
_RISK_STATE_LOCK = threading.RLock()
_KILL_SWITCH_CLOSE_MAX_ATTEMPTS = 3
_KILL_SWITCH_CLOSE_INITIAL_BACKOFF_SECONDS = 0.25
# M8: escalating emergency-close slippage across retries — a fixed 3% IOC won't
# fill in the violent move that fired the kill-switch, so widen the marketable
# limit each attempt (bounded by close_position's hard ceiling). Index by
# (attempt - 1), clamped to the last tier.
_KILL_SWITCH_CLOSE_SLIPPAGE_BPS = (300.0, 600.0, 1000.0)
# M2: how long a failed-open (pending_open_reconcile, no exchange order id) trade
# may have its risk slot freed before the rebuild re-counts it. Bounds the window
# in which a filled-but-id-never-recorded position is invisible to the risk
# budget; the exchange-verify path closes a genuinely-unfilled trade within it.
_PENDING_OPEN_SLOT_FREE_SECONDS = 180.0

# Risk configuration profiles
_TESTNET_LIMITS = {
    "portfolio_budget": 0.02,
    "per_strategy_max": 0.01,
    "max_drawdown": 0.10,
    "daily_loss_limit": 0.05,
    "max_risk_per_trade": 0.02,
}
_MAINNET_LIMITS = {
    "portfolio_budget": 0.01,
    "per_strategy_max": 0.005,
    "max_drawdown": 0.05,
    "daily_loss_limit": 0.03,
    "max_risk_per_trade": 0.01,
}

# Backward-compatible static defaults (testnet profile).
PORTFOLIO_BUDGET = _TESTNET_LIMITS["portfolio_budget"]
PER_STRATEGY_MAX = _TESTNET_LIMITS["per_strategy_max"]
MAX_DRAWDOWN = _TESTNET_LIMITS["max_drawdown"]
DAILY_LOSS_LIMIT = _TESTNET_LIMITS["daily_loss_limit"]
MAX_RISK_PER_TRADE = _TESTNET_LIMITS["max_risk_per_trade"]

# Execution types that represent simulated/paper trades. These run as
# isolated per-session sandboxes (local-sim rows, not real orders on a shared
# wallet), so can_open() scopes their concurrency/exposure limits to the
# owning strategy/session rather than counting them against the single global
# live cap. Live trades share one real Hyperliquid wallet, so they remain
# pooled (global) and keep one net position per asset.
_PAPER_EXECUTION_TYPES = {"paper", "paper_challenger", "simulation"}


def _coerce_non_negative_float(value: object) -> float | None:
    try:
        parsed = float(value)
    except Exception:
        return None
    if parsed < 0:
        return None
    return parsed


def _orders_resolve_to_mainnet() -> bool:
    """Whether live orders from this instance hit the Hyperliquid MAINNET endpoint.

    RISK-NET-1: real-capital protections used to key off ``execution_mode``, but
    ``get_execution_mode`` only ever returns ``paper`` or ``live`` while the
    network an order hits is resolved from the credentials' ``USE_TESTNET``
    (``resolve_configured_testnet``, the same resolution the mainnet guard uses).
    A mainnet deploy left in mode ``paper`` therefore ran on the looser testnet
    profile and skipped the margin and daily-loss checks. Never raises; an
    unresolvable network reads as testnet, preserving the mode-based behavior.
    """
    try:
        from forven.exchange.hyperliquid import resolve_configured_testnet

        return not resolve_configured_testnet()
    except Exception:  # noqa: BLE001 — risk lookups must never break the open path
        log.warning("Could not resolve the Hyperliquid network for risk limits", exc_info=True)
        return False


# RISK-BOUND-1: absolute sanity bounds on operator risk overrides, on every
# network. Mainnet is tighter still (its profile is a ceiling, RISK-NET-2).
# A non-finite, zero or negative override is ignored (the profile default
# stands): NaN in particular compares False against every limit, so a NaN
# daily-loss limit used to mean "never halt".
_MAX_RISK_PER_TRADE_CEILING = 0.10
_MAX_DAILY_LOSS_CEILING = 0.50


def _bounded_limit_override(raw: object, key: str, ceiling: float) -> float | None:
    """Percent override -> fraction in (0, ceiling], or None to keep the default."""
    try:
        fraction = float(raw) / 100.0
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fraction) or fraction <= 0:
        log.warning("Ignoring invalid risk override %s=%r", key, raw)
        return None
    if fraction > ceiling:
        log.warning(
            "Risk override %s=%.2f%% exceeds the %.0f%% bound; clamping", key, fraction * 100, ceiling * 100
        )
        return ceiling
    return fraction


_clamp_warnings: dict[str, tuple[float, float, float]] = {}
_clamp_lock = threading.Lock()


def _warn_clamp(key: str, requested: float, ceiling: float) -> None:
    """Log changes immediately and repeat an unchanged warning at most hourly."""
    now = time.monotonic()
    with _clamp_lock:
        previous = _clamp_warnings.get(key)
        if previous and previous[:2] == (requested, ceiling) and now - previous[2] < 3600:
            return
        _clamp_warnings[key] = (requested, ceiling, now)
    log.warning("Risk override %s=%.4f exceeds the mainnet ceiling %.4f; clamping", key, requested, ceiling)


def _get_risk_limits() -> dict[str, float]:
    """Return active risk limits based on the resolved network, merged with user settings."""
    from forven import config as cfg

    mode = str(cfg.get_execution_mode() or "paper").strip().lower()
    on_mainnet = mode == "mainnet" or _orders_resolve_to_mainnet()
    base_limits = dict(_MAINNET_LIMITS) if on_mainnet else dict(_TESTNET_LIMITS)

    # Override with user settings if they exist
    try:
        raw_settings = kv_get("forven:settings", {})
    except Exception:
        raw_settings = {}
    settings = raw_settings if isinstance(raw_settings, dict) else {}
    if not settings:
        return base_limits

    # max_drawdown_pct (e.g. 30 -> 0.30)
    # Clamp to [1%, 30%] — values outside this range indicate misconfiguration.
    try:
        if "max_drawdown_pct" in settings:
            raw_dd = float(settings["max_drawdown_pct"]) / 100.0
            if not math.isfinite(raw_dd):
                raise ValueError("non-finite max_drawdown_pct")
            if raw_dd > 0.30:
                log.warning(
                    "max_drawdown_pct override %.1f%% exceeds 30%% cap — clamping to 30%%",
                    raw_dd * 100,
                )
                raw_dd = 0.30
            elif raw_dd < 0.01:
                log.warning(
                    "max_drawdown_pct override %.2f%% below 1%% floor — clamping to 1%%",
                    raw_dd * 100,
                )
                raw_dd = 0.01
            base_limits["max_drawdown"] = raw_dd
    except Exception:
        pass

    # max_risk_per_trade_pct or legacy max_position_size_pct (e.g. 10 -> 0.10)
    try:
        raw_risk_per_trade = settings.get("max_risk_per_trade_pct")
        if raw_risk_per_trade is None:
            raw_risk_per_trade = settings.get("max_position_size_pct")
        risk_fraction = _bounded_limit_override(
            raw_risk_per_trade, "max_risk_per_trade_pct", _MAX_RISK_PER_TRADE_CEILING
        )
        if risk_fraction is not None:
            base_limits["max_risk_per_trade"] = risk_fraction
    except Exception:
        pass

    # max_daily_loss_pct (e.g. 2 -> 0.02)
    try:
        if "max_daily_loss_pct" in settings:
            daily_fraction = _bounded_limit_override(
                settings["max_daily_loss_pct"], "max_daily_loss_pct", _MAX_DAILY_LOSS_CEILING
            )
            if daily_fraction is not None:
                base_limits["daily_loss_limit"] = daily_fraction
    except Exception:
        pass

    # legacy max_daily_loss (USD -> pct of initial_capital)
    try:
        if "max_daily_loss_pct" not in settings and "max_daily_loss" in settings and "initial_capital" in settings:
            cap = float(settings["initial_capital"])
            if cap > 0:
                daily_fraction = _bounded_limit_override(
                    float(settings["max_daily_loss"]) / cap * 100.0, "max_daily_loss", _MAX_DAILY_LOSS_CEILING
                )
                if daily_fraction is not None:
                    base_limits["daily_loss_limit"] = daily_fraction
    except Exception:
        pass

    if on_mainnet:
        # RISK-NET-2: on real capital the mainnet profile is a ceiling, not a
        # default. Saved settings routinely carry testnet-era values (e.g. the
        # seeded max_risk_per_trade_pct=10, max_drawdown_pct=30) that would
        # otherwise loosen it silently. Overrides may tighten, never loosen.
        for key, ceiling in _MAINNET_LIMITS.items():
            if float(base_limits.get(key, ceiling)) > ceiling:
                requested = float(base_limits[key])
                base_limits[key] = ceiling
                _warn_clamp(key, requested, ceiling)
            else:
                with _clamp_lock:
                    _clamp_warnings.pop(key, None)

    return base_limits


def max_risk_per_trade_limit() -> float:
    """The ACTIVE per-trade risk cap as an equity fraction (0.02 = 2%).

    Mode-aware (testnet vs mainnet profile) and honoring the operator's
    max_risk_per_trade_pct / legacy max_position_size_pct override. This is
    the same number can_open's Rule 0b enforces; exposed so profile SELECTION
    (gauntlet execution-profile stamping) can constrain its search grid to
    policy — kernel-parity callers legitimately skip the order-time cap
    (enforce_risk_caps=False mirrors the frozen profile), so a profile above
    the cap must never be stamped in the first place (S05215 shipped to paper
    at 3% against a 2% cap, 2026-07-06).
    """
    return float(_get_risk_limits()["max_risk_per_trade"])


# RISK-BOUND-1: on real capital the account-level guards cannot be switched off
# or loosened past their defaults from Settings. Saved values may tighten them.
MAINNET_MAX_CONCURRENT_POSITIONS = 10


def orders_resolve_to_mainnet() -> bool:
    """Public form of :func:`_orders_resolve_to_mainnet` for sibling guards."""
    return _orders_resolve_to_mainnet()


def _apply_mainnet_setting_locks(settings: dict) -> dict:
    """Return ``settings`` with the real-capital locks applied (a copy)."""
    locked = dict(settings)
    if not bool(locked.get("live_portfolio_budget_enabled", True)):
        log.warning("live_portfolio_budget_enabled=False ignored on mainnet")
    locked["live_portfolio_budget_enabled"] = True
    for key, default in _PORTFOLIO_BUDGET_DEFAULTS.items():
        try:
            value = float(locked[key]) if locked.get(key) is not None else float(default)
        except (TypeError, ValueError):
            value = float(default)
        if not math.isfinite(value) or value > float(default):
            log.warning("Risk setting %s=%r exceeds the mainnet ceiling %.1f; clamping", key, locked.get(key), default)
            value = float(default)
        locked[key] = value
    concurrent = _coerce_position_limit(locked.get("max_concurrent_positions"))
    if concurrent is None or concurrent > MAINNET_MAX_CONCURRENT_POSITIONS:
        locked["max_concurrent_positions"] = MAINNET_MAX_CONCURRENT_POSITIONS
    return locked


def _load_risk_settings() -> dict:
    """Return persisted settings as a plain dict, with the mainnet locks applied
    when live orders resolve to the Hyperliquid mainnet."""
    try:
        raw_settings = kv_get("forven:settings", {})
    except Exception:
        raw_settings = {}
    settings = raw_settings if isinstance(raw_settings, dict) else {}
    if _orders_resolve_to_mainnet():
        return _apply_mainnet_setting_locks(settings)
    return settings


def kill_switch_auto_enabled() -> bool:
    """Whether the drawdown kill switch may auto-trigger.

    The operator toggle can disable it on testnet; on mainnet it is always on
    (RISK-BOUND-1) — an emergency halt is not something to lose to a stale
    testnet-era setting."""
    if bool(kv_get("kill_switch_enabled", True)):
        return True
    return _orders_resolve_to_mainnet()


def _coerce_position_limit(value: object) -> int | None:
    """Coerce a concurrent-position cap. None or <=0 means 'no cap'."""
    try:
        if value is None:
            return None
        limit = int(value)
        return limit if limit > 0 else None
    except Exception:
        return None


def _get_max_concurrent_positions(settings: dict) -> int | None:
    """Global cap for LIVE (one shared real wallet). Default unlimited if unset."""
    return _coerce_position_limit(settings.get("max_concurrent_positions"))


def _get_paper_max_concurrent_positions(settings: dict) -> int | None:
    """Per-session cap for PAPER sandboxes. Default (0/absent) means no cap —
    each isolated session only ever contends with its own positions anyway."""
    return _coerce_position_limit(settings.get("paper_max_concurrent_positions"))


def _get_cooldown_after_loss_hours(settings: dict) -> float:
    try:
        hours = float(settings.get("cooldown_after_loss_hours", 0) or 0)
    except Exception:
        return 0.0
    return max(0.0, hours)


def _get_min_risk_reward_ratio(settings: dict) -> float:
    value = _coerce_non_negative_float(settings.get("min_risk_reward_ratio"))
    return float(value or 0.0)


def _get_trade_cost_assumptions(settings: dict) -> tuple[float, float]:
    fee_bps = _coerce_non_negative_float(settings.get("risk_fee_bps"))
    if fee_bps is None:
        fee_bps = _coerce_non_negative_float(settings.get("backtest_fee_bps"))
    slippage_bps = _coerce_non_negative_float(settings.get("risk_slippage_bps"))
    if slippage_bps is None:
        slippage_bps = _coerce_non_negative_float(settings.get("backtest_slippage_bps"))
    return float(fee_bps or 0.0), float(slippage_bps or 0.0)


def _round_trip_cost_per_unit(
    entry_price: float,
    exit_price: float,
    fee_bps: float = 0.0,
    slippage_bps: float = 0.0,
) -> float:
    entry = max(float(entry_price or 0.0), 0.0)
    exit_ = max(float(exit_price or 0.0), 0.0)
    combined_bps = max(float(fee_bps or 0.0), 0.0) + max(float(slippage_bps or 0.0), 0.0)
    if entry <= 0 or exit_ <= 0 or combined_bps <= 0:
        return 0.0
    return ((entry + exit_) * combined_bps) / 10000.0


def _is_strategy_in_loss_cooldown(strategy: str, cooldown_hours: float) -> tuple[bool, str | None]:
    """Block reopening the same strategy for a cooling-off period after a loss."""
    normalized_strategy = str(strategy or "").strip()
    if not normalized_strategy or cooldown_hours <= 0:
        return False, None

    with get_db() as conn:
        row = conn.execute(
            """
            SELECT strategy_id, strategy, pnl_pct, pnl, closed_at, created_at
            FROM trades
            WHERE status = 'CLOSED'
              AND (
                COALESCE(NULLIF(strategy_id, ''), strategy) = ?
                OR strategy = ?
              )
            ORDER BY COALESCE(NULLIF(closed_at, ''), created_at) DESC
            LIMIT 1
            """,
            (normalized_strategy, normalized_strategy),
        ).fetchone()

    if row is None:
        return False, None

    trade = dict(row)
    is_loss = False
    try:
        pnl_pct = trade.get("pnl_pct")
        is_loss = pnl_pct is not None and float(pnl_pct) < 0
    except Exception:
        is_loss = False
    if not is_loss:
        try:
            pnl = trade.get("pnl")
            is_loss = pnl is not None and float(pnl) < 0
        except Exception:
            is_loss = False
    if not is_loss:
        return False, None

    closed_at_raw = str(trade.get("closed_at") or trade.get("created_at") or "").strip()
    if not closed_at_raw:
        return False, None
    try:
        closed_at = datetime.fromisoformat(closed_at_raw.replace("Z", "+00:00"))
    except Exception:
        return False, None

    now = get_now()
    cooldown_until = closed_at + timedelta(hours=cooldown_hours)
    if cooldown_until <= now:
        return False, None

    remaining = max((cooldown_until - now).total_seconds() / 3600.0, 0.0)
    return True, (
        f"Cooldown active for {normalized_strategy}: last closed trade was a loss at "
        f"{closed_at.isoformat()}. Wait {remaining:.1f}h before reopening."
    )


def _get_failed_open_cooldown_minutes(settings: dict) -> float:
    try:
        minutes = float(settings.get("live_failed_open_cooldown_minutes", 15) or 0)
    except Exception:
        return 15.0
    return max(0.0, minutes)


def _get_failed_open_max_attempts(settings: dict) -> int:
    try:
        attempts = int(settings.get("live_failed_open_max_attempts", 3) or 0)
    except Exception:
        return 3
    return max(0, attempts)


def _get_failed_open_window_hours(settings: dict) -> float:
    try:
        hours = float(settings.get("live_failed_open_window_hours", 6) or 0)
    except Exception:
        return 6.0
    return max(0.0, hours)


# RETRY-STORM-2: in-memory fallback for the failed-open cooldown. The DB FAILED
# mark is what the cooldown query below reads; if that write is dropped (a busy /
# locked DB while the scanner is hammering it), the trade never shows FAILED, the
# cooldown never engages, and the scanner re-submits a REAL order every tick — a
# retry-storm against the exchange with possible duplicate exposure. So the
# failure-marking path (scanner._fail_unfilled_open_trade) ALSO records the failed
# open here, keyed by (strategy, asset, direction) -> last-failure timestamp, and
# this cooldown check consults it alongside the DB. It only holds within this
# process (a restart both wipes it AND re-reads the DB), which is exactly the
# window the DB write was meant to cover. Bounded: expired entries are pruned on
# every read/write so the map can't grow without bound.
_FAILED_OPEN_INMEM_COOLDOWN: dict[tuple[str, str, str], datetime] = {}
_FAILED_OPEN_INMEM_LOCK = threading.Lock()
# Absolute cap so a pathological churn of distinct keys can't grow the map even
# before any entry expires; oldest entries are evicted first.
_FAILED_OPEN_INMEM_MAX_ENTRIES = 512


def _failed_open_inmem_key(strategy: str, asset: str, direction: str) -> tuple[str, str, str]:
    return (
        str(strategy or "").strip(),
        str(asset or "").strip().upper(),
        str(direction or "long").strip().lower() or "long",
    )


def _prune_failed_open_inmem(now: datetime, window_seconds: float) -> None:
    """Drop entries older than the cooldown window (caller holds the lock)."""
    if window_seconds <= 0:
        _FAILED_OPEN_INMEM_COOLDOWN.clear()
        return
    stale = [
        key for key, ts in _FAILED_OPEN_INMEM_COOLDOWN.items()
        if (now - ts).total_seconds() > window_seconds
    ]
    for key in stale:
        _FAILED_OPEN_INMEM_COOLDOWN.pop(key, None)
    # Hard cap: evict oldest first if the live set is still too large.
    if len(_FAILED_OPEN_INMEM_COOLDOWN) > _FAILED_OPEN_INMEM_MAX_ENTRIES:
        for key, _ts in sorted(_FAILED_OPEN_INMEM_COOLDOWN.items(), key=lambda kv: kv[1])[
            : len(_FAILED_OPEN_INMEM_COOLDOWN) - _FAILED_OPEN_INMEM_MAX_ENTRIES
        ]:
            _FAILED_OPEN_INMEM_COOLDOWN.pop(key, None)


def register_failed_open_inmem_cooldown(
    strategy: str, asset: str, direction: str, *, when: datetime | None = None
) -> None:
    """RETRY-STORM-2: record a failed live open in the process-local cooldown map.

    Called by the failure-marking path when the durable DB FAILED mark could not be
    confirmed, so the cooldown still holds within this process. Safe to call even
    when the DB write DID succeed (belt-and-braces) — the DB and in-memory paths
    dedupe on the same window. No-op for an empty strategy/asset."""
    key = _failed_open_inmem_key(strategy, asset, direction)
    if not key[0] or not key[1]:
        return
    ts = when or get_now()
    with _FAILED_OPEN_INMEM_LOCK:
        # Prune against a generous window (the longest cooldown/breaker lookback we
        # might reasonably use) so the map stays bounded regardless of settings.
        _prune_failed_open_inmem(ts, 24 * 3600.0)
        _FAILED_OPEN_INMEM_COOLDOWN[key] = ts


def _failed_open_inmem_remaining_minutes(
    strategy: str, asset: str, direction: str, cooldown_minutes: float, now: datetime
) -> float:
    """Minutes still to wait per the in-memory cooldown (0 if none / expired)."""
    if cooldown_minutes <= 0:
        return 0.0
    key = _failed_open_inmem_key(strategy, asset, direction)
    with _FAILED_OPEN_INMEM_LOCK:
        _prune_failed_open_inmem(now, cooldown_minutes * 60.0)
        ts = _FAILED_OPEN_INMEM_COOLDOWN.get(key)
    if ts is None:
        return 0.0
    elapsed_minutes = (now - ts).total_seconds() / 60.0
    return max(cooldown_minutes - elapsed_minutes, 0.0)


def _is_strategy_in_failed_open_cooldown(
    strategy: str, asset: str, direction: str, settings: dict
) -> tuple[bool, str | None]:
    """RETRY-STORM-1: brake re-submission after FAILED live opens.

    When a live open FAILS at the exchange the trade row is marked FAILED and its
    slot freed — but the kernel still wants the position on the next scan, sees no
    OPEN/CLOSED counterpart, and submits a brand-new REAL order every tick (S05665
    fired 5 failed submissions in 20 minutes). Two brakes, both Settings-editable:

    - cooldown: after a FAILED open, the same strategy+asset+direction may not
      re-submit until ``live_failed_open_cooldown_minutes`` passes (0 disables);
    - breaker: ``live_failed_open_max_attempts`` FAILED opens inside
      ``live_failed_open_window_hours`` stand the intent down until the window
      drains (0 attempts disables). The breaker emits a deduped ``trade_blocked``
      notification so the operator knows retries are suspended, not just failing.
    """
    normalized_strategy = str(strategy or "").strip()
    normalized_asset = str(asset or "").strip().upper()
    normalized_direction = str(direction or "long").strip().lower() or "long"
    cooldown_minutes = _get_failed_open_cooldown_minutes(settings)
    max_attempts = _get_failed_open_max_attempts(settings)
    window_hours = _get_failed_open_window_hours(settings)
    if not normalized_strategy or not normalized_asset:
        return False, None
    if cooldown_minutes <= 0 and (max_attempts <= 0 or window_hours <= 0):
        return False, None

    now = get_now()
    try:
        with get_db() as conn:
            rows = conn.execute(
                """
                SELECT COALESCE(NULLIF(closed_at, ''), created_at) AS failed_at,
                       failure_reason
                FROM trades
                WHERE status = 'FAILED'
                  AND (
                    COALESCE(NULLIF(strategy_id, ''), strategy) = ?
                    OR strategy = ?
                  )
                  AND UPPER(COALESCE(asset, '')) = ?
                  AND LOWER(COALESCE(direction, 'long')) = ?
                  AND COALESCE(execution_type, 'live') NOT IN ('paper', 'paper_challenger', 'simulation')
                ORDER BY failed_at DESC
                LIMIT 50
                """,
                (normalized_strategy, normalized_strategy, normalized_asset, normalized_direction),
            ).fetchall()
    except Exception:
        # RETRY-STORM-2: if even READING the FAILED rows fails (locked/busy DB), fall
        # through to the in-memory cooldown rather than treating the strategy as clear.
        log.warning(
            "failed-open cooldown: DB read failed for %s %s %s; relying on in-memory cooldown",
            normalized_strategy, normalized_asset, normalized_direction, exc_info=True,
        )
        rows = []

    lookback_hours = max(window_hours, cooldown_minutes / 60.0)
    failures: list[datetime] = []
    last_reason: str | None = None
    for row in rows:
        trade = dict(row)
        raw = str(trade.get("failed_at") or "").strip()
        if not raw:
            continue
        try:
            failed_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except Exception:
            continue
        if failed_at.tzinfo is None:
            failed_at = failed_at.replace(tzinfo=now.tzinfo)
        if (now - failed_at).total_seconds() > lookback_hours * 3600.0:
            continue
        failures.append(failed_at)
        if last_reason is None:
            last_reason = str(trade.get("failure_reason") or "").strip() or None
    if not failures:
        # RETRY-STORM-2: the durable FAILED mark may have been dropped (busy DB).
        # Consult the process-local fallback so a failed open still cools down.
        inmem_remaining = _failed_open_inmem_remaining_minutes(
            normalized_strategy, normalized_asset, normalized_direction, cooldown_minutes, now
        )
        if inmem_remaining > 0:
            return True, (
                f"Failed-open cooldown for {normalized_strategy}: a recent live open on "
                f"{normalized_asset} {normalized_direction} FAILED (in-memory fallback — the "
                f"durable failure mark could not be persisted). Wait {inmem_remaining:.1f}m "
                "before retrying."
            )
        return False, None

    reason_suffix = f" Last exchange error: {last_reason}" if last_reason else ""

    # Breaker: too many failures inside the window → stand down until it drains.
    if max_attempts > 0 and window_hours > 0:
        in_window = [f for f in failures if (now - f).total_seconds() <= window_hours * 3600.0]
        if len(in_window) >= max_attempts:
            message = (
                f"Failed-open breaker for {normalized_strategy}: {len(in_window)} failed live "
                f"opens on {normalized_asset} {normalized_direction} in the last {window_hours:g}h "
                f"(limit {max_attempts}). Standing down until the window drains.{reason_suffix}"
            )
            try:
                from forven.notifications import emit_notification

                emit_notification(
                    "trade_blocked",
                    severity="warn",
                    source="risk",
                    title=f"Live opens suspended ({normalized_asset})",
                    summary=message,
                    body=message,
                    dedupe_key=(
                        f"failed_open_breaker:{normalized_strategy}:"
                        f"{normalized_asset}:{normalized_direction}"
                    ),
                    metadata={
                        "strategy_id": normalized_strategy,
                        "asset": normalized_asset,
                        "direction": normalized_direction,
                        "failed_attempts": len(in_window),
                        "window_hours": window_hours,
                    },
                )
            except Exception:
                log.debug("failed-open breaker notification failed", exc_info=True)
            return True, message

    # Cooldown: the most recent failure must age past the cooldown before retry.
    if cooldown_minutes > 0:
        latest = max(failures)
        elapsed_minutes = (now - latest).total_seconds() / 60.0
        if elapsed_minutes < cooldown_minutes:
            remaining = max(cooldown_minutes - elapsed_minutes, 0.0)
            return True, (
                f"Failed-open cooldown for {normalized_strategy}: last live open on "
                f"{normalized_asset} {normalized_direction} FAILED {elapsed_minutes:.1f}m ago. "
                f"Wait {remaining:.1f}m before retrying.{reason_suffix}"
            )

    return False, None


# Correlation groups — assets in same group are treated as one correlated pool
CORRELATION_GROUPS = {
    "crypto_major": ["BTC", "ETH", "SOL", "BNB", "AVAX", "LINK", "MATIC"],
}

# Reverse lookup
ASSET_GROUP = {}
for group, assets in CORRELATION_GROUPS.items():
    for asset in assets:
        ASSET_GROUP[asset] = group


def calculate_position_size(
    asset: str,
    direction: str,
    entry_price: float,
    stop_loss_price: float | None,
    account_equity: float,
    risk_pct: float,
    leverage: float = 1.0,
    atr_14: float | None = None,
    fee_bps: float = 0.0,
    slippage_bps: float = 0.0,
) -> tuple[float, dict]:
    """Calculate position size using risk-budget and volatility-aware stop distance."""
    try:
        entry = float(entry_price)
        equity = float(account_equity)
        risk = float(risk_pct)
        lev = float(leverage)
        fee = max(float(fee_bps), 0.0)
        slippage = max(float(slippage_bps), 0.0)
    except Exception:
        return 0.0, {"method": "zero", "reason": "invalid inputs"}

    if entry <= 0 or equity <= 0 or risk <= 0:
        return 0.0, {"method": "zero", "reason": "invalid inputs"}
    if lev <= 0:
        lev = 1.0

    risk_budget = equity * risk

    stop_distance = 0.0
    if stop_loss_price is not None:
        try:
            stop_candidate = float(stop_loss_price)
        except Exception:
            stop_candidate = 0.0
        if stop_candidate > 0:
            stop_distance = abs(entry - stop_candidate)

    atr_value = None
    if atr_14 is not None:
        try:
            atr_value = float(atr_14)
        except Exception:
            atr_value = None

    if stop_distance <= 0:
        if atr_value is not None and atr_value > 0:
            stop_distance = atr_value * 1.5
        else:
            stop_distance = entry * 0.03

    if stop_distance <= 0:
        stop_distance = entry * 0.03

    direction_name = str(direction or "long").strip().lower()
    stop_reference_price = 0.0
    if stop_loss_price is not None:
        try:
            stop_reference_price = float(stop_loss_price)
        except Exception:
            stop_reference_price = 0.0
    if stop_reference_price <= 0:
        if direction_name == "short":
            stop_reference_price = entry + stop_distance
        else:
            stop_reference_price = max(entry - stop_distance, 0.0)

    cost_per_unit = _round_trip_cost_per_unit(
        entry_price=entry,
        exit_price=stop_reference_price,
        fee_bps=fee,
        slippage_bps=slippage,
    )
    risk_per_unit = stop_distance + cost_per_unit
    raw_size = risk_budget / risk_per_unit if risk_per_unit > 0 else 0.0
    notional = raw_size * entry

    max_notional = equity * lev
    leverage_cap_applied = False
    if max_notional > 0 and notional > max_notional:
        raw_size = max_notional / entry
        leverage_cap_applied = True

    size = round(max(raw_size, 0.0), 6)
    meta = {
        "asset": str(asset).upper(),
        "direction": str(direction).lower(),
        "method": "atr" if atr_value and atr_value > 0 else "fixed_pct",
        "risk_budget_usd": round(risk_budget, 2),
        "stop_distance": round(stop_distance, 4),
        "cost_per_unit": round(cost_per_unit, 6),
        "risk_per_unit": round(risk_per_unit, 6),
        "fee_bps": round(fee, 4),
        "slippage_bps": round(slippage, 4),
        "atr_14": atr_value,
        "raw_size": round(raw_size, 6),
        "leverage_cap_applied": leverage_cap_applied,
    }
    return size, meta


def _get_positions() -> dict[str, dict]:
    """Load open positions from SQLite."""
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM portfolio_positions").fetchall()
        return {r["trade_id"]: dict(r) for r in rows}


def _position_strategy_id(position: dict) -> str:
    return str(position.get("strategy_id") or position.get("strategy") or "").strip()


def _position_execution_type(position: dict) -> str:
    return str(position.get("execution_type") or "").strip().lower()


def _live_books_status_safe() -> dict:
    """books.live_books_status(), but never raise inside the risk display."""
    try:
        from forven.exchange import books
        return books.live_books_status()
    except Exception:
        return {"enabled": False, "long_only": False, "long_book_configured": False, "short_book_configured": False}


def _live_scope_positions(positions: dict) -> dict:
    """Real-wallet (non-paper) positions — the view the LIVE risk widgets show.

    Paper/simulation sessions are isolated sandboxes that don't touch the real
    wallet, so the live portfolio/exposure readouts must exclude them (mirrors
    can_open's live branch) or they'd overstate real exposure once many paper
    sessions run concurrently.
    """
    return {
        trade_id: pos
        for trade_id, pos in positions.items()
        if _position_execution_type(pos) not in _PAPER_EXECUTION_TYPES
    }


def _paper_scope_positions(positions: dict) -> dict:
    """Paper/simulation positions — the complement of _live_scope_positions,
    for the Risk page's PAPER scope view."""
    return {
        trade_id: pos
        for trade_id, pos in positions.items()
        if _position_execution_type(pos) in _PAPER_EXECUTION_TYPES
    }


def get_group_exposure(group: str, positions: dict | None = None) -> dict:
    """Calculate net directional exposure for a correlation group."""
    if positions is None:
        positions = _get_positions()

    gross_long = 0.0
    gross_short = 0.0
    group_positions = []

    group_u = str(group or "").strip().upper()
    for trade_id, pos in positions.items():
        asset_u = str(pos.get("asset") or "").strip().upper()
        # Match the named correlation group OR a singleton group named after the
        # asset itself, so assets outside CORRELATION_GROUPS still get exposure
        # tracking instead of bypassing the budget.
        if ASSET_GROUP.get(asset_u) == group or asset_u == group_u:
            group_positions.append(pos)
            risk = _coerce_non_negative_float(pos.get("risk_pct")) or 0.0
            if str(pos.get("direction") or "").strip().lower() == "long":
                gross_long += risk
            else:
                gross_short += risk

    return {
        "gross_long": round(gross_long, 4),
        "gross_short": round(gross_short, 4),
        "net": round(gross_long - gross_short, 4),
        "positions": group_positions,
    }


def get_portfolio_summary(scope: str = "live") -> dict:
    """Portfolio risk summary across all groups, scoped by execution type.

    Default "live" = non-paper positions: the live-portfolio guardrail view
    (CLI `risk`, the /risk page), so paper sandbox rows must not inflate it.
    "paper" gives the paper-sandbox complement for the Risk page's PAPER view
    — display-only, never a gating input (paper sessions don't share a budget).
    """
    all_positions = _get_positions()
    positions = (
        _paper_scope_positions(all_positions)
        if scope == "paper"
        else _live_scope_positions(all_positions)
    )
    summary = {}
    for group in CORRELATION_GROUPS:
        summary[group] = get_group_exposure(group, positions)

    # H5: assets outside any correlation group are tracked as singleton entries
    # so they're not invisible in the risk view and their exposure counts toward
    # the total (previously they bypassed the summary entirely).
    grouped_assets = {str(a).upper() for assets in CORRELATION_GROUPS.values() for a in assets}
    ungrouped = sorted({
        str(p.get("asset") or "").strip().upper()
        for p in positions.values()
        if str(p.get("asset") or "").strip().upper()
        and str(p.get("asset") or "").strip().upper() not in grouped_assets
    })
    for asset in ungrouped:
        summary[asset] = get_group_exposure(asset, positions)

    total_net = sum(abs(g["net"]) for g in summary.values())
    return {"groups": summary, "total_net_risk": round(total_net, 4)}


# --------------------------------------------------------------------------- #
# PORT-1: LIVE portfolio risk budget — account-level, dollar-denominated.
#
# Every live strategy sizes independently off account equity, so N strategies at
# 1% risk each can stack N% of the account into what is effectively ONE trade
# (BTC/ETH/SOL trend strategies fire in the same regimes). The legacy Rule-3
# budget works in allocated risk-pct labels and is SKIPPED on the default kernel
# path (enforce_risk_caps=False). This budget instead measures the REAL book —
# open live rows' risk-to-stop and notional in dollars against real equity — and
# is NOT skippable by enforce_risk_caps. LIVE ONLY: paper strategies are isolated
# $10k sandboxes by design and never share a budget.
#
# All thresholds are operator-editable settings (percent of account equity).
# The risk-to-stop cap is the PRIMARY dial; the notional caps are gap-risk
# backstops and must sit ABOVE normal sizing — a routine 1%-risk position with a
# ~2% stop is already ~50-100% notional, so caps at 50/100 would block normal
# operation, not protect it:
#   live_portfolio_budget_enabled   (default True)
#   live_max_total_open_risk_pct    (default 5.0  — Σ risk-to-stop, all positions)
#   live_max_asset_exposure_pct     (default 150.0 — |net notional| per asset)
#   live_max_group_exposure_pct     (default 200.0 — |net notional| per
#                                    CORRELATION_GROUPS group, e.g. crypto_major)
#
# SIZE-CAP-1: two PER-ORDER hard ceilings that the kernel path cannot disable.
# The mirror-sized kernel opens with can_open(enforce_risk_caps=False), which
# skips Rule 0b (per-trade risk cap) and the Rule-3 clamp — by design, for
# backtest parity. These two caps restore an absolute per-order bound at the
# only admission point every kernel live open passes through. They BLOCK (never
# resize) so parity sizing is preserved: an order either fits or is refused.
#   live_hard_max_per_trade_risk_pct  (default 2.0  — one order's risk-to-stop)
#   live_hard_max_order_notional_pct  (default 100.0 — one order's notional)
#
# BOOK-BUDGET-1: with direction books, each order draws on ONE wallet (the
# long or short sub-account), so admission must also be checked against THAT
# wallet's capacity — the aggregate caps alone let two strategies with $200
# ceilings both open into a $300 wallet. The refused open alerts the operator
# (trade_blocked).
#
# BOOK-MARGIN-1: the wallet cap is MARGIN (notional / exchange leverage), the
# quantity the venue actually holds against the wallet. It used to cap GROSS
# notional at 100% of the wallet, i.e. 1x: sizing gives each strategy a slice of
# the combined pool at its validated leverage (usually 2x), so a second
# same-side position was refused while the wallet had ~40% of its margin free.
# 30 live entries were missed that way 2026-07-27..09-21, and every miss breaks
# the backtest the strategy was promoted on. The default sits at the same 80%
# line as can_open's exchange-margin gate (Rule 0c), so an order this cap admits
# is never refused there. go_live_refusal (LIVE-ADMIT-1) refuses a go-live the
# wallets cannot hold, which keeps this a backstop rather than a routine refusal.
#   live_max_book_margin_pct         (default 80.0 — Σ margin in a book vs
#                                     that book's equity, including the order)
# --------------------------------------------------------------------------- #

_PORTFOLIO_BUDGET_DEFAULTS = {
    "live_max_total_open_risk_pct": 5.0,
    "live_max_asset_exposure_pct": 150.0,
    "live_max_group_exposure_pct": 200.0,
    # CORR-1: cap on the MEASURED correlation-weighted (effective) exposure —
    # catches what the static group cap can't: drifting correlations, cross-
    # group pairs, and direction offsets (see forven.portfolio_correlation).
    "live_max_effective_exposure_pct": 200.0,
    "live_hard_max_per_trade_risk_pct": 2.0,
    "live_hard_max_order_notional_pct": 100.0,
    "live_max_book_margin_pct": 80.0,
}
# Risk fallback for a live row with no recorded stop (should not exist — live
# opens are refused without one; adopted/recovered rows are the edge case).
# Mirrors sizing.DEFAULT_STOP_LOSS_PCT_FLOOR so the assumption lives in one place.
_BUDGET_NO_STOP_RISK_FRAC = 0.03


def _budget_pct_setting(settings: dict, key: str) -> float:
    try:
        raw = settings.get(key)
        value = float(raw) if raw is not None else float(_PORTFOLIO_BUDGET_DEFAULTS[key])
    except (TypeError, ValueError):
        value = float(_PORTFOLIO_BUDGET_DEFAULTS[key])
    if not math.isfinite(value):
        value = float(_PORTFOLIO_BUDGET_DEFAULTS[key])
    return max(value, 0.0)


def _live_aggregate_equity() -> float | None:
    """Total account equity for the budget denominator (aggregate across books).

    Same resolution chain the live sizing path uses (daemon snapshot → risk
    state → daily baseline); returns None when no real snapshot exists so the
    gate can FAIL CLOSED rather than budget against a fabricated constant."""
    try:
        daemon_state = kv_get("daemon_state", {})
        if isinstance(daemon_state, dict):
            eq = _coerce_non_negative_float(daemon_state.get("account_equity"))
            if eq:
                return eq
    except Exception:
        pass
    try:
        risk = kv_get(sim_kv_key("risk_state"), {})
        if isinstance(risk, dict):
            eq = _coerce_non_negative_float(risk.get("last_equity"))
            if eq:
                return eq
            hwm = _coerce_non_negative_float(risk.get("high_water_mark"))
            if hwm:
                drawdown = min(max(float(risk.get("drawdown_pct", 0.0) or 0.0), 0.0), 0.9999)
                return hwm * (1.0 - drawdown)
    except Exception:
        pass
    try:
        daily = kv_get(sim_kv_key("daily_risk"), {})
        if isinstance(daily, dict):
            eq = _coerce_non_negative_float(daily.get("start_equity"))
            if eq:
                return eq
    except Exception:
        pass
    return None


def exchange_margin_leverage(leverage: object, signal_data: dict | None = None) -> float:
    """The whole-number leverage the venue holds a position at (BOOK-MARGIN-1).

    Prefers the recorded ``exchange_leverage`` (LEV-EXACT-1 rows). Otherwise floors
    the given leverage: a floor never understates margin, and older fractional rows
    were held at round-to-nearest, which is never below the floor."""
    recorded = _coerce_non_negative_float((signal_data or {}).get("exchange_leverage"))
    if recorded and recorded >= 1:
        return float(recorded)
    lev = _coerce_non_negative_float(leverage) or 1.0
    return max(1.0, float(math.floor(lev)))


def live_portfolio_exposure(exclude_trade_ids: "set[str] | None" = None) -> dict:
    """The live book's current dollar exposure, from OPEN live trade rows.

    Per row: notional = entry x units; risk = distance to the CURRENT stop x
    units, floored at 0 (a ratcheted trailing stop above a long's entry has
    locked profit — zero remaining risk). Rows with no stop are counted at the
    conservative no-stop fallback and surfaced via ``stops_missing``.

    ``exclude_trade_ids`` drops specific OPEN rows from the tally. Needed by the
    ORDER-BOUND-1 backstop in scanner._execute_direct: both the kernel and the
    legacy path INSERT the trade row before the exchange call, so an admission
    check run at the order itself would count the very order it is admitting
    twice and refuse it. Excluding the row being placed makes the backstop
    evaluate the same "book + this order" figure the pre-open callers do."""
    from forven.trade_state import parse_trade_signal_data as _parse_sd

    excluded = {str(t) for t in (exclude_trade_ids or ()) if str(t or "").strip()}

    per_asset: dict[str, dict] = {}
    per_group: dict[str, dict] = {}
    per_book: dict[str, dict] = {}
    total_risk_usd = 0.0
    stops_missing = 0
    rows: list[dict] = []
    try:
        with get_db() as conn:
            db_rows = conn.execute(
                "SELECT id, asset, direction, entry_price, fill_entry_price, size, book, leverage, "
                "COALESCE(strategy_id, strategy) AS strategy_id, signal_data "
                "FROM trades WHERE status = 'OPEN' "
                "AND LOWER(COALESCE(execution_type, 'live')) = 'live'"
            ).fetchall()
    except Exception as exc:
        log.warning("Portfolio budget: could not read open live trades: %s", exc)
        db_rows = []
    for r in db_rows:
        row = dict(r)
        if excluded and str(row.get("id")) in excluded:
            continue
        asset_u = str(row.get("asset") or "").strip().upper()
        entry = _coerce_non_negative_float(row.get("fill_entry_price")) or _coerce_non_negative_float(row.get("entry_price"))
        size = _coerce_non_negative_float(row.get("size"))
        if not asset_u or not entry or not size:
            continue
        direction = str(row.get("direction") or "long").strip().lower()
        sign = -1.0 if direction == "short" else 1.0
        notional = entry * size
        sd = _parse_sd(row.get("signal_data"))
        stop = _coerce_non_negative_float(
            sd.get("stop_loss_price") if sd.get("stop_loss_price") is not None else sd.get("stop_loss")
        )
        if stop:
            risk_usd = max(0.0, (entry - stop) * size * sign)
        else:
            stops_missing += 1
            risk_usd = notional * _BUDGET_NO_STOP_RISK_FRAC
        group = ASSET_GROUP.get(asset_u) or asset_u
        a = per_asset.setdefault(asset_u, {"net_notional_usd": 0.0, "risk_usd": 0.0, "positions": 0, "group": group})
        a["net_notional_usd"] += sign * notional
        a["risk_usd"] += risk_usd
        a["positions"] += 1
        g = per_group.setdefault(group, {"net_notional_usd": 0.0, "risk_usd": 0.0, "positions": 0})
        g["net_notional_usd"] += sign * notional
        g["risk_usd"] += risk_usd
        g["positions"] += 1
        # BOOK-BUDGET-1: per routed wallet — within a book every position consumes
        # that wallet's margin regardless of direction. BOOK-MARGIN-1 caps margin.
        margin = notional / exchange_margin_leverage(row.get("leverage"), sd)
        book_label = str(row.get("book") or "main").strip().lower() or "main"
        b = per_book.setdefault(
            book_label, {"gross_notional_usd": 0.0, "margin_usd": 0.0, "risk_usd": 0.0, "positions": 0}
        )
        b["gross_notional_usd"] += notional
        b["margin_usd"] += margin
        b["risk_usd"] += risk_usd
        b["positions"] += 1
        total_risk_usd += risk_usd
        rows.append({
            "trade_id": str(row.get("id")), "asset": asset_u, "direction": direction,
            "strategy_id": row.get("strategy_id"), "notional_usd": round(notional, 2),
            "margin_usd": round(margin, 2),
            "risk_usd": round(risk_usd, 2), "stop_price": stop, "group": group,
            "book": book_label,
        })
    return {
        "total_risk_usd": round(total_risk_usd, 2),
        "per_asset": per_asset,
        "per_group": per_group,
        "per_book": per_book,
        "stops_missing": stops_missing,
        "positions": rows,
    }


def _book_equity_from_snapshot(book_label: str) -> float | None:
    """A book wallet's equity from the daemon's per-wallet snapshot (BOOK-BUDGET-1)."""
    try:
        daemon_state = kv_get("daemon_state", {}) or {}
        exch = daemon_state.get("exchange_account") if isinstance(daemon_state, dict) else None
        books_map = exch.get("books") if isinstance(exch, dict) else None
        if isinstance(books_map, dict):
            return _coerce_non_negative_float(books_map.get(book_label))
    except Exception:
        pass
    return None


def check_live_portfolio_budget(
    asset: str, direction: str, *,
    add_risk_usd: float, add_notional_usd: float, equity: float | None = None,
    book: str | None = None, book_equity_usd: float | None = None,
    exclude_trade_ids: "set[str] | None" = None,
    leverage: float | None = None,
) -> tuple[bool, str]:
    """The account-level admission check for a NEW live position.

    Returns (allowed, reason). Fails CLOSED when equity is unavailable. Pass
    add_risk_usd = |entry - stop| x units and add_notional_usd = entry x units
    for the order about to be placed. With direction books, pass ``book`` (the
    routed wallet's label) and ``book_equity_usd`` (its balance) so admission is
    also checked against THAT wallet's capacity — the aggregate caps alone
    would let several strategies stack orders into one small wallet. Pass the
    order's exchange ``leverage`` so the wallet check measures the margin it
    ties up; without it the order is counted at 1x.

    ``exclude_trade_ids`` is for callers that already persisted the OPEN row for
    the order they are admitting (see live_portfolio_exposure) — without it the
    order would be counted both as existing exposure and as the addition."""
    settings = _load_risk_settings()
    if not bool(settings.get("live_portfolio_budget_enabled", True)):
        return True, "portfolio budget disabled"
    eq = _coerce_non_negative_float(equity) or _live_aggregate_equity()
    if not eq:
        return False, (
            "portfolio budget: account equity unavailable — refusing the live open "
            "(fail closed) until the daemon equity snapshot recovers"
        )
    exposure = live_portfolio_exposure(exclude_trade_ids=exclude_trade_ids)
    asset_u = str(asset or "").strip().upper()
    direction = str(direction or "long").strip().lower()
    sign = -1.0 if direction == "short" else 1.0
    add_risk = max(float(add_risk_usd or 0.0), 0.0)
    add_notional = max(float(add_notional_usd or 0.0), 0.0)

    # SIZE-CAP-1: per-order hard ceilings, checked FIRST — these bound a single
    # order regardless of what is already open (the aggregate checks below can
    # pass on an empty book while one outsized order slips through).
    hard_risk_usd = _budget_pct_setting(settings, "live_hard_max_per_trade_risk_pct") / 100.0 * eq
    if add_risk > hard_risk_usd:
        return False, (
            f"hard per-trade cap: this order risks ${add_risk:,.0f}, above "
            f"{_budget_pct_setting(settings, 'live_hard_max_per_trade_risk_pct'):g}% of equity "
            f"(${hard_risk_usd:,.0f}) — refusing the live open"
        )
    hard_notional_usd = _budget_pct_setting(settings, "live_hard_max_order_notional_pct") / 100.0 * eq
    if add_notional > hard_notional_usd:
        return False, (
            f"hard per-order notional cap: ${add_notional:,.0f} is above "
            f"{_budget_pct_setting(settings, 'live_hard_max_order_notional_pct'):g}% of equity "
            f"(${hard_notional_usd:,.0f}) — refusing the live open"
        )

    # BOOK-BUDGET-1 / BOOK-MARGIN-1: the order draws on ONE wallet. Cap the margin
    # the routed book would tie up, this order included, against its own equity.
    book_label = str(book or "").strip().lower()
    if book_label and book_label != "main":
        book_eq = _coerce_non_negative_float(book_equity_usd) or _book_equity_from_snapshot(book_label)
        if not book_eq:
            return False, (
                f"book budget: the {book_label} wallet's balance is unavailable — refusing "
                "the live open (fail closed) until the wallet read recovers"
            )
        margin_pct = _budget_pct_setting(settings, "live_max_book_margin_pct")
        max_book_margin = margin_pct / 100.0 * book_eq
        book_margin = float((exposure["per_book"].get(book_label) or {}).get("margin_usd", 0.0))
        add_margin = add_notional / exchange_margin_leverage(leverage)
        if book_margin + add_margin > max_book_margin:
            return False, (
                f"book budget: the {book_label} wallet already ties up ${book_margin:,.0f} of margin; "
                f"this order needs ${add_margin:,.0f} more, above {margin_pct:g}% of its "
                f"${book_eq:,.0f} equity (${max_book_margin:,.0f}). Fund the {book_label} wallet "
                "or run fewer live strategies on this side"
            )

    max_risk_usd = _budget_pct_setting(settings, "live_max_total_open_risk_pct") / 100.0 * eq
    new_total_risk = exposure["total_risk_usd"] + add_risk
    if new_total_risk > max_risk_usd:
        return False, (
            f"portfolio budget: total open risk ${new_total_risk:,.0f} would exceed "
            f"{_budget_pct_setting(settings, 'live_max_total_open_risk_pct'):g}% of equity "
            f"(${max_risk_usd:,.0f}); ${exposure['total_risk_usd']:,.0f} already at risk "
            f"across {len(exposure['positions'])} position(s)"
        )

    max_asset_usd = _budget_pct_setting(settings, "live_max_asset_exposure_pct") / 100.0 * eq
    asset_net = float((exposure["per_asset"].get(asset_u) or {}).get("net_notional_usd", 0.0))
    new_asset_net = asset_net + sign * add_notional
    if abs(new_asset_net) > max_asset_usd:
        return False, (
            f"portfolio budget: {asset_u} net exposure ${abs(new_asset_net):,.0f} would exceed "
            f"{_budget_pct_setting(settings, 'live_max_asset_exposure_pct'):g}% of equity (${max_asset_usd:,.0f})"
        )

    group = ASSET_GROUP.get(asset_u) or asset_u
    max_group_usd = _budget_pct_setting(settings, "live_max_group_exposure_pct") / 100.0 * eq
    group_net = float((exposure["per_group"].get(group) or {}).get("net_notional_usd", 0.0))
    new_group_net = group_net + sign * add_notional
    if abs(new_group_net) > max_group_usd:
        return False, (
            f"portfolio budget: correlated group '{group}' net exposure ${abs(new_group_net):,.0f} "
            f"would exceed {_budget_pct_setting(settings, 'live_max_group_exposure_pct'):g}% of "
            f"equity (${max_group_usd:,.0f})"
        )

    # CORR-1: measured-correlation effective exposure. The static group check
    # above only sees its fixed buckets; this one weights every open position by
    # its ROLLING return correlation to the candidate (shorts offset, cross-group
    # correlation counts). The check itself never raises — an internal fault
    # refuses the open (fail closed), consistent with every gate above.
    try:
        from forven.portfolio_correlation import check_effective_correlated_exposure

        corr_ok, corr_reason = check_effective_correlated_exposure(
            asset_u, direction, add_notional, exposure["positions"], eq, settings,
        )
    except Exception as exc:
        log.error("Correlation budget check failed: %s", exc, exc_info=True)
        corr_ok, corr_reason = False, (
            "correlation budget: check errored — refusing the live open (fail closed)"
        )
    if not corr_ok:
        return False, corr_reason

    return True, (
        f"portfolio budget OK: risk ${new_total_risk:,.0f}/${max_risk_usd:,.0f}, "
        f"'{group}' net ${abs(new_group_net):,.0f}/${max_group_usd:,.0f}; {corr_reason}"
    )


# --------------------------------------------------------------------------- #
# GO-LIVE-1: per-strategy live notional ceiling, set by the operator at the
# go-live confirmation (paper→live_graduated). The strategy's asset is pinned
# to its container and live opens are one-position-per-asset, so a per-order
# ceiling IS the per-asset ceiling for that strategy. Stored in KV (not in the
# strategy's params — it's an operator risk knob, not strategy definition).
# Absent ceiling = no per-strategy cap (pre-existing live strategies are not
# stranded); the account-wide budget above still applies, and the snapshot
# surfaces which live strategies lack one.
# --------------------------------------------------------------------------- #

_LIVE_CEILINGS_KV_KEY = position_caps.KEY

# The exact phrase the operator must type to promote a strategy into live.
GO_LIVE_CONFIRM_PHRASE = "GO LIVE"


def validate_go_live_confirmation(confirm: str | None, ceiling_usd: object) -> str | None:
    """Validate the operator's explicit go-live acknowledgement.

    Returns an error message when invalid, None when the confirmation stands.
    Every human-facing endpoint that can move a strategy into live_graduated
    calls this — going live is never a single click/toggle."""
    if str(confirm or "").strip().upper() != GO_LIVE_CONFIRM_PHRASE:
        return (
            f'going live requires the typed confirmation "{GO_LIVE_CONFIRM_PHRASE}" '
            "(confirm field)"
        )
    if not position_caps.valid_amount(ceiling_usd):
        return (
            "going live requires live_notional_ceiling_usd — a positive per-asset "
            "notional ceiling in USD with at most two decimal places"
        )
    return None


def get_live_notional_ceilings() -> dict:
    """An absent cap permits system sizing. Unreadable caps block new orders."""
    try:
        with get_db() as conn:
            return position_caps.read_caps(conn)
    except sqlite3.Error as exc:
        raise position_caps.PositionCapsUnavailable() from exc


def _audit_position_cap(conn: sqlite3.Connection, sid: str, value: float | None, actor: str | None) -> None:
    change = "cleared" if value is None else f"set to ${value:,.2f}"
    log_activity(
        "info", "risk", f"Live notional ceiling for {sid} {change}",
        {"strategy_id": sid, "ceiling_usd": value, "actor": actor}, conn=conn,
    )


def set_live_notional_ceiling(
    strategy_id: str, ceiling_usd: float | None, *, asset: str | None = None, actor: str | None = None,
) -> dict:
    """Set (or clear, with None) a strategy's live per-asset notional ceiling."""
    sid = str(strategy_id or "").strip()
    try:
        with get_db_immediate() as conn:
            entry = position_caps.save_cap(
                conn, sid, ceiling_usd, asset=asset, actor=actor, changed_at=get_now().isoformat(),
            )
            _audit_position_cap(conn, sid, ceiling_usd, actor)
    except sqlite3.Error as exc:
        raise position_caps.PositionCapsUnavailable() from exc
    _bump_kv_write_generation()
    return entry


_TERMINAL_STRATEGY_STAGES = {"archived", "rejected", "backtest_failed"}

# --------------------------------------------------------------------------- #
# SLICE-1 — equal capital slices for the live cohort.
#
# Live sizing used to compute every order against the FULL account:
#     units = equity * leverage * size_fraction / price
# with `size_fraction = risk_per_trade / (stop_dist_pct * leverage)`. Leverage
# cancels (so a stop-out loses ~risk_per_trade of the base, leverage-invariant --
# that part was always right), but the BASE was the whole balance, and no
# strategy knew that five others were sizing against the same dollars.
#
# The consequence was not theoretical. S06153 runs 3% risk with a ~2.95% stop, so
# `999 * 0.03 / 0.0295` = $1,016 -- an order larger than the entire account, on a
# $999 balance. It was refused 48 times by the hard notional cap, signalled again
# five minutes later, and never traded for 13 days. S05665 the same, against its
# go-live ceiling, 24 times. The caps were doing their job; the sizing was asking
# a question no cap can answer, because "how much may I use?" is a question about
# the OTHER strategies, and sizing could not see them.
#
# So the account is divided first: each live strategy gets `equity / N`, and sizes
# within its own slice. Two properties fall out of that, both worth stating
# because they are why this is simpler than bounding the same thing with caps:
#
#   * Worst-case portfolio risk is `risk_per_trade` of the ACCOUNT, no matter how
#     many strategies run. N strategies each risking r of equity/N sum to r of
#     equity. Adding a strategy divides the risk instead of adding to it.
#   * `size_fraction` is already clamped to [0, 1], so a position can never exceed
#     `slice * leverage` -- the "$100 slice at 2x is at most a $200 position"
#     rule needs no new code.
#
# Deliberately NOT applied to paper or backtest sizing (operator decision): those
# keep sizing off full equity, so existing paper track records stay comparable.
# The promotion gates key on ratio metrics (Sharpe, profit factor, win rate) which
# are scale-invariant, and the metric that DOES scale -- drawdown -- makes paper
# look riskier than live will be, i.e. the gate errs conservative.
# --------------------------------------------------------------------------- #

#: Stages whose strategies can hold real-money positions, and therefore hold a slice.
LIVE_COHORT_STAGES = ("live_graduated", "deployed")


def _live_netting_on() -> bool:
    """NETTING-1: whether the live netting engine owns the master wallet's orders."""
    try:
        from forven import live_netting

        return bool(live_netting.enabled())
    except Exception as exc:  # noqa: BLE001 - unreadable switch reads as off (legacy rules)
        log.warning("NETTING-1: engine switch unreadable (%s); using the one-position-per-coin rules", exc)
        return False


def live_cohort_ids() -> list[str] | None:
    """Strategy ids currently eligible to open real-money positions.

    Returns None when the cohort cannot be read. Callers MUST fail closed on
    None rather than assuming a count: guessing low is the dangerous direction,
    because N=1 hands a single strategy the entire account.
    """
    try:
        placeholders = ",".join("?" * len(LIVE_COHORT_STAGES))
        with get_db() as conn:
            rows = conn.execute(
                f"SELECT id FROM strategies "
                f"WHERE LOWER(COALESCE(stage, status, '')) IN ({placeholders})",
                list(LIVE_COHORT_STAGES),
            ).fetchall()
        return [str(r["id"]) for r in rows]
    except Exception as exc:  # noqa: BLE001 — caller fails closed on None
        log.warning("SLICE-1: could not enumerate the live cohort: %s", exc)
        return None


def live_equity_slice(account_equity: float | None) -> tuple[float | None, dict]:
    """This strategy's equal share of the live account: ``equity / N``.

    Returns ``(slice_usd, meta)``. ``slice_usd`` is None when the slice cannot be
    resolved — an unreadable cohort or a non-positive equity — and the caller must
    refuse the open, exactly as it already does when account equity is unavailable.

    N is floored at 1: a strategy placing a live order is by definition in the
    cohort, so a zero count means the read disagrees with reality, and dividing by
    zero is not the way to find out.

    CAP-FIT-1: the slice is scaled by live_capacity_scale() so every wallet can hold
    every live strategy's margin at once. Percent returns are unchanged; only the
    dollar base shrinks, and only while a wallet is over-committed.
    """
    meta: dict = {"cohort_size": None, "account_equity_usd": None, "slice_usd": None}
    eq = None
    try:
        eq = float(account_equity) if account_equity is not None else None
    except (TypeError, ValueError):
        eq = None
    if eq is None or eq <= 0:
        return None, {**meta, "reason": "account equity unavailable"}

    if _live_netting_on():
        # NETTING-1: strategies share coins, so capital is divided into slots
        # taken only while a strategy is in a trade, not into one fixed share
        # per live strategy.
        from forven import live_netting

        return live_netting.slot_slice(eq)

    cohort = live_cohort_ids()
    if cohort is None:
        return None, {**meta, "account_equity_usd": round(eq, 2), "reason": "live cohort unreadable"}

    n = max(len(cohort), 1)
    scale = live_capacity_scale()
    slice_usd = eq / float(n) * scale
    return slice_usd, {
        "cohort_size": n,
        "account_equity_usd": round(eq, 2),
        "slice_usd": round(slice_usd, 4),
        "capacity_scale": round(scale, 4),
    }


# --------------------------------------------------------------------------- #
# LIVE-ADMIT-1: go-live admission for the live cohort.
#
# A live entry refused after go-live breaks the backtest the strategy was
# promoted on, which assumed every signal trades. brain.transition_stage checks
# the two structural refusals when a strategy goes live, where the operator can
# still act:
#   - Coin/side conflicts. Hyperliquid nets positions per wallet, so two live
#     strategies that can hold the same coin in the same direction refuse each
#     other (can_open Rule 2). One live strategy per coin per side.
#   - Wallet capacity. Each wallet must hold the margin of every live strategy
#     that can route to it at once, within live_max_book_margin_pct
#     (BOOK-MARGIN-1), or the last one in is refused.
# Worst-case margin per strategy is its slice (combined wallet equity / N, as
# live sizing uses) times the largest size fraction it has traded at, 1.0 with
# no kernel trades yet. Margin at validated leverage L is slice x f x L / L, so
# leverage cancels; rounding the venue leverage up only lowers real margin.
# --------------------------------------------------------------------------- #

_LIVE_SIDES = ("long", "short")


def strategy_sides(params: dict | None) -> frozenset[str]:
    mode = str((params or {}).get("trade_mode") or "both").strip().lower()
    if mode in {"long_only", "long"}:
        return frozenset({"long"})
    if mode in {"short_only", "short"}:
        return frozenset({"short"})
    return frozenset(_LIVE_SIDES)


def _strategy_coin(symbol: object) -> str:
    base = (normalize_strategy_symbol_strict(str(symbol or "")) or "").split("/", 1)[0]
    for quote in ("USDT", "USD", "PERP"):
        if base.endswith(quote) and len(base) > len(quote):
            return base[: -len(quote)]
    return base


def _max_traded_size_fraction(conn, strategy_id: str) -> float:
    row = conn.execute(
        "SELECT MAX(CAST(json_extract(signal_data, '$.kernel_size_fraction') AS REAL)) "
        "FROM trades WHERE COALESCE(strategy_id, strategy) = ? AND json_valid(signal_data)",
        (strategy_id,),
    ).fetchone()
    fraction = row[0] if row else None
    if fraction is None or fraction <= 0:
        return 1.0
    return min(float(fraction), 1.0)


_PROBATION_REDUCED_STATES = ("active", "paused", "demoting")


def _probation_weight(conn, strategy_id: str) -> float:
    """PROBATION-CAP-1: the share of normal size a strategy in live probation
    trades at (forven.probation scales its orders), 1.0 at full size.

    Read straight from its table so this module keeps no import of probation.
    """
    try:
        row = conn.execute(
            "SELECT state, size_pct FROM strategy_probation WHERE strategy_id = ?", (strategy_id,)
        ).fetchone()
    except Exception:  # noqa: BLE001 — no table yet: nobody is in probation
        return 1.0
    if not row or str(row[0] or "") not in _PROBATION_REDUCED_STATES:
        return 1.0
    try:
        return min(max(float(row[1]) / 100.0, 0.0), 1.0)
    except (TypeError, ValueError):
        return 1.0


def _capacity_member(conn, row: dict, weight: float | None = None) -> dict:
    try:
        params = json.loads(row.get("params") or "{}")
    except (TypeError, ValueError):
        params = {}
    sid = str(row["id"])
    return {
        "strategy_id": sid,
        "coin": _strategy_coin(row.get("symbol")),
        "sides": strategy_sides(params if isinstance(params, dict) else {}),
        "size_fraction": _max_traded_size_fraction(conn, sid),
        "weight": _probation_weight(conn, sid) if weight is None else min(max(float(weight), 0.0), 1.0),
    }


def _capacity_wallets() -> dict[str, frozenset[str]]:
    """Wallet label -> the sides live orders route to it."""
    from forven.exchange import books

    if not books.books_enabled():
        return {"main": frozenset(_LIVE_SIDES)}
    wallets = {books.LONG_BOOK: frozenset({"long"})}
    if books.short_book_available():
        wallets[books.SHORT_BOOK] = frozenset({"short"})
    return wallets


def coin_side_conflicts(members: list[dict]) -> list[dict]:
    """Pairs of cohort members that share a coin and a direction."""
    found = []
    for i, a in enumerate(members):
        for b in members[i + 1:]:
            shared = a["sides"] & b["sides"]
            if a["coin"] and a["coin"] == b["coin"] and shared:
                found.append({
                    "coin": a["coin"],
                    "sides": sorted(shared),
                    "strategy_ids": [a["strategy_id"], b["strategy_id"]],
                })
    return found


def live_capacity_report(
    conn, candidate_id: str | None = None, candidate_weight: float | None = None
) -> dict:
    """Coin/side conflicts and worst-case wallet margin for the live cohort.

    With ``candidate_id`` the report is for the cohort as it would be once that
    strategy goes live; ``candidate_weight`` is the share of normal size it will
    trade at (live probation's start size), full size when None. Wallet figures
    are None when a balance is unavailable.

    PROBATION-CAP-1: a strategy in live probation counts at the reduced size its
    orders actually use, so probation does not hold margin room it never trades.
    """
    placeholders = ",".join("?" for _ in LIVE_COHORT_STAGES)
    rows = [
        dict(r)
        for r in conn.execute(
            f"SELECT id, symbol, params FROM strategies "
            f"WHERE LOWER(COALESCE(stage, status, '')) IN ({placeholders}) ORDER BY id",
            tuple(LIVE_COHORT_STAGES),
        ).fetchall()
    ]
    if candidate_id and all(str(r["id"]) != candidate_id for r in rows):
        candidate = conn.execute(
            "SELECT id, symbol, params FROM strategies WHERE id = ?", (candidate_id,)
        ).fetchone()
        if candidate:
            rows.append(dict(candidate))
    members = [
        _capacity_member(
            conn, row, candidate_weight if candidate_id and str(row["id"]) == candidate_id else None
        )
        for row in rows
    ]

    margin_pct = _budget_pct_setting(_load_risk_settings(), "live_max_book_margin_pct")
    wallets = _capacity_wallets()
    equities = {
        label: (_live_aggregate_equity() if label == "main" else _book_equity_from_snapshot(label))
        for label in wallets
    }
    known = all(equity for equity in equities.values())
    total = sum(equities.values()) if known else None
    slice_usd = total / len(members) if total and members else None

    report_wallets = []
    for label, sides in wallets.items():
        equity = equities[label]
        demand = None
        if slice_usd is not None:
            # One position per coin per wallet: the largest claimant counts. A
            # member whose coin is unknown counts on its own, never merged.
            per_coin: dict[str, float] = {}
            for m in members:
                if m["sides"] & sides:
                    key = m["coin"] or f"?{m['strategy_id']}"
                    per_coin[key] = max(per_coin.get(key, 0.0), slice_usd * m["size_fraction"] * m["weight"])
            demand = sum(per_coin.values())
        capacity = margin_pct / 100.0 * equity if equity else None
        report_wallets.append({
            "wallet": label,
            "sides": sorted(sides),
            "equity_usd": round(equity, 2) if equity else None,
            "capacity_usd": round(capacity, 2) if capacity is not None else None,
            "worst_case_margin_usd": round(demand, 2) if demand is not None else None,
            "over_capacity": bool(demand is not None and capacity is not None and demand > capacity),
        })
    report = {
        "margin_cap_pct": margin_pct,
        "cohort_size": len(members),
        "slice_usd": round(slice_usd, 2) if slice_usd else None,
        "wallets": report_wallets,
        "conflicts": coin_side_conflicts(members),
    }
    # CAP-FIT-1: the share of the full slice live sizing uses right now.
    report["capacity_scale"] = round(_capacity_scale(report), 4)
    return report


def _capacity_scale(report: dict) -> float:
    scale = 1.0
    for w in report["wallets"]:
        demand, capacity = w["worst_case_margin_usd"], w["capacity_usd"]
        if demand and capacity is not None and demand > capacity:
            scale = min(scale, capacity / demand)
    return scale


def live_capacity_scale() -> float:
    """CAP-FIT-1: the factor (<= 1) that fits every wallet's worst case.

    The operator's choice (2026-09-25): when the live cohort could need more
    margin than a wallet holds, shrink every live slice to fit rather than refuse
    entries. 1.0 when the cohort fits or wallet balances are unknown; the
    BOOK-MARGIN-1 cap still guards each order.
    """
    try:
        with get_db() as conn:
            return _capacity_scale(live_capacity_report(conn))
    except Exception as exc:  # noqa: BLE001 — sizing falls back to the unscaled slice
        log.warning("CAP-FIT-1: capacity scale unavailable (%s); using the full slice", exc)
        return 1.0


def go_live_refusal(conn, strategy_id: str, candidate_weight: float | None = None) -> str | None:
    """Why ``strategy_id`` may not go live now, or None when it can.

    ``candidate_weight``: the share of normal size it will trade at (live
    probation's start size); full size when None.
    """
    if _live_netting_on():
        # NETTING-1: strategies share coins and draw on slots, so neither a
        # coin/side clash nor the every-strategy-at-once margin case applies.
        # Each order is still checked against the account budget when it is sent.
        return None
    report = live_capacity_report(conn, candidate_id=strategy_id, candidate_weight=candidate_weight)
    reasons = []
    for c in report["conflicts"]:
        if strategy_id not in c["strategy_ids"]:
            continue
        other = next(s for s in c["strategy_ids"] if s != strategy_id)
        reasons.append(
            f"{other} already trades {c['coin']} {'/'.join(c['sides'])} live. One wallet holds one "
            f"position per coin, so the two would refuse each other's entries. Demote {other} first"
        )
    for w in report["wallets"]:
        if w["over_capacity"]:
            # Only margin_cap_pct of a deposit becomes capacity.
            shortfall = (w["worst_case_margin_usd"] - w["capacity_usd"]) / (report["margin_cap_pct"] / 100.0)
            reasons.append(
                f"the {w['wallet']} wallet could need ${w['worst_case_margin_usd']:,.0f} of margin if every "
                f"live strategy that trades {'/'.join(w['sides'])} entered at once, above its "
                f"${w['capacity_usd']:,.0f} limit ({report['margin_cap_pct']:g}% of ${w['equity_usd']:,.0f}). "
                f"Add about ${shortfall:,.0f} to that wallet, or keep fewer strategies live on that side"
            )
    return "; ".join(reasons) or None


def apply_go_live_ceiling(
    strategy_id: str, units: float, entry_price: float
) -> tuple[float, dict | None]:
    """Clamp an order DOWN to the strategy's go-live notional ceiling, if any.

    SLICE-1 companion. The slice is the default allocation; an operator-typed
    ceiling is an OPTIONAL tighter cap on top, and the smaller of the two wins.

    It CLAMPS rather than refuses, and that is the whole point of the change: a
    ceiling that refuses is a strategy-disabler, not a limiter. S05665 sized $475
    against a $100 ceiling and was refused 24 times over three days rather than
    trading at $100 — the operator's stated intent ("go live cautiously") was
    unreachable through the very knob meant to express it.

    Returns (units, clamp_meta|None). Only ever reduces: no ceiling, an
    unreadable one, or an order already inside it are all exact no-ops, and the
    result is floored so the resulting notional can never round back above the cap.
    """
    try:
        px = float(entry_price)
        u = float(units)
        if u <= 0 or px <= 0:
            return units, None
        entry = (get_live_notional_ceilings() or {}).get(str(strategy_id).strip())
        cap = float((entry or {}).get("ceiling_usd") or 0.0)
        if cap <= 0:
            return units, None
        notional = u * px
        if notional <= cap:
            return units, None
        # Floor at 6dp so the clamped notional is <= cap, never a hair above it.
        capped = math.floor((cap / px) * 1e6) / 1e6
        if capped <= 0:
            return 0.0, {
                "ceiling_usd": round(cap, 2),
                "requested_notional_usd": round(notional, 2),
                "clamped_notional_usd": 0.0,
                "reason": "go-live ceiling is below one unit at this price",
            }
        return capped, {
            "ceiling_usd": round(cap, 2),
            "requested_notional_usd": round(notional, 2),
            "clamped_notional_usd": round(capped * px, 2),
            "requested_units": round(u, 6),
            "clamped_units": capped,
        }
    except Exception as exc:  # noqa: BLE001 — never block an order on the clamp itself
        log.warning("SLICE-1: go-live ceiling clamp failed for %s (%s) — leaving size unchanged", strategy_id, exc)
        return units, None


def _ceiling_stage_map(strategy_ids: list[str]) -> dict[str, str]:
    """Current stage per strategy id (lowercase); missing ids are absent."""
    sids = [s for s in strategy_ids if s and not s.startswith("bot:")]
    if not sids:
        return {}
    try:
        with get_db() as conn:
            placeholders = ",".join("?" * len(sids))
            rows = conn.execute(
                f"SELECT id, LOWER(COALESCE(stage, status, '')) AS stage "
                f"FROM strategies WHERE id IN ({placeholders})",
                sids,
            ).fetchall()
        return {str(r["id"]): str(r["stage"]) for r in rows}
    except Exception as exc:
        log.debug("ceiling stage lookup failed: %s", exc)
        return {}


def revoke_dead_strategy_ceilings() -> list[str]:
    """Revoke live notional ceilings held by terminal (or deleted) strategies.

    A go-live ceiling is live ARMING — an archived/rejected strategy keeping
    one is a dormant permission that would let a revived zombie size a real
    order. transition_stage revokes at archive time; this sweep (daily DB
    maintenance) reaps any that predate that hook or slipped past it.
    Bot ceilings (``bot:{id}`` keys) are managed by the Bot Factory and skipped.
    """
    try:
        with get_db_immediate() as conn:
            dead = position_caps.revoke_terminal_caps(conn, _TERMINAL_STRATEGY_STAGES)
            for sid in dead:
                _audit_position_cap(conn, sid, None, "dead-strategy-reaper")
    except (sqlite3.Error, position_caps.PositionCapsUnavailable) as exc:
        log.warning("Could not verify terminal strategies. Position caps preserved (%s).", type(exc).__name__)
        return []
    if dead:
        _bump_kv_write_generation()
        log.info("Revoked stale live ceilings for terminal strategies: %s", ", ".join(dead))
    return dead


# --------------------------------------------------------------------------- #
# LIVE-CLAMP-1: the per-trade loss-at-stop bound on a real-capital order.
#
# Conservative per-trade risk cap applied when the configured limits carry no
# max_risk_per_trade (the pre-existing guard treated a missing cap as "skip the
# check"; an unbounded live order is worse than a 2% clamp). Equity remaining
# unresolvable still fails closed — with no equity figure there is nothing to
# bound against.
#
# This lives here rather than in the scanner because it is the LAST hard bound
# on a single real order's loss and MULTIPLE order paths need it: the scanner's
# _execute_direct choke point and the manual live open in
# api_domains/paper_control (which calls hyperliquid.market_order directly and
# so never reached the scanner's copy — the manual-live-open-bypasses-order-caps
# finding). One definition = the bound can't drift between them.
# --------------------------------------------------------------------------- #

LIVE_PER_TRADE_RISK_CAP_DEFAULT = 0.02
# The conservative stop distance assumed when an order carries no stop price —
# mirrors _BUDGET_NO_STOP_RISK_FRAC so both bounds price a stopless order the same.
_CLAMP_NO_STOP_STOP_DIST_FRAC = 0.03
# 2% slack + a cent so an order clamped exactly to the cap upstream cannot be
# re-refused here on float noise.
_CLAMP_SLACK_FRACTION = 0.02


def resolve_live_per_trade_risk_cap() -> float:
    """max_risk_per_trade from the live limits, or the conservative default."""
    try:
        cap = _coerce_non_negative_float((get_risk_status().get("limits") or {}).get("max_risk_per_trade"))
    except Exception:
        cap = None
    return float(cap) if cap else LIVE_PER_TRADE_RISK_CAP_DEFAULT


def check_live_loss_at_stop(
    *, size: float, price: float, stop_loss: float | None,
    equity: float | None, cap: float | None = None,
) -> tuple[bool, str]:
    """LIVE-CLAMP-1 backstop: may this real-capital order be placed?

    Returns (allowed, reason). ``size`` x |price - stop_loss| is the order's
    loss-at-stop; it may not exceed ``cap`` (default: the configured
    max_risk_per_trade) of real account ``equity``. Kernel mirror-parity sizing
    deliberately skips the risk-budget caps, so for those callers this is the
    only per-trade bound. Fails CLOSED when equity can't resolve.

    Callers scope this to REAL capital (not sim, not testnet) themselves — the
    function has no view of the venue."""
    resolved_cap = _coerce_non_negative_float(cap) or resolve_live_per_trade_risk_cap()
    real_equity = _coerce_non_negative_float(equity)
    if not real_equity:
        return False, "live risk clamp cannot resolve real account equity — fail closed"
    stop_dist = (
        abs(float(price) - float(stop_loss))
        if stop_loss is not None
        else float(price) * _CLAMP_NO_STOP_STOP_DIST_FRAC
    )
    loss_at_stop = float(size) * stop_dist
    risk_budget_usd = float(resolved_cap) * float(real_equity)
    if loss_at_stop > risk_budget_usd * (1.0 + _CLAMP_SLACK_FRACTION) + 0.01:
        return False, (
            f"loss-at-stop ${loss_at_stop:,.2f} "
            f"(size {float(size):g} x stop distance {stop_dist:g}) exceeds the "
            f"per-trade cap {float(resolved_cap):.2%} of real equity ${float(real_equity):,.2f}"
        )
    return True, (
        f"within the per-trade risk cap (${loss_at_stop:,.2f}/${risk_budget_usd:,.2f})"
    )


def check_live_strategy_ceiling(strategy_id: str, add_notional_usd: float) -> tuple[bool, str]:
    """Per-order admission against the strategy's go-live notional ceiling.

    Returns (allowed, reason). No ceiling recorded → allowed (account-wide
    budget still bounds it); the risk snapshot flags the missing ceiling."""
    sid = str(strategy_id or "").strip()
    try:
        ceilings = get_live_notional_ceilings()
    except (ValueError, sqlite3.Error):
        return False, position_caps.UNAVAILABLE
    if not sid or isinstance(add_notional_usd, bool) or not isinstance(add_notional_usd, (float, int)):
        return False, "A strategy and a positive order size are required to check the live ceiling."
    add_notional = float(add_notional_usd)
    if not math.isfinite(add_notional) or add_notional <= 0:
        return False, "A positive, finite order size is required to check the live ceiling."
    if sid not in ceilings:
        return True, "no per-strategy notional ceiling set"
    entry = ceilings[sid]
    if not isinstance(entry, dict) or not position_caps.valid_amount(entry.get("ceiling_usd")):
        return False, position_caps.UNAVAILABLE
    ceiling = float(entry["ceiling_usd"])
    if add_notional > ceiling:
        return False, (
            f"go-live notional ceiling: order notional ${add_notional:,.0f} exceeds the "
            f"${ceiling:,.0f} per-asset ceiling set for {sid} at go-live — refusing the live open"
        )
    return True, f"within go-live ceiling (${add_notional:,.0f}/${ceiling:,.0f})"


def _liquidity_guard_snapshot_safe() -> dict:
    """The liquidity guard's /api/risk block; never lets a snapshot error break risk status."""
    try:
        from forven.exchange.liquidity import liquidity_guard_snapshot
        return liquidity_guard_snapshot()
    except Exception as exc:
        log.debug("Liquidity guard snapshot unavailable: %s", exc)
        return {"enabled": None, "error": str(exc)}


def live_portfolio_budget_snapshot(equity: float | None = None) -> dict:
    """Operator-facing view of the live portfolio budget (used by /api/risk)."""
    settings = _load_risk_settings()
    eq = _coerce_non_negative_float(equity) or _live_aggregate_equity()
    exposure = live_portfolio_exposure()
    limits_pct = {key: _budget_pct_setting(settings, key) for key in _PORTFOLIO_BUDGET_DEFAULTS}
    max_risk_usd = (limits_pct["live_max_total_open_risk_pct"] / 100.0 * eq) if eq else None
    per_asset = {
        a: {
            "net_notional_usd": round(v["net_notional_usd"], 2),
            "risk_usd": round(v["risk_usd"], 2),
            "positions": v["positions"],
            "group": v["group"],
            "limit_usd": round(limits_pct["live_max_asset_exposure_pct"] / 100.0 * eq, 2) if eq else None,
        }
        for a, v in exposure["per_asset"].items()
    }
    per_group = {
        g: {
            "net_notional_usd": round(v["net_notional_usd"], 2),
            "risk_usd": round(v["risk_usd"], 2),
            "positions": v["positions"],
            "limit_usd": round(limits_pct["live_max_group_exposure_pct"] / 100.0 * eq, 2) if eq else None,
        }
        for g, v in exposure["per_group"].items()
    }
    # BOOK-BUDGET-1: per-wallet capacity view — every wallet the daemon knows
    # about is listed (even with nothing open) so the operator sees free capacity.
    books_equity: dict[str, float] = {}
    try:
        exch = (kv_get("daemon_state", {}) or {}).get("exchange_account") or {}
        raw_books = exch.get("books") if isinstance(exch, dict) else None
        if isinstance(raw_books, dict):
            books_equity = {
                str(k).strip().lower(): float(v)
                for k, v in raw_books.items()
                if _coerce_non_negative_float(v)
            }
    except Exception:
        books_equity = {}
    per_book = {}
    for label in sorted(set(books_equity) | set(exposure["per_book"])):
        used = exposure["per_book"].get(label) or {}
        book_eq = books_equity.get(label)
        per_book[label] = {
            "gross_notional_usd": round(float(used.get("gross_notional_usd", 0.0)), 2),
            "margin_usd": round(float(used.get("margin_usd", 0.0)), 2),
            "risk_usd": round(float(used.get("risk_usd", 0.0)), 2),
            "positions": int(used.get("positions", 0) or 0),
            "equity_usd": round(book_eq, 2) if book_eq else None,
            # BOOK-MARGIN-1: the cap applies to margin_usd, not gross notional.
            "limit_usd": (
                round(limits_pct["live_max_book_margin_pct"] / 100.0 * book_eq, 2)
                if book_eq else None
            ),
        }
    ceiling_error = None
    try:
        ceilings = get_live_notional_ceilings()
    except position_caps.PositionCapsUnavailable:
        ceiling_error = position_caps.UNAVAILABLE
        ceilings = {}
    # Annotate each ceiling with the strategy's CURRENT stage and hide terminal
    # zombies from the operator view (the reaper revokes them; this is the
    # belt-and-braces display filter so a stale KV entry can never render as
    # apparent live arming). bot: keys belong to the Bot Factory — kept as-is.
    ceiling_stages = _ceiling_stage_map(list(ceilings.keys()))
    annotated_ceilings: dict[str, dict] = {}
    for sid, entry in ceilings.items():
        if str(sid).startswith("bot:"):
            annotated_ceilings[sid] = {**entry, "stage": "bot"}
            continue
        stage = ceiling_stages.get(sid)
        if stage is None or stage in _TERMINAL_STRATEGY_STAGES:
            continue
        annotated_ceilings[sid] = {**entry, "stage": stage}
    ceilings_missing: list[str] = []
    try:
        with get_db() as conn:
            live_ids = [
                str(r["id"]) for r in conn.execute(
                    "SELECT id FROM strategies WHERE LOWER(COALESCE(stage, status, '')) = 'live_graduated'"
                ).fetchall()
            ]
        if ceiling_error:
            live_ids = []
        ceilings_missing = [sid for sid in live_ids if sid not in ceilings]
    except Exception as exc:
        log.debug("Could not enumerate live strategies for ceiling audit: %s", exc)
        live_ids = []

    # SLICE-1: per-strategy sizing, as the operator sees it. "No ceiling" is no
    # longer a gap to warn about — it is the DEFAULT and recommended state
    # (the account is divided equally), so the UI needs the slice figure to show
    # what system sizing actually produces, not just the absence of an override.
    slice_usd, slice_meta = live_equity_slice(eq if eq else None)
    strategy_sizing: list[dict] = []
    for sid in sorted(set(live_ids) | {s for s in ceilings if not str(s).startswith("bot:")}):
        manual = ceilings.get(sid) or {}
        manual_usd = _coerce_non_negative_float(manual.get("ceiling_usd")) or None
        candidates = [c for c in (slice_usd, manual_usd) if c and c > 0]
        strategy_sizing.append({
            "strategy_id": sid,
            "mode": "manual" if manual_usd else "system",
            "manual_usd": round(manual_usd, 2) if manual_usd else None,
            "slice_usd": round(slice_usd, 2) if slice_usd else None,
            "effective_usd": round(min(candidates), 2) if candidates else None,
            "binding": (
                None if not candidates
                else ("manual" if manual_usd and manual_usd == min(candidates) else "slice")
            ),
            "stage": ceiling_stages.get(sid),
        })
    return {
        "enabled": bool(settings.get("live_portfolio_budget_enabled", True)),
        "equity_usd": round(eq, 2) if eq else None,
        "equity_available": bool(eq),
        "limits_pct": limits_pct,
        "strategy_ceilings": annotated_ceilings,
        "ceiling_error": ceiling_error,
        "ceilings_missing": ceilings_missing,
        # SLICE-1 sizing view. `strategy_sizing` is the operator-facing answer to
        # "how big will this strategy trade?", per strategy, with the reason.
        "capital_slice": {
            "cohort_size": slice_meta.get("cohort_size"),
            "slice_usd": round(slice_usd, 2) if slice_usd else None,
            "account_equity_usd": slice_meta.get("account_equity_usd"),
            "unavailable_reason": slice_meta.get("reason"),
        },
        "strategy_sizing": strategy_sizing,
        "total_open_risk_usd": exposure["total_risk_usd"],
        "total_open_risk_limit_usd": round(max_risk_usd, 2) if max_risk_usd else None,
        "total_open_risk_used_frac": (
            round(exposure["total_risk_usd"] / max_risk_usd, 4) if max_risk_usd else None
        ),
        "stops_missing": exposure["stops_missing"],
        "per_asset": per_asset,
        "per_group": per_group,
        "per_book": per_book,
        "positions": exposure["positions"],
        "groups": {g: list(assets) for g, assets in CORRELATION_GROUPS.items()},
        # CORR-1: measured pairwise correlations across held assets, so the
        # operator sees WHY the effective-exposure gate priced two positions as
        # one bet. None = unmeasurable pair (falls back conservative at the gate).
        "held_pair_correlations": _held_pair_correlations_safe(exposure["positions"], settings),
        "effective_exposure_limit_usd": (
            round(limits_pct["live_max_effective_exposure_pct"] / 100.0 * eq, 2) if eq else None
        ),
    }


def _held_pair_correlations_safe(positions: list[dict], settings: dict) -> dict:
    try:
        from forven.portfolio_correlation import held_pair_correlations

        return held_pair_correlations(positions, settings)
    except Exception:
        log.debug("held-pair correlation snapshot failed", exc_info=True)
        return {}


def can_open(
    asset: str, direction: str, strategy: str,
    risk_pct: float | None = None,
    *,
    execution_type: str | None = None,
    book: str | None = None,
    enforce_risk_caps: bool = True,
) -> tuple[bool, float, str]:
    """Check if a new position can be opened.

    Returns: (allowed, allocated_risk_pct, reason)

    enforce_risk_caps: when False, the per-trade risk cap (Rule 0b) and the
    portfolio-budget clamp/block (Rule 3) are skipped — for callers that size a
    position authoritatively (mirroring the backtest's execution profile) and
    want the safety GATES (kill-switch, daily-loss, margin, one-per-asset,
    cooldown) without a size cap. Defaults True to preserve all legacy behavior.
    (Note: the kill-switch / daily-loss / recovery halts apply to LIVE scope
    only — paper scope is fully decoupled from them, see Rule 0 / PAPER-HALT-1.)

    execution_type selects the scope for the concurrency / one-per-asset /
    portfolio-budget checks:

      * paper/paper_challenger/simulation -> the position view is scoped to
        THIS strategy's own paper positions. Independent paper sessions are
        isolated sandboxes and never block one another; different strategies
        may hold the same asset (even opposite directions).
      * live / unset -> the position view is the pooled REAL (non-paper)
        positions on the SAME account the order routes to. With direction books
        disabled every live order routes to the master wallet, so this is the
        single shared pool with one-net-position-per-asset (legacy behavior).
        With books enabled (Approach C), `book` routes the order to a direction
        sub-account, so a long (long book) and a short (short book) on the same
        asset are in different pools and do not block each other; within a book
        one net position per asset still holds. Passing nothing preserves the
        legacy global behavior (and never counts paper rows against a live slot).
    """
    with _POSITION_LOCK:
        limits = _get_risk_limits()
        settings = _load_risk_settings()
        per_strategy_max = float(limits["per_strategy_max"])
        max_risk_per_trade = float(limits["max_risk_per_trade"])
        portfolio_budget = float(limits["portfolio_budget"])
        if risk_pct is None:
            risk_pct = per_strategy_max

        # Rule 0: Kill-switch and daily loss gate.
        # PAPER-HALT-1: paper is a simulation sandbox with no real capital at
        # stake. Every halt gated by is_trading_allowed() (operator system
        # pause, startup exchange recovery, drawdown kill-switch, daily-loss
        # halt) exists to protect REAL capital, so NONE of them may block a
        # paper open. Halting paper only punches gaps into the very track record
        # the promotion gates later read, and a FALSE kill-switch trip on a
        # glitched real-wallet read (see the 2026-06-29 incident) would silently
        # freeze all paper research. Paper is fully decoupled and runs
        # regardless; only a dedicated paper-specific pause should ever stop it.
        _halt_scope = str(execution_type or "").strip().lower()
        if _halt_scope not in _PAPER_EXECUTION_TYPES:
            allowed, reason = is_trading_allowed()
            if not allowed:
                return False, 0.0, reason

        # Rule 0b: Per-trade risk cap (skipped when the caller sizes
        # authoritatively, e.g. mirroring the backtest — enforce_risk_caps=False).
        if enforce_risk_caps and risk_pct > max_risk_per_trade:
            return False, 0.0, f"Risk {risk_pct:.1%} exceeds per-trade max {max_risk_per_trade:.1%}. Needs Judder's approval."

        # Rule 0c: Actual exchange margin limit check.
        # This is the only check tied to REAL exchange margin (the rest of can_open
        # works in risk-pct budget terms). Query the ACTUALLY-ACTIVE network
        # (resolve_configured_testnet) — previously it hard-coded testnet=False, so
        # on a testnet deploy it hit an empty mainnet account, acct_val came back 0,
        # and the guard silently never fired on the network we actually trade.
        # Fail CLOSED in live mode: if we cannot verify margin, do not open.
        #
        # PAPER-HALT-1: Rule 0c is a REAL-CAPITAL protection, so it is scoped
        # to non-paper opens exactly like the Rule 0 halts above. A paper open
        # never reaches the exchange, so the routed account's margin says
        # nothing about whether it may proceed — and every refusal in this
        # block is fail-closed, so leaving paper inside it lets a real-wallet
        # condition freeze all paper research. That is not hypothetical: on a
        # live deploy with books ENABLED the master perp account legitimately
        # reads 0 (the capital sits in the book sub-accounts), and the
        # non-positive-value refusal below would then refuse EVERY paper open.
        from forven.config import get_execution_mode
        mode = get_execution_mode()
        # RISK-NET-1: a mainnet-resolving deploy gets this check whatever the
        # execution mode says (see _orders_resolve_to_mainnet).
        _real_capital = mode in ("live", "mainnet") or _orders_resolve_to_mainnet()
        if _real_capital and _halt_scope not in _PAPER_EXECUTION_TYPES:
            try:
                from forven.exchange.hyperliquid import (
                    get_account_value,
                    resolve_configured_testnet,
                )

                # Margin must be checked on the account the order ROUTES to —
                # the direction sub-account when books are enabled, else the
                # master wallet (account_address=None preserves legacy behavior).
                margin_kwargs = {"require_connection": True}
                try:
                    from forven.exchange import books as _books
                    _order_addr = _books.book_address(book) if book else None
                    if _order_addr:
                        margin_kwargs["account_address"] = _order_addr
                except Exception:
                    pass
                acc = get_account_value(
                    testnet=resolve_configured_testnet(), **margin_kwargs
                )
                try:
                    acct_val = float(acc.get("accountValue", 0) or 0)
                except (TypeError, ValueError):
                    acct_val = 0.0
                margin_used = acc.get("totalMarginUsed", 0)
                # Rule 0c fail-closed, second half: a SUCCESSFUL read that
                # reports a non-positive/non-finite value is still "cannot
                # verify" — get_account_value normalizes missing/non-numeric
                # perp fields to 0.0 and returns normally, and the old
                # `if acct_val > 0` nesting silently skipped BOTH the margin
                # check and the books M9 gate on exactly that shape
                # (cross-review blocker on 41e5dd85). An account that truly
                # holds $0 cannot fund an open anyway.
                if not math.isfinite(acct_val) or acct_val <= 0:
                    return False, 0.0, (
                        f"Cannot verify exchange margin (account value reads {acct_val!r}) "
                        "— refusing to open a new live position."
                    )
                margin_ratio = margin_used / acct_val
                if margin_ratio >= 0.80:
                    return False, 0.0, f"Hyperliquid margin limit: {margin_ratio:.1%} used >= 80% threshold. Cannot open new positions."
                # M9: recompute the daily-loss halt from live equity so a
                # halt-worthy loss is caught AT OPEN, not only on the next
                # daemon tick (the flag is otherwise written only by the
                # tick-driven update_equity).
                #
                # Books ENABLED (M9-BOOKS-1): the daily baseline
                # (start_equity) is the book-AGGREGATE written by the
                # daemon's _book_aware_account_value, so the only valid
                # comparison is the daemon's last VALIDATED aggregate —
                # never the routed-account read fetched above (master OR
                # subaccount; comparing either would false-halt). The
                # aggregate basis is GLOBAL, so this runs for EVERY live
                # open regardless of which account the order routes to —
                # a configured book subaccount previously skipped the
                # recompute entirely (cross-review blocker on fbf45285).
                # No fresh same-basis aggregate => the daily rule CANNOT
                # be verified => refuse the open, the same fail-closed
                # policy as the margin check above.
                # Books DISABLED: reuse acct_val just fetched — no extra
                # HTTP call, same basis as the daily baseline (master
                # wallet only; account_address not in margin_kwargs
                # ensures that).
                _books_on = False
                try:
                    from forven.exchange import books as _books_mod
                    _books_on = _books_mod.books_enabled()
                except Exception:
                    _books_on = False
                if _books_on:
                    _agg_eq = _validated_books_equity()
                    if _agg_eq is None:
                        return False, 0.0, (
                            "Cannot verify book-aggregate equity (missing, stale, or "
                            "wrong-basis daemon reading) — refusing to open a new live "
                            "position until a fresh aggregate tick arrives."
                        )
                    try:
                        if _recompute_daily_halt_from_equity(_agg_eq):
                            return False, 0.0, (
                                "Daily loss limit reached — no new positions until tomorrow."
                            )
                    except Exception as _halt_exc:
                        log.debug("Daily-halt open-path recompute failed: %s", _halt_exc)
                elif "account_address" not in margin_kwargs:
                    try:
                        if _recompute_daily_halt_from_equity(acct_val):
                            return False, 0.0, (
                                "Daily loss limit reached — no new positions until tomorrow."
                            )
                    except Exception as _halt_exc:
                        log.debug("Daily-halt open-path recompute failed: %s", _halt_exc)
            except Exception as e:
                log.warning("Could not fetch Hyperliquid account value for margin check: %s", e)
                return False, 0.0, (
                    "Cannot verify exchange margin (account fetch failed) — refusing "
                    "to open a new live position until the exchange is reachable."
                )

        all_positions = _get_positions()
        asset = asset.upper()
        direction = direction.lower()
        group = ASSET_GROUP.get(asset)

        # Scope the position view (see docstring). Paper sessions are isolated
        # per-strategy; live pools the real wallet. All downstream rules
        # (max-concurrent, one-per-asset, portfolio budget) operate on this
        # scoped `positions` view.
        exec_scope = str(execution_type or "").strip().lower()
        is_paper_scope = exec_scope in _PAPER_EXECUTION_TYPES
        if is_paper_scope:
            positions = {
                trade_id: pos
                for trade_id, pos in all_positions.items()
                if _position_execution_type(pos) in _PAPER_EXECUTION_TYPES
                and _position_strategy_id(pos) == strategy
            }
            max_concurrent_positions = _get_paper_max_concurrent_positions(settings)
        else:
            # Live pool, scoped to the account this order routes to. Books
            # disabled => every live order routes to the master (addr None) so
            # this is one shared pool (legacy). Books enabled => scope to the
            # order's direction book, isolating long vs short on the same asset.
            from forven.exchange import books as _books

            def _routed_addr(book_label):
                if not book_label:
                    return None
                addr = _books.book_address(book_label, settings)
                return str(addr or "").strip().lower() or None

            order_addr = _routed_addr(book)
            positions = {
                trade_id: pos
                for trade_id, pos in all_positions.items()
                if _position_execution_type(pos) not in _PAPER_EXECUTION_TYPES
                and _routed_addr(pos.get("book")) == order_addr
            }
            max_concurrent_positions = _get_max_concurrent_positions(settings)

        # NETTING-1: with the engine on, live entries are limited by SLOTS (from
        # this install's balance and the live cohort's history, checked by
        # live_netting.slot_admission below) and by the portfolio risk budget.
        # The fixed position count (setting default 5, mainnet ceiling 10) does
        # not apply: it counted coins and refused entries with most slots free.
        netting_on = (not is_paper_scope) and order_addr is None and _live_netting_on()
        if netting_on:
            _at_cap = False
            _held_count = len({str(pos["asset"]).upper() for pos in positions.values()})
        else:
            _at_cap = max_concurrent_positions is not None and len(positions) >= max_concurrent_positions
            _held_count = len(positions)
        if _at_cap:
            return False, 0.0, (
                f"Max concurrent positions reached: {_held_count}/{max_concurrent_positions}. "
                "Close an existing position before opening a new one."
            )

        # PORT-1 (coarse gate): when the live book's TOTAL open risk already meets the
        # account budget, NO path may add more — including legacy/manual opens that
        # never reach the kernel path's precise per-order check. Deliberately
        # direction-neutral and total-risk-only (net/hedge exposure decisions need the
        # actual signed order size and belong to check_live_portfolio_budget at the
        # sizing site). NOT gated by enforce_risk_caps — the whole point is that the
        # authoritative-sizing kernel path must still respect the account budget.
        if not is_paper_scope:
            try:
                if bool(settings.get("live_portfolio_budget_enabled", True)):
                    _pb_exposure = live_portfolio_exposure()
                    if _pb_exposure["positions"]:
                        _pb_eq = _live_aggregate_equity()
                        if not _pb_eq:
                            return False, 0.0, (
                                "Portfolio budget: account equity unavailable — refusing a new "
                                "live position (fail closed) until the equity snapshot recovers."
                            )
                        _pb_cap = _budget_pct_setting(settings, "live_max_total_open_risk_pct") / 100.0 * _pb_eq
                        if _pb_exposure["total_risk_usd"] >= _pb_cap:
                            return False, 0.0, (
                                f"Portfolio budget exhausted: ${_pb_exposure['total_risk_usd']:,.0f} already at "
                                f"risk across {len(_pb_exposure['positions'])} live position(s) — cap "
                                f"{_budget_pct_setting(settings, 'live_max_total_open_risk_pct'):g}% of equity "
                                f"(${_pb_cap:,.0f}). Close a position or raise the cap in Settings."
                            )
            except Exception as _pb_exc:
                return False, 0.0, f"Portfolio budget check failed ({_pb_exc}) — refusing the live open (fail closed)."

        cooldown_after_loss_hours = _get_cooldown_after_loss_hours(settings)
        cooling_down, cooldown_reason = _is_strategy_in_loss_cooldown(strategy, cooldown_after_loss_hours)
        if cooling_down:
            return False, 0.0, cooldown_reason or "Strategy is in cooldown after a losing trade."

        # RETRY-STORM-1: after a FAILED live open the kernel reconciler still wants
        # the position on the next scan (FAILED rows are invisible to its recorded
        # view) and would submit a fresh REAL order every tick. Brake retries with
        # a per-failure cooldown plus a stand-down breaker. Live scope only — paper
        # opens never fail at an exchange. Deliberately NOT skippable via
        # enforce_risk_caps: this is a safety gate in the same class as the
        # kill-switch and loss cooldown.
        if not is_paper_scope:
            storm_blocked, storm_reason = _is_strategy_in_failed_open_cooldown(
                strategy, asset, direction, settings
            )
            if storm_blocked:
                return False, 0.0, storm_reason or "Recent failed live opens — retry cooldown active."

        # Rule 1: Assets outside a known correlation group are treated as their
        # OWN singleton group (group == asset) so Rules 2-4 still apply — they no
        # longer bypass the per-asset and portfolio-budget gates (H5).
        if not group:
            group = asset

        # Rule 2: No duplicate positions on same asset
        if netting_on:
            from forven import live_netting

            _coin_blocked = live_netting.coin_block_reason(asset)
            if _coin_blocked:
                return False, 0.0, f"Live entry paused: {_coin_blocked}"
            _slot_ok, _slot_why = live_netting.slot_admission(strategy, _live_aggregate_equity())
            if not _slot_ok:
                return False, 0.0, f"Live entry skipped: {_slot_why}"
        for trade_id, pos in positions.items():
            position_strategy_id = _position_strategy_id(pos)
            if pos["asset"] == asset and position_strategy_id != strategy:
                if netting_on:
                    continue  # another strategy's row on this coin: the engine nets them
                return False, 0.0, (
                    f"Asset conflict: {asset} already held by {position_strategy_id or pos['strategy']} "
                    f"({pos['direction']}). One position per asset at a time."
                )
            if pos["asset"] == asset and position_strategy_id == strategy:
                return False, 0.0, f"Strategy {strategy} already has an open {asset} position."

        # Rule 3: Portfolio budget check
        exposure = get_group_exposure(group, positions)
        current_net = exposure["net"]

        if direction == "long":
            new_net = current_net + risk_pct
        else:
            new_net = current_net - risk_pct

        if enforce_risk_caps and abs(new_net) > portfolio_budget:
            remaining = portfolio_budget - abs(current_net)
            if remaining <= 0.001:
                return False, 0.0, (
                    f"Portfolio budget exhausted. Group '{group}' net={current_net:.1%} "
                    f"(budget={portfolio_budget:.1%}). No new {direction}s allowed."
                )
            allocated = round(remaining * 0.95, 4)
            return True, allocated, (
                f"Reduced size: budget {portfolio_budget:.1%}, current net {current_net:.1%}, "
                f"allocating {allocated:.1%} (requested {risk_pct:.1%})"
            )

        # Rule 4: Hedge bonus
        if direction == "long" and current_net < 0:
            reason = f"Hedge offset: existing net short {current_net:.1%} in '{group}'."
        elif direction == "short" and current_net > 0:
            reason = f"Hedge offset: existing net long {current_net:.1%} in '{group}'."
        else:
            reason = (
                f"Portfolio OK. Group '{group}' net {current_net:.1%} + "
                f"{direction} {risk_pct:.1%} = {new_net:.1%} (budget {portfolio_budget:.1%})"
            )

        return True, risk_pct, reason

def register(
    trade_id: str, asset: str, direction: str, strategy: str,
    risk_pct: float, entry_price: float = 0.0,
    execution_type: str | None = None,
    book: str | None = None,
):
    """Record a newly opened position.

    execution_type scopes the position for can_open()'s concurrency / exposure
    checks (paper & simulation rows are isolated per session; live rows pool
    against the shared real wallet). book is the live direction sub-account
    label ("long"/"short"/"main") used for routing/reconciliation. When not
    supplied both are resolved from the owning trade row so every caller stamps
    them consistently.
    """
    with _POSITION_LOCK:
        with get_db() as conn:
            exec_type = str(execution_type or "").strip()
            book_label = str(book or "").strip()
            if not exec_type or not book_label:
                row = conn.execute(
                    "SELECT execution_type, book FROM trades WHERE id = ?", (trade_id,)
                ).fetchone()
                if row is not None:
                    row_d = dict(row)
                    if not exec_type:
                        exec_type = str(row_d.get("execution_type") or "").strip()
                    if not book_label:
                        book_label = str(row_d.get("book") or "").strip()
            conn.execute(
                """INSERT OR REPLACE INTO portfolio_positions
                (trade_id, asset, direction, strategy, strategy_id, risk_pct, entry_price, correlation_group, opened_at, execution_type, book)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    trade_id, asset.upper(), direction.lower(), strategy, strategy,
                    risk_pct, entry_price, ASSET_GROUP.get(asset.upper(), "unknown"),
                    get_now().isoformat(), exec_type or None, book_label or None,
                ),
            )
        log.info("Registered position: %s %s %s @ %.2f (risk: %.2f%%)", trade_id, direction, asset, entry_price, risk_pct * 100)


def release(trade_id: str) -> bool:
    """Free risk budget when a position closes."""
    with _POSITION_LOCK:
        with get_db() as conn:
            result = conn.execute("DELETE FROM portfolio_positions WHERE trade_id = ?", (trade_id,))
            if result.rowcount > 0:
                log.info("Released position: %s", trade_id)
                return True
        return False


def _rebuild_portfolio_positions(conn) -> int:
    limits = _get_risk_limits()
    per_strategy_max = float(limits["per_strategy_max"])
    conn.execute("DELETE FROM portfolio_positions")

    rows = conn.execute(
        "SELECT * FROM trades WHERE status = 'OPEN'"
    ).fetchall()
    for t in rows:
        strategy_id = t.get("strategy_id") if isinstance(t, dict) else None
        execution_type = t["execution_type"] if "execution_type" in t.keys() else None
        book = t["book"] if "book" in t.keys() else None
        # M2: a failed-open trade is kept OPEN so the exchange-verification
        # reconciler can adopt it IF the order actually filled — but it must NOT
        # occupy a risk slot (can_open Rule 2) while it has not reached the
        # exchange, or it blocks same-asset reopen for the whole grace window.
        # Skip it here ONLY for a bounded grace window: once a fill records an
        # exchange order id the next rebuild re-adds it; and if the order ACTUALLY
        # filled but its id was never recorded (entry filled, a protective leg
        # was rejected -> market_order raised before persisting the fill), the
        # time-bound ensures the position is re-counted into the risk budget
        # after the grace rather than being stranded outside it forever. A
        # genuinely-unfilled trade is closed by the exchange-verify path within
        # that window, so re-counting after the grace is safe.
        try:
            _sd = parse_trade_signal_data(t["signal_data"] if "signal_data" in t.keys() else None)
            # A transport timeout or failed fill write can leave a submitted
            # live entry without an order ID. Retain that exposure until the
            # venue reconciles it, including across a process restart.
            awaiting_fill = execution_type == "live" and (
                _sd.get("entry_finalization_state") in ("order_pending", "reconcile_required")
                or _sd.get("fill_persistence_failed")
            )
            if _sd.get("pending_open_reconcile") and not awaiting_fill and not (
                _sd.get("entry_exchange_order_id") or _sd.get("entry_exchange_client_order_id")
            ):
                _pending_at = _sd.get("pending_open_reconcile_at")
                _fresh = True
                if _pending_at:
                    try:
                        _age = (get_now() - datetime.fromisoformat(str(_pending_at).replace("Z", "+00:00"))).total_seconds()
                        _fresh = _age < _PENDING_OPEN_SLOT_FREE_SECONDS
                    except Exception:
                        _fresh = True
                if _fresh:
                    continue
        except Exception:
            pass
        conn.execute(
            """INSERT INTO portfolio_positions
            (trade_id, asset, direction, strategy, strategy_id, risk_pct, entry_price, correlation_group, opened_at, execution_type, book)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                t["id"], t["asset"], t["direction"], t["strategy"], strategy_id or t["strategy"],
                t["risk_pct"] or per_strategy_max, t["entry_price"] or 0,
                ASSET_GROUP.get(t["asset"], "unknown"), t["opened_at"] or "",
                execution_type, book,
            ),
        )
    return len(rows)


def sync_from_trades():
    """Rebuild risk state from open trades in SQLite."""
    with get_db() as conn:
        return _rebuild_portfolio_positions(conn)


def _get_recovery_state() -> dict[str, object]:
    raw_state = kv_get("daemon_state", {}) or {}
    state = raw_state if isinstance(raw_state, dict) else {}
    return {
        "recovery_active": bool(state.get("recovery_active", False)),
        "recovery_status": str(state.get("recovery_status") or "idle"),
        "recovery_started_at": state.get("recovery_started_at"),
        "recovery_position_count": int(state.get("recovery_position_count", 0) or 0),
        "recovery_discrepancy_count": int(state.get("recovery_discrepancy_count", 0) or 0),
        "recovery_requires_operator": bool(state.get("recovery_requires_operator", False)),
        "recovery_batch_id": state.get("recovery_batch_id"),
        "recovery_summary": str(state.get("recovery_summary") or "").strip(),
        "recovery_open_order_count": int(state.get("recovery_open_order_count", 0) or 0),
        "recovery_last_checked_at": state.get("recovery_last_checked_at"),
        "recovery_network": state.get("recovery_network"),
    }


def _normalize_recovery_size_key(value: object) -> str | None:
    try:
        size = abs(float(value or 0))
    except Exception:
        return None
    if size <= 0:
        return None
    return f"{size:.8f}"


def _normalize_recovery_order_id(value: object) -> str | None:
    raw = str(value or "").strip()
    return raw or None


def _parse_trade_sort_timestamp(trade: dict) -> float | None:
    for key in ("closed_at", "opened_at", "created_at"):
        raw = str(trade.get(key) or "").strip()
        if not raw:
            continue
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except Exception:
            continue
    return None


def _resolve_trade_candidate(
    candidates: list[dict],
    *,
    base_reason: str,
    reference_timestamp_ms: int | None = None,
) -> tuple[dict | None, str | None]:
    if not candidates:
        return None, None
    if len(candidates) == 1:
        return candidates[0], base_reason
    if reference_timestamp_ms is None:
        return None, f"ambiguous_{base_reason}"

    reference_seconds = float(reference_timestamp_ms) / 1000.0
    scored_candidates: list[tuple[float, dict]] = []
    for trade in candidates:
        trade_ts = _parse_trade_sort_timestamp(trade)
        if trade_ts is None:
            continue
        scored_candidates.append((abs(trade_ts - reference_seconds), trade))
    if not scored_candidates:
        return None, f"ambiguous_{base_reason}"

    scored_candidates.sort(key=lambda item: item[0])
    if len(scored_candidates) > 1 and abs(scored_candidates[0][0] - scored_candidates[1][0]) < 1e-9:
        return None, f"ambiguous_{base_reason}"
    return scored_candidates[0][1], f"{base_reason}_time_tiebreak"


def _first_item(values: list | tuple | None):
    if not isinstance(values, (list, tuple)) or not values:
        return None
    return values[0]


def _extract_close_price(result: object) -> float | None:
    """The bookable price from a close_position response: the REAL fill (avgPx,
    surfaced as ``exit_price``), else the mid at request time (an honest market
    print). NEVER ``close_price`` — that is the aggressive IOC *limit* (mid padded
    by up to the emergency slippage tier, 300+ bps); booking it recorded exits at
    prices the market never traded (the 2026-06-28 kill-switch closes E0001/E0002,
    +259/+309 bps beyond the bar range, a winning short recorded as a loss)."""
    if not isinstance(result, dict):
        return None
    for key in ("exit_price", "mid"):
        raw_value = result.get(key)
        if raw_value is None or isinstance(raw_value, bool):
            continue
        try:
            close_price = float(raw_value)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(close_price) and close_price > 0:
            return close_price
    return None


def _close_residual_size(result: object, fallback_requested: float) -> float:
    """M8: unfilled size left after a (no-error) close response.

    An unknown fill size is the full requested residual.  Reduce-only retries
    cannot reverse the position, while assuming an ambiguous response completed
    can make the kill-switch close local state around real venue exposure.
    """
    from forven.execution_results import parse_close_receipt

    receipt = parse_close_receipt(result, fallback_requested)
    return receipt.residual_size


def _close_result_error(result: object) -> str | None:
    if result is None:
        return "missing close response"
    if not isinstance(result, dict):
        return f"unexpected close response type: {type(result).__name__}"
    error = str(result.get("error") or "").strip()
    if error:
        return error
    status = str(result.get("status") or "").strip().lower()
    if status in {"error", "failed", "fail"}:
        detail = str(result.get("message") or result.get("error") or status).strip()
        return detail or f"close response status={status}"
    # M8: a top-level status='ok' can still wrap a PER-STATUS error — a reduce-only
    # IOC that crosses NO liquidity returns {status:'ok', response:{data:{statuses:
    # [{error:'Order could not immediately match ...'}]}}} with no fill. Without
    # this, the kill-switch would treat a total no-fill as a clean close and skip
    # slippage escalation, stranding the position.
    try:
        statuses = (((result.get("response") or {}).get("data") or {}).get("statuses")) or []
        for st in statuses:
            if isinstance(st, dict):
                st_err = str(st.get("error") or "").strip()
                if st_err:
                    return st_err
    except Exception:
        pass
    return None


def _normalize_exchange_positions(hl_positions: list[dict] | None) -> list[dict[str, object]]:
    # Never drop a malformed row. A partial account would make just that
    # asset look closed, bypassing even the consecutive empty-read guard.
    if not isinstance(hl_positions, list):
        raise ValueError("Missing exchange positions. Wait for a complete wallet update.")
    normalized_positions: list[dict[str, object]] = []
    for raw_position in hl_positions:
        position = raw_position.get("position", raw_position) if isinstance(raw_position, dict) else None
        if not isinstance(position, dict):
            raise ValueError("Invalid exchange position. Wait for a complete wallet update.")
        coin = position.get("coin") or position.get("asset")
        size = position.get("szi")
        try:
            signed_size = float(size)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("Invalid exchange size. Check Live Trades and retry.") from None
        if not isinstance(coin, str) or not coin.strip() or isinstance(size, bool) or not math.isfinite(signed_size):
            raise ValueError("Invalid exchange asset or size. Check Live Trades and retry.")
        asset = coin.strip().upper()
        if signed_size == 0:
            continue
        leverage_raw = position.get("leverage")
        if isinstance(leverage_raw, dict):
            leverage_value = leverage_raw.get("value")
        else:
            leverage_value = leverage_raw
        normalized_positions.append(
            {
                "asset": asset,
                "size": abs(signed_size),
                "direction": "long" if signed_size > 0 else "short",
                "entry_price": float(position.get("entryPx", 0) or 0),
                "leverage": float(leverage_value or 1.0),
                "raw": position,
            }
        )
    return normalized_positions


def _snapshot_exchange_state(
    testnet: bool, *, open_orders: list[dict] | None = None, account_address: str | None = None
) -> dict[str, object]:
    from forven.exchange.hyperliquid import get_all_mids, get_open_orders, get_positions

    # Pass account_address only when scoping to a sub-account, so the master
    # (legacy) path calls these with their exact prior signature.
    pos_kwargs = {"account_address": account_address} if account_address else {}
    hl_data = get_positions(testnet=testnet, **pos_kwargs)
    if not isinstance(hl_data, dict) or hl_data.get("error") or hl_data.get("degraded"):
        raise ValueError("Exchange positions are unavailable. Verify the account and retry.")
    hl_positions = hl_data.get("positions")
    normalized = _normalize_exchange_positions(hl_positions)
    resolved_open_orders = open_orders
    if resolved_open_orders is None:
        try:
            resolved_open_orders = get_open_orders(testnet=testnet, **pos_kwargs)
        except Exception as exc:
            raise RuntimeError("Could not verify open orders. Check Live Trades and retry.") from exc
    if not isinstance(resolved_open_orders, list) or any(
        not isinstance(order, dict) or not (order.get("coin") or order.get("asset"))
        or not (order.get("oid") or order.get("order_id"))
        for order in resolved_open_orders
    ):
        raise ValueError("Incomplete exchange orders. Wait for a complete wallet update.")

    price_map: dict[str, float] = {}
    try:
        mids = get_all_mids(testnet=testnet)
        if isinstance(mids, dict):
            price_map = {str(k).upper(): float(v) for k, v in mids.items() if float(v) > 0}
    except Exception:
        price_map = {}

    return {
        "raw_positions": list(hl_positions),
        "positions": normalized,
        "open_orders": list(resolved_open_orders),
        "price_map": price_map,
    }


def _get_reduce_only_orders_for_asset(open_orders: list[dict] | None, asset: str) -> list[dict]:
    normalized_asset = str(asset or "").strip().upper()
    if not normalized_asset or not isinstance(open_orders, list):
        return []
    matches: list[dict] = []
    for raw_order in open_orders:
        if not isinstance(raw_order, dict):
            continue
        coin = str(raw_order.get("coin") or raw_order.get("asset") or "").strip().upper()
        if coin != normalized_asset:
            continue
        if not bool(raw_order.get("reduceOnly", raw_order.get("reduce_only", False))):
            continue
        matches.append(dict(raw_order))
    return matches


def _cancel_reduce_only_orders_for_asset(
    asset: str,
    *,
    testnet: bool,
    open_orders: list[dict] | None,
    vault_address: str | None = None,
    only_oids: set[str] | None = None,
) -> tuple[list[dict], list[dict]]:
    from forven.exchange.hyperliquid import cancel_order

    normalized_asset = str(asset or "").strip().upper()
    if not normalized_asset:
        return [], list(open_orders or [])

    # M10: when only_oids is given, cancel ONLY those specific stop/TP orders
    # (the closing trade's own protective orders) — never strip a coexisting
    # trade's stop on the same asset/book. Normalize for '123' vs 123 equality.
    normalized_only = (
        {_normalize_recovery_order_id(o) for o in only_oids if _normalize_recovery_order_id(o)}
        if only_oids is not None
        else None
    )

    # NETTING-1: the engine's disaster stop is the coin's only resting protection.
    # A "cancel this trade's leftovers" sweep must not take it; the engine alone
    # replaces or removes it (it can still be cancelled by naming its id).
    protected_oids: set[str] = set()
    if normalized_only is None and not vault_address and _live_netting_on():
        try:
            from forven import live_netting

            protected_oids = {
                _normalize_recovery_order_id(o) for o in live_netting.disaster_stop_oids(normalized_asset)
            }
        except Exception:  # noqa: BLE001 - unknown: cancel nothing rather than the stop
            return [], list(open_orders or [])

    cancelled: list[dict] = []
    remaining: list[dict] = []
    for order in list(open_orders or []):
        if not isinstance(order, dict):
            continue
        order_asset = str(order.get("coin") or order.get("asset") or "").strip().upper()
        if order_asset != normalized_asset or not bool(order.get("reduceOnly", order.get("reduce_only", False))):
            remaining.append(order)
            continue
        raw_oid = order.get("oid") or order.get("orderId") or order.get("order_id")
        normalized_oid = _normalize_recovery_order_id(raw_oid)
        if not normalized_oid:
            remaining.append(order)
            continue
        if normalized_only is not None and normalized_oid not in normalized_only:
            # Belongs to a different trade on this asset — leave it intact.
            remaining.append(order)
            continue
        if normalized_oid in protected_oids:
            remaining.append(order)
            continue
        try:
            # Only reduce-only protective orders reach here (filtered above).
            cancel_kwargs = {"testnet": testnet, "protective_cleanup": True}
            if vault_address:
                cancel_kwargs["vault_address"] = vault_address
            result = cancel_order(normalized_asset, int(normalized_oid), **cancel_kwargs)
        except Exception as exc:
            remaining.append(order)
            cancelled.append(
                {
                    "asset": normalized_asset,
                    "oid": int(normalized_oid),
                    "error": str(exc),
                }
            )
            continue
        cancelled.append(
            {
                "asset": normalized_asset,
                "oid": int(normalized_oid),
                "result": result,
            }
        )
    return cancelled, remaining


def cancel_reduce_only_orders_for_asset(
    asset: str,
    *,
    testnet: bool,
    open_orders: list[dict] | None = None,
    vault_address: str | None = None,
    only_oids: set[str] | None = None,
) -> list[dict]:
    if open_orders is None:
        try:
            from forven.exchange.hyperliquid import get_open_orders

            oo_kwargs = {"account_address": vault_address} if vault_address else {}
            open_orders = get_open_orders(testnet=testnet, **oo_kwargs)
        except Exception:
            open_orders = []
    cancelled, _ = _cancel_reduce_only_orders_for_asset(
        asset,
        testnet=testnet,
        open_orders=open_orders,
        vault_address=vault_address,
        only_oids=only_oids,
    )
    return cancelled


def _order_size_for_protection(order: dict) -> float:
    for key in ("origSz", "sz", "size"):
        try:
            value = abs(float(order.get(key, 0) or 0))
        except Exception:
            value = 0.0
        if value > 0:
            return value
    return 0.0


def _coerce_positive_float(value: object) -> float | None:
    try:
        parsed = float(value)
    except Exception:
        return None
    if parsed <= 0:
        return None
    return parsed


def _get_recovery_emergency_stop_max_pct(settings: dict) -> float:
    raw_value = settings.get("recovery_emergency_stop_max_pct", 5)
    try:
        pct = float(raw_value)
    except Exception:
        pct = 5.0
    pct = max(0.25, min(pct, 25.0))
    return pct / 100.0


def _position_reference_price(position: dict, price_map: dict[str, float] | None = None) -> float | None:
    asset = str(position.get("asset") or "").strip().upper()
    if isinstance(price_map, dict):
        try:
            market_price = float(price_map.get(asset, 0) or 0)
        except Exception:
            market_price = 0.0
        if market_price > 0:
            return market_price
    return _coerce_positive_float(position.get("entry_price"))


def _is_recovery_stop_sane(
    *,
    direction: str,
    stop_price: float | None,
    reference_price: float | None,
    max_distance_pct: float,
) -> bool:
    if stop_price is None or reference_price is None or reference_price <= 0:
        return False
    if max_distance_pct <= 0:
        return False

    normalized_direction = str(direction or "").strip().lower() or "long"
    if normalized_direction == "short":
        if stop_price <= reference_price:
            return False
    elif stop_price >= reference_price:
        return False

    distance_pct = abs(reference_price - stop_price) / reference_price
    return distance_pct <= max_distance_pct


def _extract_prior_stop_candidate(matched_trade: dict | None) -> tuple[float | None, str | None]:
    if not matched_trade:
        return None, None
    signal_data = parse_trade_signal_data(matched_trade.get("signal_data"))
    for key, source in (
        ("exchange_stop_price", "prior_exchange_stop_price"),
        ("stop_loss", "prior_signal_stop"),
        ("stop_loss_price", "prior_signal_stop_price"),
    ):
        candidate = _coerce_positive_float(signal_data.get(key))
        if candidate is not None:
            return candidate, source
    return None, None


def _derive_emergency_stop_price(
    position: dict,
    *,
    reference_price: float | None,
    settings: dict,
) -> tuple[float | None, float | None]:
    if reference_price is None or reference_price <= 0:
        return None, None
    leverage = _coerce_positive_float(position.get("leverage")) or 1.0
    max_risk_pct = _coerce_positive_float(settings.get("max_risk_per_trade_pct"))
    if max_risk_pct is None:
        limits = _get_risk_limits()
        max_risk_fraction = float(limits.get("max_risk_per_trade", MAX_RISK_PER_TRADE) or MAX_RISK_PER_TRADE)
    else:
        max_risk_fraction = max_risk_pct / 100.0
    max_distance_pct = _get_recovery_emergency_stop_max_pct(settings)
    distance_pct = min(max_risk_fraction / leverage, max_distance_pct)
    if distance_pct <= 0:
        return None, None

    direction = str(position.get("direction") or "").strip().lower() or "long"
    if direction == "short":
        stop_price = reference_price * (1.0 + distance_pct)
    else:
        stop_price = reference_price * (1.0 - distance_pct)
    return stop_price, distance_pct


def _persist_trade_protection_metadata(conn, trade_id: str, protection: dict[str, object]) -> None:
    normalized_trade_id = str(trade_id or "").strip()
    if not normalized_trade_id:
        return
    row = conn.execute(
        "SELECT signal_data FROM trades WHERE id = ?",
        (normalized_trade_id,),
    ).fetchone()
    if not row:
        return
    trade_row = dict(row)
    signal_data = parse_trade_signal_data(trade_row.get("signal_data"))
    stop_price = _coerce_positive_float(protection.get("stop_price"))
    stop_order_id = str(protection.get("placed_order_id") or protection.get("stop_order_id") or "").strip()
    stop_source = str(protection.get("stop_source") or "").strip() or None
    stop_error = str(protection.get("placement_error") or "").strip() or None
    max_distance_pct = _coerce_positive_float(protection.get("max_distance_pct"))
    reference_price = _coerce_positive_float(protection.get("reference_price"))

    if stop_price is not None:
        signal_data["stop_loss"] = stop_price
        signal_data["exchange_stop_price"] = stop_price
    if stop_order_id:
        signal_data["exchange_stop_order_id"] = stop_order_id
    if stop_source is not None:
        signal_data["stop_loss_source"] = stop_source
        signal_data["recovery_stop_source"] = stop_source
    if max_distance_pct is not None:
        signal_data["recovery_stop_max_distance_pct"] = float(max_distance_pct)
    if reference_price is not None:
        signal_data["recovery_stop_reference_price"] = float(reference_price)
    signal_data["exchange_stop_requested"] = bool(stop_price is not None or stop_order_id)
    signal_data["recovery_protection_status"] = str(protection.get("status") or "missing")
    signal_data["recovery_covered_size"] = float(protection.get("covered_size", 0.0) or 0.0)
    signal_data["recovery_open_order_ids"] = list(protection.get("order_ids") or [])
    if stop_error is not None:
        signal_data["recovery_stop_restore_error"] = stop_error
    else:
        signal_data.pop("recovery_stop_restore_error", None)

    conn.execute(
        "UPDATE trades SET signal_data = ? WHERE id = ?",
        (json.dumps(signal_data), normalized_trade_id),
    )


def _finalize_matched_open_trade(conn, trade: dict, position: dict) -> dict | None:
    """Commit exchange-authoritative entry fields for one matched OPEN trade.

    This closes the post-fill crash/write-failure gap: protection reconciliation
    previously matched the real position but left a stale requested size and entry
    price in SQLite indefinitely.
    """
    trade_id = str(trade.get("id") or "").strip()
    entry_price = _coerce_positive_float(position.get("entry_price"))
    position_size = _coerce_positive_float(position.get("size"))
    if not trade_id or entry_price is None or position_size is None:
        return None

    signal_data = parse_trade_signal_data(trade.get("signal_data"))
    previous_state = str(signal_data.get("entry_finalization_state") or "").strip() or None
    previous_entry = _coerce_positive_float(trade.get("fill_entry_price"))
    previous_size = _coerce_positive_float(trade.get("size"))
    needs_finalization = bool(
        signal_data.get("pending_open_reconcile")
        or signal_data.get("fill_persistence_failed")
        or previous_state in {"order_pending", "reconcile_required"}
        or previous_entry is None
        or previous_size is None
        or abs(previous_entry - entry_price) > max(1e-9, entry_price * 1e-9)
        or abs(previous_size - position_size) > max(1e-9, position_size * 1e-9)
    )
    if not needs_finalization:
        return None

    finalized_at = get_now().isoformat()
    for stale_key in (
        "pending_open_reconcile",
        "pending_open_reconcile_at",
        "open_execution_failure_reason",
        "fill_persistence_failed",
    ):
        signal_data.pop(stale_key, None)
    signal_data["filled_size"] = float(position_size)
    signal_data["entry_finalization_state"] = "finalized_reconciled"
    signal_data["entry_finalized_at"] = finalized_at
    signal_data["entry_reconciled_at"] = finalized_at

    conn.execute(
        "UPDATE trades SET entry_price = ?, fill_entry_price = ?, size = ?, signal_data = ? "
        "WHERE id = ? AND status = 'OPEN'",
        (
            float(entry_price),
            float(entry_price),
            float(position_size),
            json.dumps(signal_data),
            trade_id,
        ),
    )
    conn.execute(
        "UPDATE portfolio_positions SET entry_price = ? WHERE trade_id = ?",
        (float(entry_price), trade_id),
    )
    return {
        "type": "entry_finalized",
        "trade_id": trade_id,
        "asset": str(position.get("asset") or trade.get("asset") or "").strip().upper(),
        "previous_state": previous_state,
        "entry_price": float(entry_price),
        "filled_size": float(position_size),
    }


def _repair_position_protection(
    position: dict,
    *,
    matched_trade: dict | None,
    open_orders: list[dict] | None,
    price_map: dict[str, float] | None,
    testnet: bool,
    account_address: str | None = None,
) -> tuple[dict[str, object], list[dict]]:
    settings = _load_risk_settings()
    protection = _summarize_position_protection(position, open_orders)
    protection["reference_price"] = _position_reference_price(position, price_map)
    protection["max_distance_pct"] = _get_recovery_emergency_stop_max_pct(settings)
    protection["stop_source"] = "existing_live_reduce_only_stop" if protection.get("fully_protected") else None
    protection["stop_price"] = None
    protection["placed_order_id"] = None
    protection["placement_error"] = None
    if protection.get("fully_protected"):
        return protection, list(open_orders or [])

    reference_price = _coerce_positive_float(protection.get("reference_price"))
    max_distance_pct = float(protection.get("max_distance_pct") or 0.0)
    direction = str(position.get("direction") or "").strip().lower() or "long"
    candidate_stop, candidate_source = _extract_prior_stop_candidate(matched_trade)
    if candidate_stop is not None and _is_recovery_stop_sane(
        direction=direction,
        stop_price=candidate_stop,
        reference_price=reference_price,
        max_distance_pct=max_distance_pct,
    ):
        stop_price = candidate_stop
        stop_source = str(candidate_source or "prior_signal_stop")
    else:
        stop_price, _ = _derive_emergency_stop_price(
            position,
            reference_price=reference_price,
            settings=settings,
        )
        stop_source = "emergency_risk_clamp" if stop_price is not None else None

    protection["stop_price"] = stop_price
    protection["stop_source"] = stop_source
    if stop_price is None:
        return protection, list(open_orders or [])

    try:
        from forven.exchange.hyperliquid import place_protective_stop

        stop_kwargs = {"testnet": testnet}
        if account_address:
            stop_kwargs["vault_address"] = account_address
        result = place_protective_stop(
            str(position.get("asset") or ""),
            direction,
            abs(float(position.get("size") or 0)),
            float(stop_price),
            **stop_kwargs,
        )
    except Exception as exc:
        result = {"error": str(exc)}

    stop_order_id = _normalize_recovery_order_id((result or {}).get("stop_order_id") or (result or {}).get("order_id"))
    if not isinstance(result, dict) or result.get("error") or not stop_order_id:
        protection["placement_error"] = str((result or {}).get("error") or "protective stop placement failed")
        return protection, list(open_orders or [])

    updated_open_orders = list(open_orders or [])
    updated_open_orders.append(
        {
            "coin": str(position.get("asset") or "").strip().upper(),
            "oid": stop_order_id,
            "reduceOnly": True,
            "origSz": abs(float(position.get("size") or 0)),
            "sz": abs(float(position.get("size") or 0)),
            "triggerPx": float(stop_price),
        }
    )
    updated_protection = _summarize_position_protection(position, updated_open_orders)
    updated_protection["reference_price"] = reference_price
    updated_protection["max_distance_pct"] = max_distance_pct
    updated_protection["stop_source"] = stop_source
    updated_protection["stop_price"] = float(stop_price)
    updated_protection["placed_order_id"] = stop_order_id
    updated_protection["placement_error"] = None
    return updated_protection, updated_open_orders


def _order_is_stop_loss(order: dict, position: dict | None = None) -> bool:
    """Classify a reduce-only order as a protective STOP-LOSS (not a take-profit).

    Prefers explicit exchange fields (tpsl / orderType); falls back to trigger
    geometry vs the position's entry. FAIL-SAFE: when it can't be classified it
    returns False (NOT counted as stop coverage) so reconciliation errs toward
    re-placing a real stop rather than assuming a take-profit protects you.
    """
    if not isinstance(order, dict):
        return False
    tpsl = str(order.get("tpsl") or "").strip().lower()
    if tpsl in ("sl", "tp"):
        return tpsl == "sl"
    otype = str(order.get("orderType") or order.get("order_type") or "").strip().lower()
    if otype:
        if "take profit" in otype or otype in ("tp", "takeprofit"):
            return False
        if "stop" in otype:
            return True
    # Hyperliquid's basic openOrders endpoint omits tpsl/orderType/triggerPx for
    # trigger orders — it returns the trigger price as `limitPx` plus `side`. So
    # classify by geometry: a protective stop closes the position at a LOSS
    # (long -> trigger BELOW entry; short -> trigger ABOVE entry); a take-profit
    # sits on the profit side.
    trigger = _coerce_positive_float(
        order.get("triggerPx")
        or order.get("trigger_px")
        or order.get("limitPx")
        or order.get("limit_px")
    )
    direction = str((position or {}).get("direction") or "").strip().lower()
    ref = _coerce_positive_float((position or {}).get("entry_price"))
    if trigger is not None and ref is not None and direction in ("long", "short"):
        return trigger < ref if direction == "long" else trigger > ref
    # SIZE-2: only a PRICELESS resting reduce-only order is unambiguously a stop —
    # a take-profit ALWAYS carries a price. A priced-but-unclassifiable trigger
    # (entry price / direction unknown) must NOT be silently counted as stop
    # coverage, or _repair_position_protection skips re-placing a real protective
    # stop and leaves the position effectively naked. Fail SAFE: treat unknown as
    # 'not a stop' so reconciliation re-arms protection.
    if trigger is None:
        return True
    return False


def _summarize_position_protection(position: dict, open_orders: list[dict] | None) -> dict[str, object]:
    asset = str(position.get("asset") or "").strip().upper()
    position_size = abs(float(position.get("size") or 0))
    reduce_only_orders = _get_reduce_only_orders_for_asset(open_orders, asset)
    # B3: ONLY stop-loss reduce-only orders count as protective coverage. A
    # take-profit (also reduce-only) must never make a stop-less position look
    # "protected" — that would suppress stop restoration in reconciliation.
    stop_orders = [o for o in reduce_only_orders if _order_is_stop_loss(o, position)]
    order_ids = [
        order_id
        for order_id in (
            _normalize_recovery_order_id(order.get("oid"))
            for order in stop_orders
        )
        if order_id
    ]
    covered_size = sum(_order_size_for_protection(order) for order in stop_orders)
    fully_protected = position_size > 0 and covered_size >= (position_size * 0.99)
    partially_protected = covered_size > 0 and not fully_protected

    if fully_protected:
        status = "protected"
    elif partially_protected:
        status = "partial"
    else:
        status = "missing"

    return {
        "status": status,
        "position_size": position_size,
        "covered_size": round(float(covered_size), 8),
        "order_ids": order_ids,
        "order_count": len(order_ids),
        "fully_protected": fully_protected,
        "partially_protected": partially_protected,
    }


def _position_entry_order_ids(position: dict) -> set[str]:
    raw_position = position.get("raw")
    candidates = [
        position.get("entry_order_id"),
        position.get("entryOrderId"),
        position.get("entry_order"),
        position.get("entryOid"),
        position.get("openOrderId"),
        position.get("order_id"),
        position.get("orderId"),
        position.get("oid"),
    ]
    if isinstance(raw_position, dict):
        candidates.extend(
            [
                raw_position.get("entry_order_id"),
                raw_position.get("entryOrderId"),
                raw_position.get("entry_order"),
                raw_position.get("entryOid"),
                raw_position.get("openOrderId"),
                raw_position.get("order_id"),
                raw_position.get("orderId"),
                raw_position.get("oid"),
            ]
        )
    return {
        order_id
        for order_id in (_normalize_recovery_order_id(candidate) for candidate in candidates)
        if order_id
    }


def _match_exchange_position_to_trade(
    position: dict,
    *,
    candidate_trades: list[dict],
    open_orders: list[dict] | None = None,
) -> tuple[dict | None, str | None]:
    asset = str(position.get("asset") or "").strip().upper()
    direction = str(position.get("direction") or "").strip().lower()
    size_key = _normalize_recovery_size_key(position.get("size"))
    asset_orders = _get_reduce_only_orders_for_asset(open_orders, asset)
    live_order_ids = {
        order_id
        for order_id in (
            _normalize_recovery_order_id(order.get("oid"))
            for order in asset_orders
        )
        if order_id
    }
    reference_timestamp_ms = None
    if asset_orders:
        timestamps = []
        for order in asset_orders:
            try:
                timestamps.append(int(order.get("timestamp", 0) or 0))
            except Exception:
                continue
        if timestamps:
            reference_timestamp_ms = max(timestamps)

    entry_order_ids = _position_entry_order_ids(position)
    if entry_order_ids:
        entry_matches = []
        for trade in candidate_trades:
            signal_data = parse_trade_signal_data(trade.get("signal_data"))
            entry_order_id = _normalize_recovery_order_id(signal_data.get("entry_exchange_order_id"))
            if entry_order_id and entry_order_id in entry_order_ids:
                entry_matches.append(trade)
        matched_trade, matched_reason = _resolve_trade_candidate(
            entry_matches,
            base_reason="entry_exchange_order_id",
            reference_timestamp_ms=reference_timestamp_ms,
        )
        if matched_trade or matched_reason:
            return matched_trade, matched_reason

    if live_order_ids:
        stop_matches = []
        for trade in candidate_trades:
            signal_data = parse_trade_signal_data(trade.get("signal_data"))
            stop_order_id = _normalize_recovery_order_id(signal_data.get("exchange_stop_order_id"))
            if stop_order_id and stop_order_id in live_order_ids:
                stop_matches.append(trade)
        matched_trade, matched_reason = _resolve_trade_candidate(
            stop_matches,
            base_reason="exchange_stop_order_id",
            reference_timestamp_ms=reference_timestamp_ms,
        )
        if matched_trade or matched_reason:
            return matched_trade, matched_reason

    size_matches = []
    for trade in candidate_trades:
        trade_asset = str(trade.get("asset") or "").strip().upper()
        trade_direction = str(trade.get("direction") or "").strip().lower()
        trade_size_key = _normalize_recovery_size_key(trade.get("size"))
        if trade_asset == asset and trade_direction == direction and trade_size_key == size_key:
            size_matches.append(trade)
    matched_trade, matched_reason = _resolve_trade_candidate(
        size_matches,
        base_reason="asset_direction_size",
        reference_timestamp_ms=reference_timestamp_ms,
    )
    return matched_trade, matched_reason


def _insert_recovered_trade(
    conn,
    *,
    position: dict,
    matched_trade: dict | None,
    match_reason: str,
    recovery_batch_id: str | None,
    testnet: bool,
    protection: dict[str, object] | None = None,
    book_label: str | None = None,
) -> dict:
    limits = _get_risk_limits()
    default_risk_pct = float(limits["per_strategy_max"])
    recovered_trade_id = next_container_id(conn, "E")
    matched_signal_data = parse_trade_signal_data((matched_trade or {}).get("signal_data"))
    signal_data = dict(matched_signal_data)
    for stale_key in (
        "close_reason",
        "close_incomplete",
        "close_price_source",
        "pending_open_reconcile",
        "pending_open_reconcile_at",
        "open_execution_failure_reason",
        "recovery_reason",
        "recovery_match_reason",
        "recovery_adopted_at",
        "recovered_from_trade_id",
        "recovery_batch_id",
    ):
        signal_data.pop(stale_key, None)

    asset = str(position.get("asset") or "").strip().upper()
    direction = str(position.get("direction") or "").strip().lower() or "long"
    # The book this recovered position belongs to: the reconcile pass's label
    # (per-account), else the matched trade's stored book, else NULL (master).
    recovered_book = str(book_label or (matched_trade or {}).get("book") or "").strip() or None
    size = abs(float(position.get("size") or 0))
    entry_price = float(position.get("entry_price") or 0)
    leverage = float(
        (matched_trade or {}).get("leverage")
        or position.get("leverage")
        or 1.0
    )
    risk_pct = float((matched_trade or {}).get("risk_pct") or default_risk_pct)
    strategy = str(
        (matched_trade or {}).get("strategy_id")
        or (matched_trade or {}).get("strategy")
        or "exchange_recovered"
    ).strip() or "exchange_recovered"
    strategy_name = str(
        (matched_trade or {}).get("strategy_name")
        or (matched_trade or {}).get("strategy")
        or strategy
    ).strip() or strategy
    symbol = str((matched_trade or {}).get("symbol") or asset).strip() or asset
    timeframe = str((matched_trade or {}).get("timeframe") or "").strip() or None
    # A recovered/adopted position is a REAL position on the exchange wallet,
    # so its scope must follow the execution MODE, not the testnet network flag
    # (this app runs "live" against testnet by design). Resolving from `testnet`
    # would stamp a genuine real position 'paper_challenger', and can_open()
    # would then leave it OUT of the pooled live scope — not counted against the
    # global cap and not enforcing one-net-position-per-asset on the shared
    # wallet. A matched paper trade keeps its own (paper) execution_type.
    from forven.config import get_execution_mode as _get_execution_mode
    _recovery_mode = str(_get_execution_mode() or "").strip().lower()
    _recovered_default_exec = "live" if _recovery_mode in {"live", "mainnet"} else "paper_challenger"
    execution_type = str(
        (matched_trade or {}).get("execution_type")
        or _recovered_default_exec
    ).strip() or _recovered_default_exec
    opened_at = str((matched_trade or {}).get("opened_at") or get_now().isoformat())
    protection = dict(protection or _summarize_position_protection(position, None))
    live_stop_order_ids = list(protection.get("order_ids") or [])
    first_stop_order_id = _first_item(live_stop_order_ids)
    if first_stop_order_id:
        signal_data["exchange_stop_order_id"] = first_stop_order_id

    signal_data["recovery_reason"] = "startup_missing_in_sqlite"
    signal_data["recovery_match_reason"] = str(match_reason or "unmatched")
    signal_data["recovery_adopted_at"] = get_now().isoformat()
    signal_data["recovery_network"] = "testnet" if testnet else "mainnet"
    signal_data["recovery_batch_id"] = str(recovery_batch_id or "")
    signal_data["recovery_open_order_ids"] = live_stop_order_ids
    signal_data["recovery_protection_status"] = str(protection.get("status") or "missing")
    signal_data["recovery_covered_size"] = float(protection.get("covered_size", 0.0) or 0.0)
    if protection.get("stop_source"):
        signal_data["stop_loss_source"] = str(protection.get("stop_source"))
        signal_data["recovery_stop_source"] = str(protection.get("stop_source"))
    if protection.get("stop_price") is not None:
        signal_data["stop_loss"] = float(protection.get("stop_price") or 0.0)
        signal_data["exchange_stop_price"] = float(protection.get("stop_price") or 0.0)
    if protection.get("placement_error"):
        signal_data["recovery_stop_restore_error"] = str(protection.get("placement_error"))
    if protection.get("max_distance_pct") is not None:
        signal_data["recovery_stop_max_distance_pct"] = float(protection.get("max_distance_pct") or 0.0)
    if protection.get("reference_price") is not None:
        signal_data["recovery_stop_reference_price"] = float(protection.get("reference_price") or 0.0)
    signal_data["exchange_stop_requested"] = bool(
        protection.get("stop_price") is not None or live_stop_order_ids
    )
    if matched_trade:
        signal_data["recovered_from_trade_id"] = str(matched_trade.get("id") or "")

    # Provenance stamp (mirrors the scanner live-signal stamp): a recovered trade is a
    # real strategy-pipeline position adopted from the exchange, so it carries the same
    # validated-source vs traded-venue audit trail.
    try:
        from forven.data import get_dataset_source
        signal_data["data_source"] = get_dataset_source(asset, timeframe or "1h") or "local"
    except Exception:
        signal_data["data_source"] = "local"
    signal_data["execution_venue"] = "hyperliquid"
    signal_data["execution_mode"] = "recovered"
    signal_data["entry_finalization_state"] = "finalized_recovered"
    signal_data["entry_finalized_at"] = get_now().isoformat()

    conn.execute(
        """
        INSERT INTO trades
        (
            id, display_id, strategy, strategy_name, strategy_id, asset, symbol,
            direction, entry_price, signal_entry_price, fill_entry_price, size,
            risk_pct, leverage, status, execution_type, book, timeframe, source, signal_data, opened_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?)
        """,
        (
            recovered_trade_id,
            recovered_trade_id,
            strategy,
            strategy_name,
            strategy,
            asset,
            symbol,
            direction,
            entry_price,
            entry_price,
            entry_price,
            size,
            risk_pct,
            leverage,
            execution_type,
            recovered_book,
            timeframe,
            "exchange_recovered",
            json.dumps(signal_data),
            opened_at,
        ),
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO portfolio_positions
        (trade_id, asset, direction, strategy, strategy_id, risk_pct, entry_price, correlation_group, opened_at, execution_type, book)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            recovered_trade_id,
            asset,
            direction,
            strategy,
            strategy,
            risk_pct,
            entry_price,
            ASSET_GROUP.get(asset, "unknown"),
            opened_at,
            execution_type,
            recovered_book,
        ),
    )
    return {
        "trade_id": recovered_trade_id,
        "matched_trade_id": str((matched_trade or {}).get("id") or "").strip() or None,
        "match_reason": str(match_reason or "unmatched"),
        "asset": asset,
        "direction": direction,
        "size": size,
        "protection_status": str(protection.get("status") or "missing"),
        "protection_order_ids": live_stop_order_ids,
        "protection_stop_source": str(protection.get("stop_source") or "").strip() or None,
        "protection_stop_price": _coerce_positive_float(protection.get("stop_price")),
    }


def _norm_addr(value: object) -> str | None:
    addr = str(value or "").strip().lower()
    return addr or None


# DIRECTION-BOOKS-3: sentinel returned when a BOOKED trade's routing address can't be
# resolved reliably (a 'database is locked' settings read). It never equals a real scope
# address (None master / a sub-account), so the reconcile scope EXCLUDES the trade instead
# of mis-scoping it into the master ghost-close pass and auto-closing a real position.
_UNRESOLVABLE_ROUTE = "__route_unresolvable__"


def _trade_routed_address(trade: dict) -> str | None:
    """The sub-account address a trade routes to (None = master wallet).

    Resolved from the trade's stored direction `book` via the books settings.
    NULL/"main" book and an unconfigured long book resolve to None.

    DIRECTION-BOOKS-3: a BOOKED (long/short) trade must resolve from a RELIABLE settings
    read. books._settings() swallows a locked-DB read to {}, which would resolve a real
    sub-account trade to None (master) and let the master reconcile pass ghost-close it.
    Read settings via the re-raising kv_get and return _UNRESOLVABLE_ROUTE on any read
    failure so the scope filter skips the trade this pass (never defaults it to master).
    """
    book = trade.get("book")
    if not book or str(book).strip().lower() in ("", "main"):
        return None  # genuinely the master wallet
    try:
        raw = kv_get("forven:settings", {})
        settings = raw if isinstance(raw, dict) else {}
    except Exception:
        return _UNRESOLVABLE_ROUTE  # locked/unreadable settings — DO NOT assume master
    try:
        from forven.exchange import books
        return _norm_addr(books.book_address(book, settings=settings))
    except Exception:
        return _UNRESOLVABLE_ROUTE


def _recover_exit_from_fills(
    asset: str,
    trade: dict,
    *,
    testnet: bool,
    account_address: str | None,
) -> dict | None:
    """H4: recover a closed position's TRUE exit from the exchange fill ledger.

    When the reconciler finds a trade that is open in SQLite but gone from the
    exchange, it would otherwise stamp the reconcile-time mid as the exit price —
    which is wrong if the position was actually closed earlier (e.g. a stop fill
    at a different price). This queries the account's closing fills for the asset
    and returns the size-weighted exit price, summed fee, and the fill time so the
    PnL is recorded from what actually happened, not from "now".

    Returns None (caller falls back to the mid) on any failure or no match.
    """
    asset_u = str(asset or "").strip().upper()
    if not asset_u:
        return None

    direction = str(trade.get("direction") or "").strip().lower() or "long"
    expected_dir = "Close Long" if direction == "long" else "Close Short"

    # Bound the query to the trade's lifetime so old, unrelated closes on the
    # same coin can't be mistaken for this exit.
    start_ms: int | None = None
    opened_raw = trade.get("opened_at") or trade.get("created_at")
    if opened_raw:
        try:
            dt = datetime.fromisoformat(str(opened_raw).replace("Z", "+00:00"))
            start_ms = int(dt.timestamp() * 1000)
        except Exception:
            start_ms = None
    # Without a lower time bound we cannot tell THIS position's close from any
    # unrelated historical close on the same coin. Bail to the mid fallback
    # rather than aggregating arbitrary fills from the unbounded endpoint.
    if start_ms is None:
        return None

    try:
        from forven.exchange.hyperliquid import get_user_fills
        fills = get_user_fills(testnet, account_address=account_address, start_time_ms=start_ms)
    except Exception:
        return None
    if not fills:
        return None

    matched: list[dict] = []
    for f in fills:
        if not isinstance(f, dict):
            continue
        if str(f.get("coin") or "").strip().upper() != asset_u:
            continue
        fdir = str(f.get("dir") or "").strip()
        # Match this trade's closing side; tolerate API casing/spacing.
        if fdir.lower() != expected_dir.lower() and not fdir.lower().startswith("close"):
            continue
        if fdir.lower().startswith("close") and fdir.lower() != expected_dir.lower():
            # A close in the OTHER direction belongs to a different position.
            if ("long" in fdir.lower()) != (direction == "long"):
                continue
        matched.append(f)

    if not matched:
        return None

    # The query has only a LOWER time bound, so if this coin was re-opened and
    # re-closed in the same direction after opened_at, later closes would also
    # match. Consume fills in CHRONOLOGICAL order and stop once we have covered
    # this position's own size — that isolates the FIRST close (this trade's)
    # and never blends a subsequent unrelated position into the exit.
    matched.sort(key=lambda f: int(f.get("time") or 0))
    target_sz = abs(_coerce_non_negative_float(trade.get("size")) or 0.0)

    total_sz = 0.0
    notional = 0.0
    fee_usd = 0.0
    closed_pnl = 0.0
    last_ms = 0
    consumed = 0
    order_ids: list[str] = []
    for f in matched:
        try:
            px = float(f.get("px") or 0)
            sz = abs(float(f.get("sz") or 0))
        except Exception:
            continue
        if px <= 0 or sz <= 0:
            continue
        total_sz += sz
        notional += px * sz
        consumed += 1
        raw_oid = f.get("oid")
        if raw_oid is not None and not isinstance(raw_oid, bool):
            oid_text = str(raw_oid).strip()
            if oid_text and oid_text not in order_ids:
                order_ids.append(oid_text)
        try:
            fee_usd += float(f.get("fee") or 0)
        except Exception:
            pass
        try:
            closed_pnl += float(f.get("closedPnl") or 0)
        except Exception:
            pass
        try:
            t = int(f.get("time") or 0)
            last_ms = max(last_ms, t)
        except Exception:
            pass
        # Stop after this position's worth of closing fills (1% tolerance for
        # rounding). If size is unknown, fall back to the first fill only —
        # safer than blending every historical close on the coin.
        if target_sz > 0:
            if total_sz >= target_sz * 0.99:
                break
        else:
            break

    if total_sz <= 0 or notional <= 0:
        return None

    exit_price = notional / total_sz
    closed_at_iso = None
    if last_ms > 0:
        try:
            closed_at_iso = datetime.fromtimestamp(last_ms / 1000, tz=get_now().tzinfo).isoformat()
        except Exception:
            closed_at_iso = None

    return {
        "exit_price": exit_price,
        "fee_usd": fee_usd,
        "closed_pnl": closed_pnl,
        "closed_at": closed_at_iso,
        "fill_count": consumed,
        "recovered_size": total_sz,
        "order_id": order_ids[0] if len(order_ids) == 1 else None,
        "order_ids": order_ids,
    }


def reconcile_exchange_positions(
    testnet: bool = True,
    *,
    adopt_missing_in_sqlite: bool = False,
    open_orders: list[dict] | None = None,
    recovery_batch_id: str | None = None,
    account_address: str | None = None,
    book_label: str | None = None,
) -> dict:
    """Reconcile SQLite trade records with actual HyperLiquid positions.

    Compares open trades in SQLite against real exchange positions.
    Auto-closes "ghost" SQLite trades that do not exist on the exchange.

    account_address scopes the reconcile to ONE account (Approach C direction
    books / sub-accounts). The pass snapshots that account and considers ONLY
    the DB trades that route to it (trade.book -> book_address). This is the
    critical safety guard: a position living in another sub-account is never
    "absent" from this pass and can never be ghost-closed by it. account_address
    None = the master wallet, which (with books disabled) routes EVERY trade,
    preserving the pre-books single-account behavior exactly. book_label stamps
    adopted/recovered positions with the right book for this account.

    Returns:
        {
            "sqlite_open": int,
            "exchange_open": int,
            "discrepancies": [{"type": str, "details": str}, ...],
            "synced": bool,
        }
    """
    try:
        snapshot = _snapshot_exchange_state(
            testnet=testnet, open_orders=open_orders, account_address=account_address
        )
    except Exception as e:
        # Tag connectivity/read failures so the daemon can distinguish "can't see
        # the exchange" (self-healing, must NOT latch an operator-required halt)
        # from a real DB-vs-exchange divergence. See daemon._is_reconcile_fetch_unavailable.
        return {
            "error": f"Could not fetch exchange positions: {e}",
            "error_kind": "fetch_unavailable",
        }

    scope_address = _norm_addr(account_address)

    if scope_address is None and _live_netting_on():
        # NETTING-1: on a shared position a trade has no exchange position of its
        # own to be matched to, so the per-trade matcher below (ghost closes,
        # orphan adoption, per-trade stop repair) must not run. The engine checks
        # the net position per coin instead and never trades to correct it.
        from forven import live_netting

        try:
            return live_netting.reconcile(snapshot, testnet=testnet)
        except Exception as e:
            return {"error": f"Netting reconcile failed: {e}"}

    normalized_positions = list(snapshot.get("positions") or [])
    open_orders = list(snapshot.get("open_orders") or [])
    price_map = dict(snapshot.get("price_map") or {})

    adopted_positions: list[dict] = []
    adoption_messages: list[str] = []
    resolved_actions: list[dict] = []
    discrepancies = []
    # Expected-state observations (e.g. local paper trades absent from the
    # exchange by design). Kept OUT of `discrepancies`: every consumer treats
    # a non-empty discrepancy list as "recovery needed" and blocks new entries,
    # so an informational entry here would freeze paper trading forever.
    informational: list[dict] = []
    ghost_trades: list[dict] = []

    with get_db() as conn:
        db_trades = conn.execute("SELECT * FROM trades WHERE status = 'OPEN'").fetchall()
        db_trades = [dict(t) for t in db_trades]
        # SAFETY GUARD: only consider trades that route to THIS pass's account.
        # A trade in another sub-account is invisible here, so it can never be
        # mistaken for a ghost and auto-closed. With books disabled every trade
        # routes to None (master), so this is a no-op vs. the pre-books behavior.
        db_trades = [t for t in db_trades if _trade_routed_address(t) == scope_address]

        db_by_asset: dict[str, list[dict]] = {}
        for trade in db_trades:
            asset = str(trade.get("asset") or "").strip().upper()
            if not asset:
                continue
            db_by_asset.setdefault(asset, []).append(trade)

        hl_by_asset = {position["asset"]: position for position in normalized_positions}

        for asset, trades in db_by_asset.items():
            if asset not in hl_by_asset:
                for trade in trades:
                    if is_local_only_paper_trade(trade):
                        # Lead-1: local-only paper trade — never existed on the
                        # exchange by design, so its absence is NOT a ghost and
                        # NOT a discrepancy (it must never trigger recovery or
                        # block new entries). Do NOT force-close it at a testnet
                        # mid price (which fabricates PnL and poisons the
                        # paper-validation data the promotion gate consumes).
                        informational.append({
                            "type": "local_paper_trade_not_on_exchange",
                            "details": (
                                f"Local paper trade {trade.get('id')} ({asset}) absent from "
                                "exchange — skipped (local execution, not a ghost)."
                            ),
                        })
                        continue
                    ghost_trades.append(trade)

        # LIVE-EXCHANGE-RECONCILE-6: a user_state read can SUCCEED at the HTTP level yet
        # return an empty/partial assetPositions (valid JSON, no exception). That makes
        # every tracked live position look absent and would mass-ghost-close real
        # positions — fabricated PnL, stripped protective stops, abandoned positions.
        # Require N CONSECUTIVE empty-while-holding reads before mass-ghost-closing: a
        # single glitch is skipped (retry), while a genuine simultaneous flatten (sustained
        # empty) still reconciles. The streak persists in KV per routed account.
        _real_ghosts = [t for t in ghost_trades if not is_local_only_paper_trade(t)]
        _empty_streak_key = f"reconcile_empty_read_streak:{scope_address or 'master'}"
        if _real_ghosts and not normalized_positions:
            try:
                _empty_streak = int(kv_get(_empty_streak_key, 0) or 0) + 1
            except Exception:
                _empty_streak = 1
            try:
                _empty_confirm = max(int((_load_risk_settings() or {}).get("reconcile_empty_read_confirm_count", 2) or 2), 1)
            except Exception:
                _empty_confirm = 2
            if _empty_streak < _empty_confirm:
                kv_set_best_effort(_empty_streak_key, _empty_streak, timeout_seconds=_RISK_WRITE_TIMEOUT_SECONDS)
                log.error(
                    "Reconcile: exchange returned ZERO positions while %d open live trade(s) are "
                    "tracked on this account — SUSPICIOUS empty read (%d/%d). Skipping ghost-close "
                    "to avoid fabricated closes / stripped stops; will retry next pass.",
                    len(_real_ghosts), _empty_streak, _empty_confirm,
                )
                return {
                    "error": "exchange returned no positions while open trades exist (suspicious empty read)",
                    "error_kind": "fetch_unavailable",
                    "suspicious_empty_read_streak": _empty_streak,
                }
            log.warning(
                "Reconcile: %d consecutive empty reads (>= %d) while holding %d open trade(s) — "
                "treating as a genuine flatten and proceeding with ghost reconciliation.",
                _empty_streak, _empty_confirm, len(_real_ghosts),
            )
        # Non-suspicious read (positions present, or confirmed flatten): reset the streak.
        kv_set_best_effort(_empty_streak_key, 0, timeout_seconds=_RISK_WRITE_TIMEOUT_SECONDS)

        for asset, position in hl_by_asset.items():
            if asset in db_by_asset:
                local_trades = db_by_asset.get(asset, [])
                # Exclude Bot Factory PAPER trades (source='bot:{id}') only: a bot
                # paper position on an asset the live engine also holds must not be
                # matched against the exchange position or counted as a duplicate
                # live trade (that raises a false duplicate_sqlite_trades
                # discrepancy and halts new live entries). A live-armed bot's LIVE
                # rows mirror real exchange positions and MUST reconcile like any
                # strategy live trade. Paper-stage STRATEGY trades are NOT excluded
                # — the live reconcile legitimately repairs their protection here.
                local_trades = [
                    t for t in local_trades
                    if not (
                        str(t.get("source") or "").startswith("bot:")
                        and str(t.get("execution_type") or "").strip().lower() != "live"
                    )
                ]
                if len(local_trades) > 1:
                    duplicate_trade_ids = [
                        str(trade.get("id") or "").strip()
                        for trade in local_trades
                        if str(trade.get("id") or "").strip()
                    ]
                    discrepancies.append(
                        {
                            "type": "duplicate_sqlite_trades",
                            "details": (
                                f"Exchange position {position['direction']} {asset} size={position['size']} "
                                f"matches multiple SQLite trades: {', '.join(duplicate_trade_ids) or 'unknown'}"
                            ),
                        }
                    )
                matched_open_trade = _first_item(local_trades) if len(local_trades) == 1 else None
                if matched_open_trade:
                    finalized_action = _finalize_matched_open_trade(conn, matched_open_trade, position)
                    if finalized_action:
                        resolved_actions.append(finalized_action)
                        matched_open_trade = dict(matched_open_trade)
                        matched_open_trade["entry_price"] = finalized_action["entry_price"]
                        matched_open_trade["fill_entry_price"] = finalized_action["entry_price"]
                        matched_open_trade["size"] = finalized_action["filled_size"]
                _repair_kwargs = {"account_address": account_address} if account_address else {}
                protection, open_orders = _repair_position_protection(
                    position,
                    matched_trade=matched_open_trade,
                    open_orders=open_orders,
                    price_map=price_map,
                    testnet=testnet,
                    **_repair_kwargs,
                )
                if matched_open_trade and (
                    protection.get("placed_order_id")
                    or protection.get("placement_error")
                    or protection.get("stop_source")
                ):
                    _persist_trade_protection_metadata(
                        conn,
                        str(matched_open_trade.get("id") or ""),
                        protection,
                    )
                if protection.get("placed_order_id"):
                    resolved_action = {
                        "type": "protection_restored",
                        "asset": asset,
                        "action": "placed_stop",
                        "stop_order_id": protection.get("placed_order_id"),
                        "stop_price": protection.get("stop_price"),
                        "stop_source": protection.get("stop_source"),
                    }
                    if matched_open_trade:
                        resolved_action["trade_id"] = str(matched_open_trade.get("id") or "").strip() or None
                    resolved_actions.append(resolved_action)
                if not protection.get("fully_protected"):
                    discrepancy_type = "partial_protection" if protection.get("partially_protected") else "missing_protection"
                    discrepancies.append({
                        "type": discrepancy_type,
                        "details": (
                            f"Exchange position {position['direction']} {asset} size={position['size']} "
                            f"has {protection['status']} stop coverage "
                            f"(covered={protection['covered_size']}, orders={protection['order_count']})."
                        ),
                    })
                continue
            if adopt_missing_in_sqlite:
                candidate_rows = conn.execute(
                    """
                    SELECT *
                    FROM trades
                    WHERE UPPER(asset) = ?
                    ORDER BY COALESCE(NULLIF(closed_at, ''), NULLIF(opened_at, ''), NULLIF(created_at, '')) DESC
                    LIMIT 25
                    """,
                    (asset,),
                ).fetchall()
                candidate_trades = [dict(row) for row in candidate_rows]
                # Only match against trades that route to THIS account.
                candidate_trades = [
                    t for t in candidate_trades if _trade_routed_address(t) == scope_address
                ]
                matched_trade, match_reason = _match_exchange_position_to_trade(
                    position,
                    candidate_trades=candidate_trades,
                    open_orders=open_orders,
                )
                if match_reason and str(match_reason).startswith("ambiguous_"):
                    discrepancies.append({
                        "type": "ambiguous_recovery_match",
                        "details": (
                            f"Exchange has {position['direction']} {asset} size={position['size']} "
                            f"but recovery matching stayed ambiguous ({match_reason})."
                        ),
                    })
                    continue

                _repair_kwargs = {"account_address": account_address} if account_address else {}
                protection, open_orders = _repair_position_protection(
                    position,
                    matched_trade=matched_trade,
                    open_orders=open_orders,
                    price_map=price_map,
                    testnet=testnet,
                    **_repair_kwargs,
                )
                try:
                    adopted = _insert_recovered_trade(
                        conn,
                        position=position,
                        matched_trade=matched_trade,
                        match_reason=str(match_reason or "unmatched"),
                        recovery_batch_id=recovery_batch_id,
                        testnet=testnet,
                        protection=protection,
                        book_label=book_label,
                    )
                except sqlite3.IntegrityError as _dup_exc:
                    # M1's unique-open index rejected the adoption — an OPEN trade
                    # for this (strategy, asset, direction) already exists. Skip
                    # this position rather than rolling back the whole reconcile
                    # pass; the existing trade already tracks it.
                    log.warning("Recovery adoption skipped for %s (duplicate open trade): %s", asset, _dup_exc)
                    discrepancies.append({
                        "type": "duplicate_open_recovery_skipped",
                        "details": f"Exchange {position['direction']} {asset} already has an OPEN SQLite trade; adoption skipped.",
                    })
                    continue
                adopted_positions.append(adopted)
                restored_stop_order_id = _first_item(list(adopted.get("protection_order_ids") or []))
                if (
                    restored_stop_order_id
                    and adopted.get("protection_stop_source") != "existing_live_reduce_only_stop"
                ):
                    resolved_actions.append(
                        {
                            "type": "protection_restored",
                            "asset": asset,
                            "trade_id": adopted["trade_id"],
                            "action": "placed_stop",
                            "stop_order_id": restored_stop_order_id,
                            "stop_source": adopted.get("protection_stop_source"),
                            "stop_price": adopted.get("protection_stop_price"),
                        }
                    )
                if adopted.get("protection_status") != "protected":
                    discrepancy_type = (
                        "partial_protection"
                        if str(adopted.get("protection_status")) == "partial"
                        else "missing_protection"
                    )
                    discrepancies.append({
                        "type": discrepancy_type,
                        "details": (
                            f"Recovered exchange position {asset} into {adopted['trade_id']} "
                            f"but protection is {adopted.get('protection_status')}."
                        ),
                    })
                adoption_messages.append(
                    f"Recovered exchange position {asset} into trade {adopted['trade_id']}"
                    + (
                        f" (from {adopted['matched_trade_id']})"
                        if adopted.get("matched_trade_id")
                        else ""
                    )
                )
                db_by_asset.setdefault(asset, []).append({"id": adopted["trade_id"], "asset": asset})
                continue

            # Testnet execution harness: a scheduled end-to-end check owns a tiny
            # position on this asset for a bounded window (kv marker with TTL) — it is
            # EXPECTED, not an orphan. Suppressing here prevents the reconciler from
            # arming an emergency stop the harness doesn't track and from raising a
            # divergence over its own daily proof run. Honored on TESTNET only — a
            # mainnet reconcile never skips anything for the harness.
            if testnet:
                try:
                    from forven.testnet_harness import harness_position_expected
                    if harness_position_expected(asset):
                        log.info(
                            "RECONCILIATION (expected): testnet harness owns %s for its "
                            "lifecycle check — skipped",
                            asset,
                        )
                        continue
                except Exception:
                    log.debug("testnet-harness reconcile marker check failed", exc_info=True)

            # LIVE-EXCHANGE-RECONCILE-1: a real exchange position with no matching SQLite
            # trade that appears DURING a run (an open whose DB insert crashed, a
            # partial-fill survivor, a manual position) must NOT sit naked until the next
            # restart's adopt pass. Even when we do NOT adopt it here (periodic pass,
            # adopt_missing_in_sqlite False), place/repair an EMERGENCY protective stop so
            # an unmanaged orphan can't ride to liquidation. Tracking/adoption is still
            # surfaced as a discrepancy for operator review.
            _orphan_protection = None
            try:
                _orphan_repair_kwargs = {"account_address": account_address} if account_address else {}
                _orphan_protection, open_orders = _repair_position_protection(
                    position,
                    matched_trade=None,
                    open_orders=open_orders,
                    price_map=price_map,
                    testnet=testnet,
                    **_orphan_repair_kwargs,
                )
            except Exception as _orphan_prot_exc:
                log.error(
                    "Could not place emergency protective stop on orphan %s %s: %s",
                    position.get("direction"), asset, _orphan_prot_exc,
                )
            _orphan_placed = (_orphan_protection or {}).get("placed_order_id") if isinstance(_orphan_protection, dict) else None
            _orphan_prot_status = (_orphan_protection or {}).get("status") if isinstance(_orphan_protection, dict) else None
            if _orphan_placed:
                resolved_actions.append({
                    "type": "protection_restored",
                    "asset": asset,
                    "trade_id": None,
                    "action": "placed_emergency_stop_on_untracked_orphan",
                    "stop_order_id": _orphan_placed,
                    "stop_source": (_orphan_protection or {}).get("stop_source"),
                    "stop_price": (_orphan_protection or {}).get("stop_price"),
                })
            discrepancies.append({
                "type": "missing_in_sqlite",
                "details": (
                    f"Exchange has {position['direction']} {asset} size={position['size']} but no matching "
                    f"SQLite trade — emergency protective stop "
                    f"{'placed' if _orphan_placed else (_orphan_prot_status or 'attempted')} (not adopted)"
                ),
            })

    if ghost_trades:
        for trade in ghost_trades:
            tid = str(trade.get("id") or "").strip()
            asset_key = str((trade or {}).get("asset") or "").strip().upper()
            trade_signal_data = parse_trade_signal_data(trade.get("signal_data"))
            close_reason = (
                "pending_close_reconcile_confirmed"
                if bool(trade_signal_data.get("pending_close_reconcile"))
                else "reconcile_missing_on_exchange"
            )
            # H4: prefer the TRUE exit from the fill ledger over the reconcile-time
            # mid. The position is gone from the exchange, so a close fill exists;
            # recovering it records PnL from what actually happened, not from "now".
            recovered_exit = _recover_exit_from_fills(
                asset_key,
                trade,
                testnet=testnet,
                account_address=account_address,
            )
            if recovered_exit and recovered_exit.get("exit_price"):
                exit_price = recovered_exit["exit_price"]
                close_extra = {
                    "exit_recovered_from": "exchange_fill_ledger",
                    "exit_fee_usd": recovered_exit.get("fee_usd"),
                    "exit_closed_pnl_exchange": recovered_exit.get("closed_pnl"),
                    "exit_fill_count": recovered_exit.get("fill_count"),
                }
                if recovered_exit.get("order_id"):
                    close_extra["exit_exchange_order_id"] = str(recovered_exit["order_id"])
                elif recovered_exit.get("order_ids"):
                    close_extra["exit_exchange_order_ids"] = list(recovered_exit["order_ids"])
                closed = close_trade_record(
                    str(tid),
                    signal_exit_price=exit_price,
                    exit_price=exit_price,
                    fill_exit_price=exit_price,
                    close_reason=close_reason,
                    close_price_source="exchange_fill_ledger",
                    closed_at=recovered_exit.get("closed_at"),
                    extra_signal_data=close_extra,
                )
            else:
                exit_price = price_map.get(asset_key)
                closed = close_trade_record(
                    str(tid),
                    signal_exit_price=exit_price,
                    exit_price=exit_price,
                    close_reason=close_reason,
                    close_price_source="exchange_mids" if exit_price is not None else "missing_price",
                )
            if closed and closed.get("updated"):
                # H4: when we recovered the real closing fill, fold its ACTUAL
                # exit fee into net_pnl_pct/fees_pct rather than discarding it.
                # (Gross pnl uses the recovered exit price; this records the true
                # exit-leg cost so ghost-recovered closes carry net like every
                # other close instead of NULL.)
                if (
                    recovered_exit
                    and recovered_exit.get("fee_usd") is not None
                    and closed.get("pnl_pct") is not None
                ):
                    try:
                        _tr = dict(closed.get("trade") or {})
                        _entry = (
                            _coerce_positive_float(_tr.get("fill_entry_price"))
                            or _coerce_positive_float(_tr.get("entry_price"))
                            or _coerce_positive_float(_tr.get("signal_entry_price"))
                        )
                        _size = abs(_coerce_non_negative_float(_tr.get("size")) or 0.0)
                        _lev = _coerce_positive_float(_tr.get("leverage")) or 1.0
                        _margin = (_entry * _size / _lev) if (_entry and _lev) else 0.0
                        if _margin > 0:
                            _fees_pct = float(recovered_exit["fee_usd"]) / _margin
                            _net_pct = float(closed["pnl_pct"]) - _fees_pct
                            with get_db() as _conn_net:
                                _conn_net.execute(
                                    "UPDATE trades SET fees_pct = ?, net_pnl_pct = ? WHERE id = ?",
                                    (round(_fees_pct, 8), round(_net_pct, 8), str(tid)),
                                )
                    except Exception as _net_exc:
                        log.debug("Could not record recovered net PnL for %s: %s", tid, _net_exc)
                release(str(tid))
                cancelled_orders, open_orders = _cancel_reduce_only_orders_for_asset(
                    asset_key,
                    testnet=testnet,
                    open_orders=open_orders,
                    vault_address=account_address,
                )
                resolved_actions.append(
                    {
                        "type": "missing_on_exchange",
                        "trade_id": tid,
                        "asset": asset_key,
                        "action": "auto_closed",
                        "close_reason": close_reason,
                        "cancelled_reduce_only_orders": [item.get("oid") for item in cancelled_orders],
                    }
                )
            else:
                discrepancies.append({
                    "type": "missing_on_exchange",
                    "details": (
                        f"Trade {trade['id']} ({trade['direction']} {asset_key} size={trade['size']}) "
                        "exists in SQLite but NOT on exchange (Ghost Position)"
                    ),
                })
        if resolved_actions:
            log_activity(
                "warning",
                "risk",
                f"Auto-closed {len(resolved_actions)} ghost SQLite positions missing from exchange.",
                {"resolved_actions": resolved_actions},
            )

    for message in adoption_messages:
        log_activity("warning", "risk", message)

    # Log discrepancies
    if discrepancies:
        for d in discrepancies:
            log.warning("RECONCILIATION: [%s] %s", d["type"], d["details"])
    else:
        log.info("Position reconciliation OK: %d SQLite trades, %d exchange positions",
                 len(db_trades) + len(adopted_positions), len(normalized_positions))
    for d in informational:
        log.info("RECONCILIATION (expected): [%s] %s", d["type"], d["details"])

    synced = len(discrepancies) == 0 and not any(
        str(action.get("type") or "").strip() == "missing_on_exchange" for action in resolved_actions
    )

    return {
        "sqlite_open": len(db_trades) + len(adopted_positions),
        "exchange_open": len(normalized_positions),
        "discrepancies": discrepancies,
        "informational": informational,
        "adopted_positions": adopted_positions,
        "adopted_count": len(adopted_positions),
        "resolved_actions": resolved_actions,
        "synced": synced,
        "testnet": bool(testnet),
    }


def reconcile_all_books(
    testnet: bool = True,
    *,
    adopt_missing_in_sqlite: bool = False,
    recovery_batch_id: str | None = None,
    open_orders: list[dict] | None = None,
) -> dict:
    """Reconcile every active account (Approach C).

    With direction books disabled this is exactly one master-wallet pass (every
    trade routes to the master), preserving the pre-books behavior. With books
    enabled it runs one independent pass per configured book/sub-account, each
    scoped to that account's trades, plus a master pass for any leftover
    legacy/unrouted trades. Per-account scoping is the safety guard: a position
    in one sub-account is never seen as "missing" by another account's pass.

    Returns a merged summary across passes. Use THIS from startup recovery /
    operator reconcile when books may be enabled — never the single-account
    reconcile_exchange_positions directly, or sub-account positions go
    unreconciled.
    """
    from forven.exchange import books

    books_on = books.books_enabled()

    if not books_on:
        # Fast path when books are off AND no open trade is routed to a
        # sub-account: a single master pass, byte-identical to pre-books.
        try:
            with get_db() as conn:
                has_routed = conn.execute(
                    "SELECT 1 FROM trades WHERE status = 'OPEN' AND book IS NOT NULL AND book != '' LIMIT 1"
                ).fetchone()
        except Exception:
            has_routed = None
        if not has_routed:
            return reconcile_exchange_positions(
                testnet,
                adopt_missing_in_sqlite=adopt_missing_in_sqlite,
                recovery_batch_id=recovery_batch_id,
                open_orders=open_orders,
            )

    # Reconcile EVERY account that may hold a live position, keyed by normalized
    # address (None = master wallet). Sources: the configured book sub-accounts
    # (when books are enabled) AND any account referenced by an OPEN book-stamped
    # trade. Including the latter means disabling the toggle, or re-pointing an
    # address, never orphans a still-open sub-account position from reconciliation.
    # A master pass (None) always runs for legacy/unrouted trades.
    address_labels: dict[str | None, str | None] = {None: None}
    if books_on:
        for label, address in books.active_book_addresses():
            address_labels.setdefault(_norm_addr(address), label)
    try:
        with get_db() as conn:
            open_book_rows = conn.execute(
                "SELECT DISTINCT book FROM trades WHERE status = 'OPEN' AND book IS NOT NULL AND book != ''"
            ).fetchall()
        for row in open_book_rows:
            label = str(dict(row).get("book") or "").strip()
            if not label:
                continue
            address_labels.setdefault(_norm_addr(books.book_address(label)), label)
    except Exception:
        pass

    passes: list[dict] = []
    pass_labels: list[str | None] = []
    for address, label in address_labels.items():
        # Adoption on the master wallet only happens in the legacy (books-off)
        # single-account world; with books enabled the per-book passes own
        # adoption (the master pass just sweeps unrouted/legacy trades).
        pass_adopt = adopt_missing_in_sqlite if (address is not None or not books_on) else False
        passes.append(
            reconcile_exchange_positions(
                testnet,
                adopt_missing_in_sqlite=pass_adopt,
                recovery_batch_id=recovery_batch_id,
                account_address=address,
                book_label=label,
                open_orders=open_orders if address is None else None,
            )
        )
        pass_labels.append(label)

    errored = [p for p in passes if isinstance(p, dict) and p.get("error")]
    if errored and len(errored) == len(passes):
        return errored[0]

    # PARTIAL failure: some account passes succeeded, some couldn't be read. The
    # unread accounts contribute neither a discrepancy nor an 'error' to the merge
    # below, so a divergence living ONLY in an unreachable book would otherwise be
    # silently invisible (and the daemon would treat the result as fully clean).
    # Surface a 'degraded' marker + the unreachable book labels so the caller can
    # keep verify-on-read armed and avoid clearing a prior block. (Dormant while
    # books are disabled — only one master pass runs — but required before
    # enabling direction books alongside the softened reconcile halt.)
    unreachable_books = [
        (label or "master")
        for p, label in zip(passes, pass_labels)
        if isinstance(p, dict) and p.get("error")
    ]

    merged_discrepancies: list = []
    merged_informational: list = []
    merged_adopted: list = []
    merged_actions: list = []
    sqlite_open = 0
    exchange_open = 0
    synced = True
    for p in passes:
        if not isinstance(p, dict) or p.get("error"):
            synced = False
            continue
        merged_discrepancies.extend(p.get("discrepancies") or [])
        merged_informational.extend(p.get("informational") or [])
        merged_adopted.extend(p.get("adopted_positions") or [])
        merged_actions.extend(p.get("resolved_actions") or [])
        sqlite_open += int(p.get("sqlite_open") or 0)
        exchange_open += int(p.get("exchange_open") or 0)
        synced = synced and bool(p.get("synced"))

    # UNRESOLVABLE-ROUTE-1: an OPEN book-stamped trade whose route resolves to
    # _UNRESOLVABLE_ROUTE (a locked/unreadable settings read in _trade_routed_address)
    # is EXCLUDED from every pass above — its own book's and master's — by the scope
    # filter. That is correct (mis-scoping into master would ghost-close a real
    # sub-account position), but silent: if that account's position is liquidated or
    # closed while settings reads fail, the DB trade stays OPEN indefinitely and
    # nobody knows. Fail LOUD, not silent — re-check the OPEN book-stamped trades now
    # and surface any that are still unroutable, then try ONE fresh re-resolution +
    # catch-up pass in case the settings read has recovered.
    unresolved_ids: list[str] = []
    reresolved_addresses: set[str | None] = set()
    try:
        with get_db() as conn:
            open_booked = conn.execute(
                "SELECT * FROM trades WHERE status = 'OPEN' AND book IS NOT NULL AND book != ''"
            ).fetchall()
        for _row in open_booked:
            _trade = dict(_row)
            if _trade_routed_address(_trade) == _UNRESOLVABLE_ROUTE:
                _tid = str(_trade.get("id") or "").strip()
                if _tid:
                    unresolved_ids.append(_tid)
    except Exception:
        log.debug("Unresolvable-route re-check failed", exc_info=True)

    if unresolved_ids:
        log.error(
            "Reconcile: %d OPEN book-stamped trade(s) have an UNRESOLVABLE route "
            "(settings read failure) and were skipped by every pass — %s. A close/"
            "liquidation on those accounts would go unreconciled until the settings "
            "read recovers.",
            len(unresolved_ids), ", ".join(unresolved_ids),
        )
        log_activity(
            "error",
            "risk",
            (
                f"Reconcile could not route {len(unresolved_ids)} open trade(s) "
                f"({', '.join(unresolved_ids)}) — settings read failure left them "
                f"OUT of every reconcile pass. A close/liquidation on those accounts "
                f"is currently invisible; will retry route resolution."
            ),
            {"unresolvable_route_trade_ids": unresolved_ids},
        )

        # ONE fresh re-resolution: the settings read may have recovered since the
        # per-book passes ran. Collect the accounts these trades now route to and run
        # a scoped catch-up pass for each; a trade that resolves cleanly this time is
        # reconciled normally. A trade still unroutable stays flagged (surfaced above).
        try:
            with get_db() as conn:
                catchup_rows = conn.execute(
                    f"SELECT * FROM trades WHERE id IN ({','.join('?' for _ in unresolved_ids)})",
                    tuple(unresolved_ids),
                ).fetchall()
            for _row in catchup_rows:
                _addr = _trade_routed_address(dict(_row))
                if _addr != _UNRESOLVABLE_ROUTE:
                    reresolved_addresses.add(_addr)
        except Exception:
            log.debug("Unresolvable-route re-resolution failed", exc_info=True)

        catchup_passes: list[dict] = []
        for _addr in reresolved_addresses:
            _label = address_labels.get(_addr)
            catchup_passes.append(
                reconcile_exchange_positions(
                    testnet,
                    adopt_missing_in_sqlite=False,
                    recovery_batch_id=recovery_batch_id,
                    account_address=_addr,
                    book_label=_label,
                    open_orders=None,
                )
            )
        for _p in catchup_passes:
            if not isinstance(_p, dict) or _p.get("error"):
                synced = False
                continue
            merged_discrepancies.extend(_p.get("discrepancies") or [])
            merged_informational.extend(_p.get("informational") or [])
            merged_adopted.extend(_p.get("adopted_positions") or [])
            merged_actions.extend(_p.get("resolved_actions") or [])
            synced = synced and bool(_p.get("synced"))

    merged = {
        "sqlite_open": sqlite_open,
        "exchange_open": exchange_open,
        "discrepancies": merged_discrepancies,
        "informational": merged_informational,
        "adopted_positions": merged_adopted,
        "adopted_count": len(merged_adopted),
        "resolved_actions": merged_actions,
        "synced": synced,
        "testnet": bool(testnet),
        "per_book_passes": len(passes) + len(reresolved_addresses),
    }
    if unresolved_ids:
        merged["unresolvable_route_trade_ids"] = unresolved_ids
        merged["unresolvable_route_reresolved_count"] = len(reresolved_addresses)
    if unreachable_books:
        merged["degraded"] = True
        merged["unreachable_books"] = unreachable_books
        merged["error_kind"] = "fetch_unavailable"
    return merged


def rollback_recovery_batch(batch_id: str, *, apply_changes: bool = True) -> dict[str, object]:
    normalized_batch_id = str(batch_id or "").strip()
    if not normalized_batch_id:
        return {
            "ok": False,
            "rolled_back_count": 0,
            "rolled_back_trade_ids": [],
            "remaining_open_trades": 0,
            "error": "Recovery batch ID is required.",
        }

    rolled_back_rows: list[dict[str, object]] = []
    with _POSITION_LOCK:
        with get_db() as conn:
            open_recovered_rows = conn.execute(
                """
                SELECT *
                FROM trades
                WHERE status = 'OPEN' AND source = 'exchange_recovered'
                ORDER BY opened_at DESC, created_at DESC
                """
            ).fetchall()
            for row in open_recovered_rows:
                trade = dict(row)
                signal_data = parse_trade_signal_data(trade.get("signal_data"))
                row_batch_id = str(signal_data.get("recovery_batch_id") or "").strip()
                if row_batch_id != normalized_batch_id:
                    continue
                rolled_back_rows.append(
                    {
                        "trade_id": str(trade.get("id") or "").strip(),
                        "asset": str(trade.get("asset") or "").strip().upper(),
                        "direction": str(trade.get("direction") or "").strip().lower(),
                        "matched_trade_id": str(signal_data.get("recovered_from_trade_id") or "").strip() or None,
                    }
                )

            current_open_count = conn.execute(
                "SELECT COUNT(*) AS c FROM trades WHERE status = 'OPEN'"
            ).fetchone()["c"]
            if not rolled_back_rows:
                return {
                    "ok": False,
                    "rolled_back_count": 0,
                    "rolled_back_trade_ids": [],
                    "remaining_open_trades": current_open_count,
                    "error": f"No OPEN exchange_recovered trades found for recovery batch '{normalized_batch_id}'.",
                }

            if not apply_changes:
                return {
                    "ok": True,
                    "preview": True,
                    "recovery_batch_id": normalized_batch_id,
                    "rolled_back_count": len(rolled_back_rows),
                    "rolled_back_trade_ids": [str(item["trade_id"]) for item in rolled_back_rows],
                    "rolled_back_trades": rolled_back_rows,
                    "remaining_open_trades": current_open_count,
                }

            for item in rolled_back_rows:
                trade_id = str(item["trade_id"])
                conn.execute("DELETE FROM portfolio_positions WHERE trade_id = ?", (trade_id,))
                conn.execute("DELETE FROM trade_slippage_audit WHERE trade_id = ?", (trade_id,))
                conn.execute("DELETE FROM trades WHERE id = ?", (trade_id,))

            remaining_open_trades = _rebuild_portfolio_positions(conn)

    rolled_back_trade_ids = [str(item["trade_id"]) for item in rolled_back_rows]
    log_activity(
        "warning",
        "risk",
        f"Rolled back recovery batch {normalized_batch_id} ({len(rolled_back_trade_ids)} recovered trade(s)).",
        {
            "recovery_batch_id": normalized_batch_id,
            "rolled_back_trades": rolled_back_rows,
            "remaining_open_trades": remaining_open_trades,
        },
    )
    return {
        "ok": True,
        "recovery_batch_id": normalized_batch_id,
        "rolled_back_count": len(rolled_back_trade_ids),
        "rolled_back_trade_ids": rolled_back_trade_ids,
        "rolled_back_trades": rolled_back_rows,
        "remaining_open_trades": remaining_open_trades,
    }


# ---------------------------------------------------------------------------
# Kill-switch and daily loss enforcement
# ---------------------------------------------------------------------------

def _default_risk_state_payload() -> dict:
    return {
        "high_water_mark": 0.0,
        "kill_switch_active": False,
        "kill_switch_triggered_at": None,
        "daily_loss_halt": False,
        "daily_loss_halt_date": None,
    }


def _get_risk_state() -> dict:
    """Load persistent risk state from KV store."""
    default_state = _default_risk_state_payload()
    with _RISK_STATE_LOCK:
        state = kv_get(sim_kv_key("risk_state"), default_state)
        return dict(state) if isinstance(state, dict) else dict(default_state)


# Routine risk snapshot writes use a bounded best-effort timeout so the daemon's
# equity update never blocks on the 60s busy_timeout (which caused
# daemon.update_equity to exceed its 8s async timeout and leak the worker thread
# while still holding _RISK_STATE_LOCK). Safety-critical transitions
# (kill-switch / daily-halt FIRING) still use a blocking write so they can never
# be silently dropped.
_RISK_WRITE_TIMEOUT_SECONDS = 2.0

# PAPER-HALT-2: the kill-switch and daily-loss halt are REAL-CAPITAL protections.
# Only equity samples read from a real exchange basis may arm them. Paper/sim
# bases (the credential-less paper fallback, the simulation harness's mock
# exchange) track drawdown metrics for display but NEVER halt the system —
# paper strategies run in isolated $10k containers precisely so they can fail,
# and an aggregate paper drawdown says nothing about real capital at risk.
# (PAPER-HALT-1 decoupled the other direction: halts don't block paper opens.)
_REAL_CAPITAL_EQUITY_SOURCES = {"exchange", "books_aggregate", "books_only"}


def _is_real_capital_equity_source(source: str | None) -> bool:
    return str(source or "").strip().lower() in _REAL_CAPITAL_EQUITY_SOURCES


def _save_risk_state(state: dict, *, best_effort: bool = False):
    with _RISK_STATE_LOCK:
        if best_effort:
            kv_set_best_effort(
                sim_kv_key("risk_state"),
                dict(state or {}),
                timeout_seconds=_RISK_WRITE_TIMEOUT_SECONDS,
            )
        else:
            kv_set(sim_kv_key("risk_state"), dict(state or {}))


def _get_live_risk_state() -> dict:
    default_state = _default_risk_state_payload()
    with _RISK_STATE_LOCK:
        state = kv_get("risk_state", default_state)
        return dict(state) if isinstance(state, dict) else dict(default_state)


def update_equity(
    account_equity: float, source: str = "exchange", *,
    rebaseline: bool = False, degraded: bool = False,
) -> dict:
    """Update equity tracking. Call this every daemon tick.

    Updates the high-water mark, checks drawdown kill-switch,
    and checks daily loss limit. Returns the risk check result.

    Args:
        account_equity: Current account equity in USD.
        source: "exchange" for real exchange data, "paper" for paper-mode fallback.
        rebaseline: DRAIN-1. When the caller has already established that this
            (lower) equity reflects an INTENTIONAL operator drain of at-risk
            capital — not a trading loss — re-anchor the HWM / daily-start to it
            (same mechanism as a basis change) so the step-down cannot compute a
            phantom drawdown and trip the kill-switch. Never lifts an already-fired
            daily-loss halt. The caller (daemon's book-aware read) only sets this
            after a confirmed consecutive-clean-zero streak, so a genuine loss —
            which arrives as a lower-but-nonzero clean read — still flows through
            as drawdown.
        degraded: HALT-CONFIRM-2. True when the sample was built on substituted
            (cached) or failed per-wallet reads. A degraded tick still updates
            equity/HWM, but it can never advance a halt/kill-switch confirmation
            streak — a venue outage must not confirm its own phantom.

    Returns:
        {
            "equity": float,
            "high_water_mark": float,
            "drawdown_pct": float,
            "daily_pnl_pct": float,
            "kill_switch": bool,
            "daily_halt": bool,
            "action": str | None,  # "kill_switch" | "daily_halt" | None
        }
    """
    with _RISK_STATE_LOCK:
        return _update_equity_locked(
            account_equity, source, rebaseline=rebaseline, degraded=degraded
        )


# M9-BOOKS-1: the books-mode open path may only compare SAME-BASIS equity to
# the aggregate daily baseline — and it must be fresh. A stale, missing, or
# wrong-basis reading means the daily rule CANNOT be verified, and the caller
# refuses the open outright (fail closed, the same policy as the margin
# check) rather than silently standing down.
_M9_BOOKS_EQUITY_SOURCES = {"books_only", "books_aggregate"}
_M9_BOOKS_EQUITY_MAX_AGE_SECONDS = 300.0


def _validated_books_equity() -> float | None:
    """The last equity sample ACCEPTED by update_equity, provided it is
    books-basis (``books_only``/``books_aggregate``) and no older than
    ``_M9_BOOKS_EQUITY_MAX_AGE_SECONDS``.

    The M9 open-path recompute uses this in books mode: the routed-account
    read fetched for the margin check cannot be compared to the aggregate
    daily baseline (false-halt hazard, see the can_open gate comment), but
    the daemon-written aggregate can — and an ACCEPTED breaching tick moves
    it before the 3-tick latch confirms, so opens are refused from the first
    accepted breaching read. Returns None when the reading is absent,
    non-positive, wrong-basis, unstamped, or stale — the books-mode caller
    treats None as \"cannot verify the daily rule\" and REFUSES the open."""
    try:
        with _RISK_STATE_LOCK:
            state = _get_risk_state()
            src = str(state.get("equity_source") or "").strip().lower()
            eq = float(state.get("last_equity") or 0.0)
            stamp = state.get("updated_at")
        if eq <= 0 or src not in _M9_BOOKS_EQUITY_SOURCES or not stamp:
            return None
        age = (get_now() - datetime.fromisoformat(str(stamp))).total_seconds()
        if age > _M9_BOOKS_EQUITY_MAX_AGE_SECONDS:
            return None
        return eq
    except Exception:  # noqa: BLE001 — unreadable state = cannot verify; the books caller fails closed on None
        return None


def _recompute_daily_halt_from_equity(account_equity: float) -> bool:
    """M9: fire (or report) the daily-loss halt from live equity on the OPEN path.

    The halt flag is otherwise written ONLY by the tick-driven update_equity, so
    an open can slip through between ticks. This recomputes daily PnL from the
    equity already fetched for the margin check and fires the halt at open time.
    Returns True if a halt is in effect (already today, or newly fired). Seeds the
    daily start-equity when absent (=> pnl 0, never a false halt) and clears a
    stale prior-day halt. Uses the canonical BLOCKING persist on the fire
    transition so the halt can't be silently dropped.
    """
    try:
        acct = float(account_equity)
    except (TypeError, ValueError):
        return False
    if acct <= 0:
        return False
    with _RISK_STATE_LOCK:
        daily_loss_limit = float(_get_risk_limits()["daily_loss_limit"])
        today = get_today().isoformat()
        state = _get_risk_state()
        if state.get("daily_loss_halt_date") != today:
            # Day rollover — clear a prior day's halt before re-evaluating.
            if state.get("daily_loss_halt"):
                state["daily_loss_halt"] = False
                state["daily_loss_halt_date"] = None
                _save_risk_state(state, best_effort=True)
        elif state.get("daily_loss_halt"):
            return True  # already halted today

        daily_state = kv_get(sim_kv_key("daily_risk"))
        if (
            not isinstance(daily_state, dict)
            or daily_state.get("date") != today
            or "start_equity" not in daily_state
        ):
            # No baseline yet — seed to current equity (pnl 0 => no false halt).
            kv_set_best_effort(
                sim_kv_key("daily_risk"),
                {"date": today, "start_equity": acct},
                timeout_seconds=_RISK_WRITE_TIMEOUT_SECONDS,
            )
            return False

        try:
            start_eq = float(daily_state.get("start_equity") or 0)
        except (TypeError, ValueError):
            return False
        if start_eq <= 0:
            return False
        daily_pnl_pct = (acct - start_eq) / start_eq
        if daily_pnl_pct <= -daily_loss_limit:
            # HALT-CONFIRM-1: refuse THIS open (True return) but do NOT latch the
            # all-day halt from a single read — a plausible-but-wrong equity
            # sample at open time is the same phantom class as the 2026-07-14
            # tick-path halt. The daemon's update_equity latches authoritatively
            # after _HALT_CONFIRM_TICKS consecutive breaching ticks; until then
            # every open re-derives this check and stays refused while the
            # breach persists. Log once per day so refusals stay visible without
            # per-attempt spam.
            if state.get("daily_open_breach_logged_date") != today:
                state["daily_open_breach_logged_date"] = today
                _save_risk_state(state, best_effort=True)
                log_activity(
                    "warning",
                    "risk",
                    (
                        f"Daily loss limit reached at open ({daily_pnl_pct:.1%} <= "
                        f"-{daily_loss_limit:.1%}); refusing new positions (halt latches "
                        f"after {_HALT_CONFIRM_TICKS} confirming equity ticks)."
                    ),
                )
            return True
    return False


# Equity-sample sanity guard. A physically-impossible equity reading (a bad
# books-aggregate computation once produced ~4.3e23) must never become the
# high-water mark: the next good tick then computes a ~100% drawdown against the
# garbage peak and latches a permanent FALSE kill-switch (all trading halted on a
# phantom loss). We reject such samples up front and self-heal a corrupted stored
# HWM on the next good tick.
# HALT-CONFIRM-1: consecutive breaching equity ticks required before the
# kill-switch / daily-loss halt LATCHES (mirrors the drain detector's 3-clean
# confirmation). Open-time protection is not gated: M9 refuses new opens from
# the first breaching read.
_HALT_CONFIRM_TICKS = 3
# HALT-CONFIRM-2: confirmations must also be INDEPENDENT. The 2026-07-28 false
# daily halt was "confirmed" 3-for-3 in 8 seconds — three samples of the same
# poisoned number inside one 429 storm. A breach tick only counts when it is at
# least this far from the previously counted one AND from a non-degraded read.
_HALT_CONFIRM_MIN_SPACING_SECONDS = 20.0


def _count_breach_tick(state: dict, streak_key: str, last_at_key: str, degraded: bool) -> int | None:
    """HALT-CONFIRM-2: advance a halt confirmation streak only for an
    INDEPENDENT breach tick. Returns the new streak, or None when this tick
    must not count: a DEGRADED read (substituted/failed wallet legs) can never
    confirm its own phantom, and two ticks inside the spacing window are one
    observation, not two. A non-counting tick leaves the streak intact — the
    breach may be real, and later independent ticks finish the confirmation —
    while the M9 open-path check blocks NEW opens from the first breaching
    read regardless.
    """
    if degraded:
        return None
    now_dt = get_now()
    prev_iso = state.get(last_at_key)
    if prev_iso:
        try:
            prev_dt = datetime.fromisoformat(str(prev_iso))
            if (now_dt - prev_dt).total_seconds() < _HALT_CONFIRM_MIN_SPACING_SECONDS:
                return None
        except (ValueError, TypeError):
            pass  # unparseable stamp: count the tick rather than wedge the halt
    state[last_at_key] = now_dt.isoformat()
    streak = int(state.get(streak_key) or 0) + 1
    state[streak_key] = streak
    return streak

_MAX_PLAUSIBLE_EQUITY = 1e12  # $1T — no real or testnet account reaches this
_EQUITY_JUMP_REJECT_MULT = 100.0  # a single-tick 100x jump from the last good equity is suspect
# EQ-BASIS-3: after this many consecutive rejects, ALERT the operator instead of
# accepting. The old behavior self-healed — it accepted the suspect value as "a
# real deposit" on the next tick, which is exactly how a persistent garbage read
# latched a $516B high-water mark (the poison outlasted the guard). A genuine
# >100x deposit is now confirmed explicitly via the equity re-baseline action.
_EQUITY_JUMP_ALERT_AFTER_REJECTS = 5
# KS-CACHE-LOG: log (do NOT reject) any accepted single-tick move >= this mult or
# <= its reciprocal. The 2026-06-29 false kill-switch was a ~28x inflated read that
# latched a corrupt HWM while staying under the 100x hard-reject ceiling; this
# leaves a durable trail at the moment such an inflation enters the risk state.
_EQUITY_NOTABLE_MOVE_MULT = 2.0

# EQ-DROP-1: reject a single-tick equity DROP that open exposure cannot explain.
# The allowance is deliberately generous — every open live position's FULL
# notional (a total wipe), doubled, plus a flat buffer for fees/funding — so any
# real trading loss passes and only physically-impossible drops are rejected
# (the 2026-07-28 false halt: a $482 "loss" while total open notional was ~$16,
# because a 429 storm served one book's perp margin without its spot leg).
# Fail-closed like the jump guard: persistent rejects alert the operator, and a
# genuine WITHDRAWAL is confirmed via the Re-baseline action, same as a deposit.
# Drops under the min fraction are never second-guessed — they are inside normal
# trading variance and the daily-loss rule exists to judge them.
_EQUITY_DROP_EXPOSURE_MULT = 2.0
_EQUITY_DROP_BUFFER_USD = 25.0
_EQUITY_DROP_MIN_FRACTION = 0.10
# EQ-DROP-2: the bound must also count live trades CLOSED since the last
# ACCEPTED equity sample. In a real crash the explaining positions are stopped
# out or liquidated FIRST, so by the time a delayed/429-storm read recovers,
# the loss's positions are no longer `status='OPEN'` — an open-only bound then
# rejects the genuine drop as a phantom and the daily halt / kill-switch can
# never latch (fail-closed forever, the exact inverse of the 2026-07-28
# incident this guard was built for). The cutoff is CAUSAL — the anchor's own
# timestamp — because a close that predates the anchor is already reflected IN
# the anchor and cannot explain a later delta; a wall-clock window let normal
# turnover launder a phantom (cross-review blocker on fbf45285). The wall-clock
# constant survives only as the fallback when no anchor stamp exists.
_EQUITY_DROP_RECENT_CLOSE_WINDOW_MINUTES = 30.0


def _open_live_notional_usd(anchor_at: str | None = None) -> float | None:
    """Total |notional| of OPEN live trades plus live trades CLOSED after
    ``anchor_at`` (the last ACCEPTED equity sample's ``updated_at`` stamp), or
    None when unreadable.

    EQ-DROP-1's plausibility bound. Closes after the anchor count because a
    crash's positions close BEFORE a storm-delayed equity read arrives
    (EQ-DROP-2); closes BEFORE the anchor are excluded — their PnL is already
    in the anchor, so counting them would let ordinary recent turnover explain
    (and accept) a partial-wallet phantom. A phantom read has no post-anchor
    closes, so the 2026-07-28 rejection behavior is unchanged. Without a
    usable anchor stamp the cutoff falls back to a
    ``_EQUITY_DROP_RECENT_CLOSE_WINDOW_MINUTES`` wall-clock window. On None
    the drop guard stands down (an unreadable trades table must not suppress
    a genuine halt)."""
    try:
        cutoff = str(anchor_at or "").strip()
        if not cutoff:
            cutoff = (
                get_now() - timedelta(minutes=_EQUITY_DROP_RECENT_CLOSE_WINDOW_MINUTES)
            ).isoformat()
        with get_db() as conn:
            rows = conn.execute(
                "SELECT entry_price, fill_entry_price, size FROM trades "
                "WHERE LOWER(COALESCE(execution_type, 'live')) = 'live' "
                "AND (status = 'OPEN' OR (status = 'CLOSED' AND closed_at IS NOT NULL "
                "AND julianday(closed_at) >= julianday(?)))",
                (cutoff,),
            ).fetchall()
        total = 0.0
        for r in rows:
            row = dict(r)
            entry = _coerce_non_negative_float(row.get("fill_entry_price")) or _coerce_non_negative_float(row.get("entry_price"))
            size = _coerce_non_negative_float(row.get("size"))
            if entry and size:
                total += entry * size
        return total
    except Exception as exc:  # noqa: BLE001 — guard degrades open, never blocks the tick
        log.warning("EQ-DROP-1: open-live-notional read failed (%s) — drop guard stands down", exc)
        return None


def _validate_equity_sample(
    account_equity: object, state: dict, *,
    source: str | None = None, rebaseline: bool = False,
) -> tuple[bool, str]:
    """Return ``(ok, reason)`` for an incoming equity sample.

    Rejects non-numeric / NaN / non-positive / above the absolute plausibility
    ceiling, a single-tick jump > ``_EQUITY_JUMP_REJECT_MULT`` x the last good
    equity, and (EQ-DROP-1) a single-tick DROP larger than open live exposure
    can explain. Both relative checks FAIL CLOSED (EQ-BASIS-3): they keep
    rejecting for as long as the suspect value persists, and once the streak
    passes ``_EQUITY_JUMP_ALERT_AFTER_REJECTS`` they alert the operator to
    confirm a genuine deposit/withdrawal via the equity re-baseline action —
    never silently accepting on their own.

    The drop guard stands down for a DRAIN re-baseline tick and across an
    equity-basis change (``source`` differs from the state's recorded source) —
    both are legitimate step-downs handled by their own re-anchor paths.
    """
    try:
        eq = float(account_equity)
    except (TypeError, ValueError):
        return False, "non-numeric equity"
    if eq != eq:  # NaN (no `math` import in this module)
        return False, "NaN equity"
    if eq <= 0:
        return False, "non-positive equity"
    if eq > _MAX_PLAUSIBLE_EQUITY:
        return False, f"equity ${eq:,.0f} exceeds the ${_MAX_PLAUSIBLE_EQUITY:,.0f} plausibility ceiling"
    try:
        last = float(state.get("last_equity") or 0.0)
    except (TypeError, ValueError):
        last = 0.0
    if last > 0 and eq > last * _EQUITY_JUMP_REJECT_MULT:
        streak = int(state.get("equity_reject_streak", 0) or 0) + 1
        state["equity_reject_streak"] = streak
        if streak >= _EQUITY_JUMP_ALERT_AFTER_REJECTS:
            # Re-alerts at most hourly while the anomaly persists (policy cooldown).
            _notify_equity_anomaly(eq, last, streak)
        return False, (
            f"equity ${eq:,.2f} is {eq / last:.0f}x the last good ${last:,.2f} "
            f"(suspect; rejected {streak} tick(s) — confirm a genuine deposit via "
            "the equity re-baseline action)"
        )

    # EQ-DROP-1: a drop no open position could have produced is a broken read,
    # not a loss. REAL-CAPITAL, same-basis, non-rebaseline samples only — a
    # paper session's equity swings on paper positions, which the live-notional
    # bound knows nothing about (and paper never halts anyway, PAPER-HALT-2).
    if (
        last > 0
        and eq < last
        and not rebaseline
        and source is not None
        and _is_real_capital_equity_source(source)
        and source == state.get("equity_source")
    ):
        drop = last - eq
        if drop >= last * _EQUITY_DROP_MIN_FRACTION:
            # `updated_at` is written on every ACCEPTED tick alongside
            # last_equity — it is the anchor's own timestamp (EQ-DROP-2).
            notional = _open_live_notional_usd(anchor_at=state.get("updated_at"))
            if notional is not None:
                allowance = notional * _EQUITY_DROP_EXPOSURE_MULT + _EQUITY_DROP_BUFFER_USD
                if drop > allowance:
                    streak = int(state.get("equity_reject_streak", 0) or 0) + 1
                    state["equity_reject_streak"] = streak
                    if streak >= _EQUITY_JUMP_ALERT_AFTER_REJECTS:
                        _notify_equity_drop_anomaly(eq, last, drop, allowance, streak)
                    return False, (
                        f"equity dropped ${drop:,.2f} (${last:,.2f} -> ${eq:,.2f}) but open live "
                        f"exposure can explain at most ${allowance:,.2f} — suspect partial read; "
                        f"rejected {streak} tick(s). A genuine withdrawal is confirmed via the "
                        "equity re-baseline action"
                    )

    state["equity_reject_streak"] = 0
    return True, "ok"


def _notify_equity_drop_anomaly(eq: float, last: float, drop: float, allowance: float, streak: int) -> None:
    """EQ-DROP-1 counterpart of the jump alert: a persistent implausible DROP is
    either a broken venue read or a real withdrawal — the operator decides."""
    summary = (
        f"Live equity source keeps reporting ${eq:,.2f} — a ${drop:,.2f} drop from the last good "
        f"${last:,.2f}, but live exposure (open + recently closed) can explain at most "
        f"${allowance:,.2f} ({streak} consecutive ticks). Samples are being REJECTED (fail closed); "
        "risk anchors are frozen at the last good reading. If funds were genuinely withdrawn, "
        "confirm it with Re-baseline on the Risk page. CAUTION: if this could be a REAL trading "
        "loss (positions recently stopped out or liquidated), verify fills on the venue FIRST — "
        "Re-baseline resets the daily-loss baseline to the current value, which erases the day's "
        "loss from the daily rule."
    )
    log.error("EQUITY DROP ANOMALY: %s", summary)
    try:
        log_activity("error", "risk", f"Equity drop anomaly: {summary}")
    except Exception:
        pass
    try:
        from forven.notifications import emit_notification
        emit_notification(
            "equity_anomaly",
            severity="warn",
            source="risk",
            title="Live equity source anomaly (implausible drop)",
            summary=summary,
            body=summary,
            dedupe_key="equity_anomaly:drop",
        )
    except Exception as exc:
        log.debug("Could not emit equity_anomaly notification: %s", exc)


def _notify_equity_anomaly(eq: float, last: float, streak: int) -> None:
    """A persistently-implausible equity source is either poisoned data or a real
    large deposit — either way the operator must decide, loudly."""
    summary = (
        f"Live equity source keeps reporting ${eq:,.2f} — {eq / last:.0f}x the last good "
        f"${last:,.2f} ({streak} consecutive ticks). Samples are being REJECTED (fail closed); "
        "risk anchors are frozen at the last good reading. If this is a genuine "
        "deposit/transfer, confirm it with Re-baseline on the Risk page."
    )
    log.error("EQUITY ANOMALY: %s", summary)
    try:
        log_activity("error", "risk", f"Equity anomaly: {summary}")
    except Exception:
        pass
    try:
        from forven.notifications import emit_notification
        emit_notification(
            "equity_anomaly",
            severity="warn",
            source="risk",
            title="Live equity source anomaly",
            summary=summary,
            body=summary,
            dedupe_key="equity_anomaly:jump",
        )
    except Exception as exc:
        log.debug("Could not emit equity_anomaly notification: %s", exc)


def _rejected_equity_result(state: dict, reason: str) -> dict:
    """Risk-check result for a rejected sample: report the last GOOD state and take
    no new action (never a fresh kill-switch/halt fire off garbage)."""
    return {
        "equity": state.get("last_equity"),
        "high_water_mark": state.get("high_water_mark", 0.0),
        "drawdown_pct": state.get("drawdown_pct", 0.0),
        "daily_pnl_pct": 0.0,
        "kill_switch": bool(state.get("kill_switch_active", False)),
        "daily_halt": bool(state.get("daily_loss_halt", False)),
        "action": None,
        "rejected": True,
        "reject_reason": reason,
    }


def _advance_high_water_mark(
    state: dict, hwm: float, account_equity: float, *, source: str, degraded: bool,
) -> float:
    """HWM-CONFIRM-1: raise the real-capital high-water mark only on a CONFIRMED rise.

    Drops already need several independent ticks before they can latch a halt,
    but a rise used to latch the HWM from a single sample. On 2026-09-15 and
    2026-09-27 one-tick reads that straddled a position close counted the
    released isolated margin twice (perp accountValue still held it while free
    spot already did), latching HWMs ~$25 above any equity the exchange ever
    showed; the 2026-10-12 kill-switch then measured 5.0% against a peak that
    never existed (~3.9% against the real one).

    A rise is held as a pending candidate and committed once a later
    non-degraded tick, at least ``_HALT_CONFIRM_MIN_SPACING_SECONDS`` after the
    first, still reads above the HWM. The committed level is the LOWEST reading
    seen while pending, i.e. the level every confirming read supports. Any read
    at or below the HWM discards the candidate. Degraded reads neither start nor
    confirm a rise. Paper/sim bases and the first-ever sample keep the old
    immediate behavior — they arm no real-capital halt.
    """
    if account_equity <= hwm:
        state.pop("hwm_pending", None)
        state.pop("hwm_pending_at", None)
        return hwm
    if hwm <= 0 or not _is_real_capital_equity_source(source):
        state.pop("hwm_pending", None)
        state.pop("hwm_pending_at", None)
        state["high_water_mark"] = account_equity
        return account_equity
    if degraded:
        return hwm

    now_dt = get_now()
    pending = state.get("hwm_pending")
    pending_at = None
    try:
        pending = float(pending) if pending is not None else None
        pending_at = datetime.fromisoformat(str(state.get("hwm_pending_at")))
    except (TypeError, ValueError):
        pending = None
    if pending is None or pending_at is None or pending <= hwm:
        state["hwm_pending"] = float(account_equity)
        state["hwm_pending_at"] = now_dt.isoformat()
        return hwm

    supported = min(pending, float(account_equity))
    if (now_dt - pending_at).total_seconds() < _HALT_CONFIRM_MIN_SPACING_SECONDS:
        state["hwm_pending"] = supported
        return hwm

    state["high_water_mark"] = supported
    state.pop("hwm_pending", None)
    state.pop("hwm_pending_at", None)
    if account_equity > supported:
        state["hwm_pending"] = float(account_equity)
        state["hwm_pending_at"] = now_dt.isoformat()
    return supported


def _persist_equity_sample(state: dict, daily: dict, *, durable: bool) -> bool:
    """Commit both views together. Never defer a stale snapshot to a later tick."""
    items = {sim_kv_key("risk_state"): state, sim_kv_key("daily_risk"): daily}
    if durable:
        kv_set_many(items)
        return True
    return kv_set_many_best_effort(items, timeout_seconds=2 * _RISK_WRITE_TIMEOUT_SECONDS)


def _update_equity_locked(
    account_equity: float, source: str, *,
    rebaseline: bool = False, degraded: bool = False,
) -> dict:
    state = _get_risk_state()
    reset_daily = False
    prev_last_equity = float(state.get("last_equity") or 0.0)  # KS-CACHE-LOG: detect sharp accepted moves

    # Sanity guard: never let an implausible equity reading mutate the risk state
    # (high-water mark / kill-switch). A garbage sample is ignored and the next
    # good tick proceeds normally; the reject-streak counter is persisted so the
    # relative-jump guard can self-heal a sustained real change.
    ok, reason = _validate_equity_sample(
        account_equity, state, source=source, rebaseline=rebaseline
    )
    if not ok:
        log.error(
            "Ignoring implausible equity sample (source=%s): %s — risk state unchanged.",
            source, reason,
        )
        log_activity(
            "warning", "risk",
            f"Ignored an implausible equity reading: {reason}. Kill-switch and high-water mark unchanged.",
        )
        _save_risk_state(state, best_effort=True)
        return _rejected_equity_result(state, reason)

    limits = _get_risk_limits()
    max_drawdown = float(limits["max_drawdown"])
    daily_loss_limit = float(limits["daily_loss_limit"])
    today = get_today().isoformat()

    if state.get("daily_loss_halt_date") != today:
        state["daily_loss_halt"] = False
        state["daily_loss_halt_date"] = None

    prev_source = state.get("equity_source", "paper")

    # DAEMON-EQUITY-FEED-RISK-STATE-1: in a LIVE session, a transient PAPER-source
    # fallback (exchange briefly unreachable, daemon falls back to a paper equity)
    # must NOT mutate the live risk state. Otherwise the subsequent paper->live
    # "recovery" transition below re-baselines the HWM and CLEARS an already-fired
    # daily-loss halt — silently lifting a halt the operator believes is in force.
    # Ignore the sample entirely when the execution MODE is live but the sample is
    # paper-sourced (a genuine paper-mode session keeps processing paper samples).
    try:
        from forven.config import get_execution_mode as _get_execution_mode
        _exec_mode = str(_get_execution_mode() or "paper").strip().lower()
    except Exception:
        _exec_mode = "paper"
    if (
        not _is_real_capital_equity_source(source)
        and _is_real_capital_equity_source(prev_source)
        and _exec_mode != "paper"
    ):
        log.warning(
            "Ignoring transient paper-source equity sample during a live session "
            "(would flap the source basis and re-baseline/clear the kill-switch); risk state unchanged."
        )
        log_activity(
            "warning", "risk",
            "Ignored a transient paper-source equity reading during a live session; "
            "kill-switch / daily-halt / high-water mark unchanged.",
        )
        _save_risk_state(state, best_effort=True)
        return _rejected_equity_result(state, "transient paper sample in live session")

    state["equity_source"] = source
    original_hwm = hwm = state.get("high_water_mark", 0.0)

    # Re-baseline the HWM (and the daily-loss denominator) on ANY change of the real
    # equity-source BASIS:
    #   * PNL-1: paper -> non-paper (live just connected) — a hardcoded == "exchange"
    #     check missed the "books_aggregate" source, leaving the ~$10k paper HWM
    #     against ~$675 live equity and arming a false kill-switch.
    #   * RISK-STATE-2: live <-> live basis change (e.g. books_aggregate <-> exchange
    #     when books are toggled) sums a DIFFERENT set of accounts, so a stale HWM
    #     from the other basis computes a phantom ~100% drawdown that force-flattens
    #     live positions. Re-baseline the denominator.
    # The daily-loss HALT is cleared ONLY on the initial paper->live connect; a
    # live<->live basis flip must NOT lift an already-fired halt (RISK-STATE-1).
    _initial_live_connect = (
        not _is_real_capital_equity_source(prev_source)
        and _is_real_capital_equity_source(source)
    )
    _live_basis_changed = (
        source != prev_source
        and _is_real_capital_equity_source(source)
        and _is_real_capital_equity_source(prev_source)
    )
    if (_initial_live_connect or _live_basis_changed) and hwm > 0:
        log.info(
            "Equity source basis changed: %s -> %s. Re-baselining HWM ($%.2f -> $%.2f) and daily tracking%s.",
            prev_source, source, hwm, account_equity,
            " (initial live connect — clearing any paper halt)" if _initial_live_connect else " (halt preserved)",
        )
        log_activity("info", "risk", (
            f"Equity source changed {prev_source} -> {source}. "
            f"HWM re-baselined: ${hwm:,.2f} -> ${account_equity:,.2f}."
        ))
        hwm = account_equity
        state["high_water_mark"] = hwm
        if _initial_live_connect:
            state["daily_loss_halt"] = False
            state["daily_loss_halt_date"] = None
        reset_daily = True

    # DRAIN-1: an INTENTIONAL operator drain/defund of a real-capital wallet is a
    # step-down in at-risk capital, NOT a trading loss. Without this, the accepted
    # lower equity computes a large drawdown against the pre-drain HWM and trips a
    # false kill-switch (either immediately or when the substitution cache clears at
    # restart). Re-anchor the HWM / daily-start to the drained equity — same as a
    # basis change — but NEVER lift an already-fired daily-loss halt (RISK-STATE-1).
    # Only honored for real-capital bases: a paper/sim "drain" has no live meaning.
    # The caller gates this behind a confirmed consecutive-clean-zero streak, so a
    # genuine loss (a lower-but-nonzero clean read) never sets rebaseline and still
    # flows through the drawdown math below.
    if rebaseline and _is_real_capital_equity_source(source) and hwm > 0 and account_equity < hwm:
        log.warning(
            "Equity re-baselined for an ACCEPTED wallet DRAIN (source=%s): HWM $%.2f -> $%.2f, "
            "daily start reset (operator defund, not a drawdown).",
            source, hwm, account_equity,
        )
        log_activity("warning", "risk", (
            f"Re-baselined equity for an accepted wallet drain ({source}): "
            f"HWM ${hwm:,.2f} -> ${account_equity:,.2f}, daily start reset. "
            "Kill-switch / daily-halt unchanged; a drain is not a drawdown."
        ))
        hwm = account_equity
        state["high_water_mark"] = hwm
        reset_daily = True

    # Self-heal a corrupted high-water mark: an implausible HWM latched by a bad
    # sample (e.g. before this guard existed, or from any other writer) would
    # compute a ~100% drawdown against every good equity and arm a permanent false
    # kill-switch. Re-baseline it to the current (validated) equity instead.
    if hwm > _MAX_PLAUSIBLE_EQUITY:
        log.error(
            "Corrupted high-water mark $%.3e detected — re-baselining to current equity $%.2f.",
            hwm, account_equity,
        )
        log_activity(
            "warning", "risk",
            f"Re-baselined a corrupted high-water mark (${hwm:.3e}) to ${account_equity:,.2f}.",
        )
        hwm = account_equity
        state["high_water_mark"] = hwm

    hwm = _advance_high_water_mark(state, hwm, account_equity, source=source, degraded=degraded)

    drawdown_pct = max(0.0, (hwm - account_equity) / hwm) if hwm > 0 else 0.0
    state["drawdown_pct"] = round(drawdown_pct, 6)
    state["last_equity"] = float(account_equity)
    state["updated_at"] = get_now().isoformat()

    # KS-CACHE-LOG: durable trail when an accepted sample moves equity sharply in
    # one tick. This only LOGS (does not reject), so an inflation that stays under
    # the hard-reject ceiling (the 2026-06-29 ~28x books_aggregate read) is still
    # visible in api.log at the moment it latches the HWM / arms a drawdown.
    if prev_last_equity > 0 and account_equity > 0:
        move = account_equity / prev_last_equity
        if move >= _EQUITY_NOTABLE_MOVE_MULT or move <= 1.0 / _EQUITY_NOTABLE_MOVE_MULT:
            log.warning(
                "equity sample %.2fx last good in one tick (source=%s): $%.2f -> $%.2f; "
                "HWM=$%.2f drawdown=%.1f%%",
                move, source, prev_last_equity, account_equity, hwm, drawdown_pct * 100,
            )

    daily_state = kv_get(sim_kv_key("daily_risk"))
    if (
        reset_daily
        or not isinstance(daily_state, dict)
        or daily_state.get("date") != today
        or "start_equity" not in daily_state
    ):
        daily_state = {"date": today, "start_equity": account_equity}
        reset_daily = True

    start_eq = float(daily_state["start_equity"])
    daily_pnl_pct = (account_equity - start_eq) / start_eq if start_eq > 0 else 0.0
    daily_state["current_equity"] = float(account_equity)
    daily_state["pnl_pct"] = round(daily_pnl_pct, 6)
    daily_state["loss_pct"] = round(max(0.0, -daily_pnl_pct), 6)
    daily_state["updated_at"] = get_now().isoformat()
    # A new day's denominator or a confirmed basis change cannot be
    # reconstructed from a later tick. Persist these with the risk anchors.
    anchor_changed = reset_daily or hwm != original_hwm

    result = {
        "equity": account_equity,
        "high_water_mark": hwm,
        "drawdown_pct": round(drawdown_pct, 6),
        "daily_pnl_pct": round(daily_pnl_pct, 6),
        "kill_switch": state.get("kill_switch_active", False),
        "daily_halt": state.get("daily_loss_halt", False),
        "action": None,
    }

    if state.get("kill_switch_active"):
        result["kill_switch"] = True
        # Already-active kill-switch was persisted when it first fired; this is a
        # routine re-save of unchanged state, so best-effort is safe.
        result["persisted"] = _persist_equity_sample(state, daily_state, durable=anchor_changed)
        return result

    # PAPER-HALT-2: a non-real-capital basis (paper fallback, sim harness) never
    # arms the kill-switch or daily-loss halt — those are real-capital
    # protections, and a paper container failing is the experiment working. Log
    # the would-have-fired transition once so the operator can still see it.
    real_capital_basis = _is_real_capital_equity_source(source)
    if not real_capital_basis:
        breach = (
            (drawdown_pct >= max_drawdown)
            or (daily_pnl_pct <= -daily_loss_limit)
        )
        if breach and not state.get("paper_basis_breach_logged"):
            state["paper_basis_breach_logged"] = True
            log.info(
                "paper-basis equity breached a halt threshold (drawdown %.1f%%, "
                "daily %.1f%%, source=%s) — halts NOT armed (real-capital only)",
                drawdown_pct * 100, daily_pnl_pct * 100, source,
            )
            log_activity("info", "risk", (
                f"Paper-basis equity crossed a halt threshold (drawdown "
                f"{drawdown_pct:.1%}, daily {daily_pnl_pct:.1%}, source={source}). "
                "Kill-switch and daily-loss halts arm on real-capital equity only; "
                "paper strategies fail in their own containers."
            ))
        elif not breach and state.get("paper_basis_breach_logged"):
            state["paper_basis_breach_logged"] = False
        result["persisted"] = _persist_equity_sample(state, daily_state, durable=anchor_changed)
        return result

    # HALT-CONFIRM-1: latch real-capital halts only after N CONSECUTIVE breaching
    # ticks. A single plausible-but-wrong equity read (the 2026-07-14 phantom
    # -5.2% halt: one $945.79 read minutes after a live open, real equity fine)
    # used to latch the daily halt / kill-switch instantly, while the drain
    # detector already demands 3 clean confirmations for the far-less-destructive
    # rebaseline. Confirmation gates only the persistent latch (and the
    # kill-switch's close-all): the M9 open-path check still refuses NEW opens on
    # the very first breaching read, so the un-confirmed window blocks entries
    # without flattening the book on a phantom.
    kill_switch_enabled = kill_switch_auto_enabled()
    # HALT-STREAK-1: set when a streak is cleared this tick — the clear is as
    # un-reconstructible as an increment (a dropped reset would let a LATER
    # breach latch off non-consecutive ticks), so it forces a blocking write too.
    _streak_reset = False
    if drawdown_pct >= max_drawdown and kill_switch_enabled:
        _ks_streak = _count_breach_tick(
            state, "kill_switch_breach_streak", "kill_switch_breach_last_at", degraded
        )
        if _ks_streak is None:
            log.warning(
                "kill-switch breach NOT counted (%s) - drawdown %.1f%% (equity $%.2f, HWM $%.2f, source=%s)",
                "degraded read" if degraded else "inside the confirmation spacing window",
                drawdown_pct * 100, account_equity, hwm, source,
            )
        elif _ks_streak >= _HALT_CONFIRM_TICKS:
            state["kill_switch_breach_streak"] = 0
            state.pop("kill_switch_breach_last_at", None)
            state["kill_switch_active"] = True
            state["kill_switch_triggered_at"] = get_now().isoformat()
            result["kill_switch"] = True
            result["action"] = "kill_switch"
            result["persisted"] = _persist_equity_sample(state, daily_state, durable=True)

            log.critical(
                "KILL SWITCH TRIGGERED - drawdown %.1f%% (equity $%.2f, HWM $%.2f, source=%s)",
                drawdown_pct * 100, account_equity, hwm, source,
            )
            log_activity("critical", "risk", (
                f"KILL SWITCH: drawdown {drawdown_pct:.1%} from HWM ${hwm:,.2f}. "
                f"Equity: ${account_equity:,.2f} (source={source}). All positions will be closed."
            ))
            return result
        else:
            log.warning(
                "kill-switch breach %d/%d awaiting confirmation - drawdown %.1f%% (equity $%.2f, HWM $%.2f, source=%s)",
                _ks_streak, _HALT_CONFIRM_TICKS, drawdown_pct * 100, account_equity, hwm, source,
            )
    elif state.get("kill_switch_breach_streak") and not degraded:
        # HALT-CONFIRM-3: a DEGRADED tick can never ADVANCE a streak, so it
        # must not RESET one either — its substituted cache value can mask a
        # real breach, and letting it wipe progress lets an intermittent storm
        # defer a genuine latch indefinitely. Leave the streak for the next
        # clean tick to judge.
        state["kill_switch_breach_streak"] = 0
        state.pop("kill_switch_breach_last_at", None)
        _streak_reset = True

    if daily_pnl_pct <= -daily_loss_limit and not state.get("daily_loss_halt"):
        _dh_streak = _count_breach_tick(
            state, "daily_halt_breach_streak", "daily_halt_breach_last_at", degraded
        )
        if _dh_streak is None:
            log.warning(
                "daily-loss breach NOT counted (%s) - PnL %.1f%% (start $%.2f, now $%.2f)",
                "degraded read" if degraded else "inside the confirmation spacing window",
                daily_pnl_pct * 100, start_eq, account_equity,
            )
        elif _dh_streak >= _HALT_CONFIRM_TICKS:
            state["daily_halt_breach_streak"] = 0
            state.pop("daily_halt_breach_last_at", None)
            state["daily_loss_halt"] = True
            state["daily_loss_halt_date"] = today
            result["daily_halt"] = True
            result["action"] = "daily_halt"
            result["persisted"] = _persist_equity_sample(state, daily_state, durable=True)

            log.warning(
                "DAILY LOSS LIMIT - PnL %.1f%% (start $%.2f, now $%.2f)",
                daily_pnl_pct * 100, start_eq, account_equity,
            )
            log_activity("warning", "risk", (
                f"Daily loss limit hit: {daily_pnl_pct:.1%} (start ${start_eq:,.2f}, "
                f"now ${account_equity:,.2f}). No new positions until tomorrow."
            ))
            return result
        else:
            log.warning(
                "daily-loss breach %d/%d awaiting confirmation - PnL %.1f%% (start $%.2f, now $%.2f)",
                _dh_streak, _HALT_CONFIRM_TICKS, daily_pnl_pct * 100, start_eq, account_equity,
            )
    elif state.get("daily_halt_breach_streak") and not degraded:
        # HALT-CONFIRM-3: same as the kill-switch branch — degraded ticks
        # neither count nor reset.
        state["daily_halt_breach_streak"] = 0
        state.pop("daily_halt_breach_last_at", None)
        _streak_reset = True

    # HALT-STREAK-1: a PENDING breach streak is the one piece of this snapshot
    # that is NOT reconstructible from the next tick — it is the confirmation
    # counter itself. Persisting it best-effort meant that under sustained SQLite
    # exclusive-lock contention every increment was dropped, the streak could
    # never reach _HALT_CONFIRM_TICKS, and the kill-switch latch (with its
    # close_all_positions) stayed deferred for the whole contention window —
    # exactly when a halt is most likely to be warranted. Block on the write
    # while a streak is live; a clean tick keeps the droppable fast path since
    # the drawdown/daily-PnL decision is already in `result`.
    _streak_pending = bool(
        int(state.get("kill_switch_breach_streak") or 0)
        or int(state.get("daily_halt_breach_streak") or 0)
        or _streak_reset
    )
    result["persisted"] = _persist_equity_sample(state, daily_state, durable=anchor_changed or _streak_pending)
    return result


def close_all_positions() -> list[dict]:
    """Emergency position closure — used by kill-switch.

    Closes all open positions via HyperLiquid market orders.
    Returns list of closure results.
    """
    from forven.exchange.hyperliquid import close_position, get_positions

    from forven.emergency_ledger import BookExposure, position_snapshot
    from forven.execution_results import extract_filled_order_ids, parse_close_receipt

    results: list[dict] = []
    closed_trades: dict[str, float] = {}
    closed_trade_meta: dict[str, dict[str, object]] = {}

    def report_gap(reason: str) -> None:
        log.error("Kill-switch verification incomplete: %s", reason)
        results.append({"error": reason, "close_pending": True})

    # The emergency exit must still run if the local ledger is unavailable.
    # Snapshot ids once so a concurrent new entry cannot inherit an older fill.
    try:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT id, COALESCE(strategy_id, strategy) AS strategy_id, asset, book, "
                "size, direction, signal_data FROM trades "
                "WHERE status = 'OPEN' AND LOWER(COALESCE(execution_type, 'live')) = 'live'"
            ).fetchall()
    except Exception:
        rows = []
        report_gap("Could not read the local trade ledger. Reconcile all wallets.")

    try:
        # Sweep every account that may hold a live position: the master wallet
        # plus each funded direction sub-account (Approach C). With books off
        # this is just the master wallet (unchanged). A tripped kill-switch must
        # flatten sub-account positions too, not only the master's.
        close_accounts: list[str | None] = [None]
        account_by_book: dict[str, str] = {"main": ""}
        try:
            from forven.exchange import books as _books_mod
            seen_acc: set[str] = set()
            for label, address in _books_mod.active_book_addresses():
                key = str(address or "").strip().lower()
                account_by_book[label] = key
                if key and key not in seen_acc:
                    seen_acc.add(key)
                    close_accounts.append(address)
        except Exception:
            report_gap("Could not enumerate all trading wallets. Verify each account.")

        exposure: dict[tuple[str, str], BookExposure] = {}
        for row in rows:
            book = str(row["book"] or "").strip().lower() or "main"
            account = account_by_book.get(book)
            if account is None:
                report_gap("An open trade has no active wallet mapping. Review its book before reconciling.")
                continue
            key = (account, str(row["asset"] or "").strip().upper())
            exposure.setdefault(key, BookExposure()).include(dict(row), parse_trade_signal_data(row["signal_data"]))

        positions_with_account: list[tuple[str, float, str | None]] = []
        for close_acct in close_accounts:
            try:
                acct_kwargs = {"account_address": close_acct} if close_acct else {}
                snap = get_positions(**acct_kwargs)
                if not isinstance(snap, dict) or snap.get("error") or not isinstance(snap.get("positions"), list):
                    raise ValueError("Missing account snapshot")
            except Exception:
                report_gap("Could not verify a wallet's positions. Check the venue and reconcile.")
                continue
            for pos in snap["positions"]:
                parsed = position_snapshot(pos)
                if parsed is None:
                    report_gap("An exchange position could not be read. Verify the account.")
                elif parsed[1] != 0:
                    positions_with_account.append((*parsed, close_acct))

        for coin, szi, close_acct in positions_with_account:
            side = "sell" if szi > 0 else "buy"
            size = abs(szi)
            account_key = str(close_acct or "").strip().lower()
            local = exposure.get((account_key, coin.upper()), BookExposure())
            strategy_ids = local.strategy_ids
            strategy_id = _first_item(strategy_ids) if len(strategy_ids) == 1 else None
            trade_ids = local.trade_ids

            # KS-TIMEOUT-1: stamp pending_close_reconcile on this asset's trade rows
            # BEFORE the exchange close. The daemon wraps this whole call in a hard
            # timeout (RISK_CLOSE_TIMEOUT_SECONDS): if it fires after the exchange
            # close SUCCEEDS but before the post-loop close_trade_record runs, the
            # row would otherwise stay a bare OPEN with no marker — and the
            # reconciler would ghost-close it at the reconcile-time mid, fabricating
            # PnL on the emergency path. Marking first means a timeout at ANY point
            # leaves the trade carrying the marker; the reconciler then re-verifies
            # against exchange truth (recovers the true exit from the fill ledger,
            # guarded by the empty-read streak) instead of guessing a mid. A
            # confirmed close runs close_trade_record below, which SUPERSEDES the
            # marker (it pops every pending_close_* key). Best-effort: a failed
            # pre-mark must not abort the flatten — the FAILED-close path re-marks
            # with the richer error metadata at the fallback below.
            preclose_marked_at = get_now().isoformat()
            for trade_id in trade_ids:
                try:
                    mark_trade_pending_close_reconcile(
                        trade_id,
                        close_reason="kill_switch",
                        close_price_source="kill_switch_close",
                        requested_at=preclose_marked_at,
                        extra_signal_data={
                            "kill_switch_close_preclose_marked_at": preclose_marked_at,
                        },
                    )
                except Exception as _premark_exc:
                    log.error(
                        "Kill-switch could not pre-mark trade %s pending-close for %s: %s",
                        trade_id, coin, _premark_exc,
                    )

            log.warning("Kill-switch closing: %s %.4f %s", side, size, coin)
            close_response = None
            close_error = None
            close_attempts = 0
            remaining_size = size  # M8: shrinks as partial fills land
            fills: list[tuple[float, float]] = []
            order_ids: list[str] = []
            unpriced = False
            for attempt in range(1, _KILL_SWITCH_CLOSE_MAX_ATTEMPTS + 1):
                close_attempts = attempt
                # M8: widen the marketable limit each attempt so the flatten
                # actually fills in a fast market instead of re-sending the same
                # un-fillable 3% IOC.
                slip_bps = _KILL_SWITCH_CLOSE_SLIPPAGE_BPS[
                    min(attempt - 1, len(_KILL_SWITCH_CLOSE_SLIPPAGE_BPS) - 1)
                ]
                try:
                    close_kwargs = {"vault_address": close_acct} if close_acct else {}
                    close_response = close_position(
                        coin, remaining_size, side, slippage_bps=slip_bps, **close_kwargs
                    )
                except Exception as exc:
                    close_error = str(exc) or exc.__class__.__name__
                else:
                    close_error = _close_result_error(close_response)
                    if close_error is None:
                        # M8: a no-error response can still be a PARTIAL fill —
                        # roll the residual into the next, wider slippage tier
                        # rather than declaring success and stranding it.
                        receipt = parse_close_receipt(close_response, remaining_size)
                        residual = receipt.residual_size
                        if receipt.filled_size:
                            for oid in extract_filled_order_ids(close_response):
                                if oid not in order_ids:
                                    order_ids.append(oid)
                            if receipt.fill_price is None:
                                unpriced = True
                            else:
                                fills.append((receipt.filled_size, receipt.fill_price))
                        if residual <= 0:
                            break  # fully closed
                        if attempt >= _KILL_SWITCH_CLOSE_MAX_ATTEMPTS:
                            # Widest tier still left a residual — fall to the
                            # pending-close-reconcile fallback below.
                            close_error = "partial_fill_residual_after_max_attempts"
                            break
                        log.warning(
                            "Kill-switch PARTIAL close %s: %.6f of %.6f filled at %.0f bps; "
                            "escalating residual %.6f.",
                            coin, remaining_size - residual, remaining_size, slip_bps, residual,
                        )
                        remaining_size = residual
                        time.sleep(_KILL_SWITCH_CLOSE_INITIAL_BACKOFF_SECONDS)
                        close_error = "partial_fill_residual"
                        continue

                if attempt >= _KILL_SWITCH_CLOSE_MAX_ATTEMPTS:
                    break
                backoff_seconds = _KILL_SWITCH_CLOSE_INITIAL_BACKOFF_SECONDS * (2 ** (attempt - 1))
                log.warning(
                    "Kill-switch close attempt %d/%d failed for %s: %s. Retrying in %.2fs (next %.0f bps).",
                    attempt,
                    _KILL_SWITCH_CLOSE_MAX_ATTEMPTS,
                    coin,
                    close_error,
                    backoff_seconds,
                    _KILL_SWITCH_CLOSE_SLIPPAGE_BPS[min(attempt, len(_KILL_SWITCH_CLOSE_SLIPPAGE_BPS) - 1)],
                )
                time.sleep(backoff_seconds)

            # Retry prices can differ. Never book the last partial price for
            # the entire position, or a price from a different wallet.
            if close_error is None and (unpriced or not fills):
                close_error = "missing_confirmed_fill_price"
            if close_error is None and not local.matches(szi):
                close_error = "local_position_needs_reconciliation"
            if close_error is None:
                total = math.fsum(qty for qty, _ in fills)
                close_px = math.fsum((qty / total) * price for qty, price in fills)
                closed_trades.update((trade_id, close_px) for trade_id in trade_ids)
                close_meta: dict[str, object] = {}
                if len(order_ids) == 1:
                    close_meta["exit_exchange_order_id"] = order_ids[0]
                elif len(order_ids) > 1:
                    close_meta["exit_exchange_order_ids"] = list(order_ids)
                if close_acct is None and _live_netting_on():
                    close_meta["netting_close_mode"] = "kill_switch_flatten"
                    try:
                        from forven import live_netting as _ln

                        _ln_acct = _ln._stop_account(_ln._testnet())
                        if _ln_acct:
                            close_meta["netting_account"] = _ln_acct
                            close_meta["netting_close_account"] = _ln_acct
                    except Exception:
                        pass
                if close_meta:
                    for trade_id in trade_ids:
                        closed_trade_meta[trade_id] = dict(close_meta)
                result_entry = {
                    "coin": coin,
                    "size": size,
                    "side": side,
                    "result": close_response,
                    "attempts": close_attempts,
                }
                if strategy_id:
                    result_entry["strategy_id"] = strategy_id
                if strategy_ids:
                    result_entry["strategy_ids"] = strategy_ids
                results.append(result_entry)
                continue

            log.error(
                "Failed to close %s after %d attempt(s): %s",
                coin,
                close_attempts,
                close_error,
            )
            requested_at = get_now().isoformat()
            requested_exit_price = _extract_close_price(close_response)
            pending_extra: dict[str, object] = {
                "kill_switch_close_error": close_error,
                "kill_switch_close_attempts": close_attempts,
                "kill_switch_close_last_attempt_at": requested_at,
            }
            if len(order_ids) == 1:
                pending_extra["exit_exchange_order_id"] = order_ids[0]
            elif len(order_ids) > 1:
                pending_extra["exit_exchange_order_ids"] = list(order_ids)
            if fills:
                _partial_total = math.fsum(qty for qty, _ in fills)
                pending_extra["kill_switch_partial_filled_size"] = _partial_total
                if not unpriced and _partial_total > 0:
                    pending_extra["kill_switch_partial_fill_price"] = math.fsum(
                        (qty / _partial_total) * price for qty, price in fills
                    )
            pending_trade_ids: list[str] = []
            for trade_id in trade_ids:
                try:
                    pending = mark_trade_pending_close_reconcile(
                        trade_id,
                        signal_exit_price=requested_exit_price,
                        close_reason="kill_switch",
                        close_price_source="kill_switch_close",
                        requested_at=requested_at,
                        extra_signal_data=pending_extra,
                    )
                except Exception:
                    log.error("Kill-switch could not persist pending close for %s", trade_id)
                    continue
                if pending and pending.get("updated"):
                    pending_trade_ids.append(trade_id)

            result_entry = {
                "coin": coin,
                "size": size,
                "side": side,
                "error": close_error,
                "close_pending": True,
                "attempts": close_attempts,
            }
            if close_response is not None:
                result_entry["result"] = close_response
            if pending_trade_ids:
                result_entry["pending_trade_ids"] = pending_trade_ids
            if strategy_id:
                result_entry["strategy_id"] = strategy_id
            if strategy_ids:
                result_entry["strategy_ids"] = strategy_ids
            results.append(result_entry)

    except Exception as exc:
        log.error("Kill-switch sweep interrupted (%s)", type(exc).__name__)
        report_gap("Emergency exit interrupted. Verify each wallet at the venue.")

    for trade_id, exit_price in closed_trades.items():
        closed = close_trade_record(
            trade_id,
            signal_exit_price=exit_price,
            exit_price=exit_price,
            fill_exit_price=exit_price,
            close_reason="kill_switch",
            close_price_source="kill_switch_close" if exit_price is not None else "missing_price",
            extra_signal_data=closed_trade_meta.get(trade_id),
        )
        if closed and closed.get("updated"):
            release(trade_id)

    pending_results = [entry for entry in results if entry.get("close_pending")]
    if pending_results:
        pending_assets = [str(entry.get("coin") or "").upper() for entry in pending_results if entry.get("coin")]
        log_activity(
            "critical",
            "risk",
            (
                f"Kill-switch close incomplete for {len(pending_results)} asset(s): "
                f"{', '.join(pending_assets) or 'unknown assets'} remain pending exchange confirmation."
            ),
            {"pending_results": pending_results},
        )

    # NETTING-1: rows that offset each other exactly had no exchange position to
    # flatten. With trading halted, close them in the books too.
    if _live_netting_on():
        try:
            from forven import live_netting

            _offset_closed = live_netting.close_offset_rows_after_flatten()
            if _offset_closed:
                log_activity(
                    "critical", "risk",
                    f"Kill-switch closed {len(_offset_closed)} offsetting live trade(s) in the books.",
                )
        except Exception as _offset_exc:
            log.error("Kill-switch could not close offsetting netted trades: %s", _offset_exc)

    closed_count = sum(1 for entry in results if not (entry.get("close_pending") or entry.get("error")))
    if pending_results:
        log_activity(
            "critical",
            "risk",
            (
                f"Kill-switch confirmed {closed_count} position close(s). "
                f"{len(pending_results)} check(s) still need reconciliation."
            ),
        )
    else:
        log_activity("critical", "risk", f"Kill-switch closed {closed_count} position(s)")
    return results


def set_kill_switch_enabled(enabled: bool):
    """Enable or disable the kill-switch auto-trigger."""
    kv_set("kill_switch_enabled", bool(enabled))
    label = "enabled" if enabled else "disabled"
    log.info("Kill-switch auto-trigger %s by operator", label)
    note = ""
    if not enabled and _orders_resolve_to_mainnet():
        note = " (no effect while trading on mainnet: the kill switch stays on there)"
    log_activity("warning", "risk", f"Kill-switch auto-trigger {label} by operator{note}")


def reset_kill_switch():
    """Manually reset the kill-switch after review. Only Judder can do this.

    Re-baselines the high-water mark to the latest persisted equity snapshot so
    the drawdown calculation starts fresh, preventing immediate re-trigger.
    Also clears daily_loss_halt and re-baselines the daily risk tracker.

    This path intentionally avoids live exchange calls. Operator resets need to
    work even when exchange connectivity is degraded, and a blocking wallet
    lookup can freeze the API at the exact moment the operator is trying to
    recover the system.
    """
    with _RISK_STATE_LOCK:
        return _reset_kill_switch_locked()


def _reset_kill_switch_locked() -> None:
    state = _get_risk_state()
    old_hwm = state.get("high_water_mark", 0.0)
    current_equity = float(state.get("last_equity", 0.0))

    if current_equity <= 0:
        log.warning(
            "reset_kill_switch: no valid equity available (last_equity=%s); "
            "HWM will remain at %.2f",
            state.get("last_equity"), old_hwm,
        )
        current_equity = old_hwm

    state["kill_switch_active"] = False
    state["kill_switch_triggered_at"] = None
    state["high_water_mark"] = current_equity
    state["daily_loss_halt"] = False
    state["daily_loss_halt_date"] = None
    _save_risk_state(state)

    today = get_today().isoformat()
    daily_state = {
        "date": today,
        "start_equity": current_equity,
        "current_equity": current_equity,
        "pnl_pct": 0.0,
        "loss_pct": 0.0,
        "updated_at": get_now().isoformat(),
    }
    kv_set(sim_kv_key("daily_risk"), daily_state)

    log.info(
        "Kill-switch reset by operator: HWM %.2f -> %.2f, daily re-baselined",
        old_hwm, current_equity,
    )
    log_activity("warning", "risk", (
        f"Kill-switch manually reset. "
        f"HWM re-baselined: ${old_hwm:,.2f} -> ${current_equity:,.2f}. "
        f"Daily tracking reset."
    ))


def rebaseline_equity_anchors(equity: float, *, source: str = "operator", actor: str = "ui") -> dict:
    """Operator-confirmed re-anchoring of the equity anchors (EQ-BASIS-3).

    Sets high_water_mark / last_equity / daily start to ``equity`` (a FRESH,
    caller-verified live reading) and clears the jump-reject streak. This is the
    explicit confirmation path for a poisoned anchor or a genuine large
    deposit the fail-closed jump guard refuses to accept on its own. It does
    NOT touch the kill-switch / daily-halt flags — those have their own reset.
    """
    eq = float(equity)
    if not (eq > 0) or eq != eq or eq > _MAX_PLAUSIBLE_EQUITY:
        raise ValueError(f"re-baseline requires a positive, plausible equity (got {equity!r})")

    with _RISK_STATE_LOCK:
        state = _get_risk_state()
        old_hwm = float(state.get("high_water_mark") or 0.0)
        old_last = float(state.get("last_equity") or 0.0)
        state["high_water_mark"] = eq
        state["last_equity"] = eq
        state["drawdown_pct"] = 0.0
        state["equity_reject_streak"] = 0
        state["equity_source"] = str(source or "operator")
        state["updated_at"] = get_now().isoformat()
        _save_risk_state(state)

        today = get_today().isoformat()
        kv_set(sim_kv_key("daily_risk"), {
            "date": today,
            "start_equity": eq,
            "current_equity": eq,
            "pnl_pct": 0.0,
            "loss_pct": 0.0,
            "updated_at": get_now().isoformat(),
        })

    # Refresh the daemon_state mirrors immediately so the dashboard and the
    # budget denominator don't show the stale numbers until the next tick.
    try:
        daemon_state = kv_get("daemon_state", {}) or {}
        if isinstance(daemon_state, dict):
            daemon_state["account_equity"] = eq
            exchange_account = daemon_state.get("exchange_account")
            if isinstance(exchange_account, dict):
                exchange_account["accountValue"] = eq
                exchange_account["source"] = str(source or "operator")
            risk_block = daemon_state.get("risk")
            if isinstance(risk_block, dict):
                risk_block["high_water_mark"] = eq
                risk_block["drawdown_pct"] = 0.0
                risk_block["daily_pnl_pct"] = 0.0
            kv_set("daemon_state", daemon_state)
    except Exception as exc:
        log.warning("Equity re-baseline: could not refresh daemon_state mirrors: %s", exc)

    log.info(
        "Equity anchors re-baselined by %s: HWM $%.2f -> $%.2f (last good was $%.2f, source=%s)",
        actor, old_hwm, eq, old_last, source,
    )
    log_activity("warning", "risk", (
        f"Equity anchors re-baselined by {actor}: HWM ${old_hwm:,.2f} -> ${eq:,.2f}, "
        f"daily start reset to ${eq:,.2f} (source={source})."
    ))
    return {
        "high_water_mark": eq,
        "previous_high_water_mark": old_hwm,
        "last_equity": eq,
        "daily_start_equity": eq,
        "source": str(source or "operator"),
    }


def is_trading_allowed() -> tuple[bool, str]:
    """Check if new trades are allowed right now.

    Returns (allowed, reason).
    """
    # Manual system pause — operator-controlled stop/start
    if is_system_paused():
        return False, "System paused by operator"

    recovery_state = _get_recovery_state()
    if recovery_state.get("recovery_active"):
        summary = str(recovery_state.get("recovery_summary") or "").strip()
        if summary:
            return False, f"Startup exchange recovery active — {summary}"
        return False, "Startup exchange recovery active — new entries blocked"

    # Always read the LIVE risk_state — never the sim-prefixed one.
    # This prevents a running simulation's kill-switch from blocking real trading.
    state = _get_live_risk_state()

    if state.get("kill_switch_active"):
        return False, "Kill-switch active — all trading halted until manual reset"

    if state.get("daily_loss_halt") and state.get("daily_loss_halt_date") == get_today().isoformat():
        return False, "Daily loss limit reached — no new positions until tomorrow"

    return True, "OK"


def get_risk_status() -> dict:
    """Full risk status for CLI/Discord display."""
    from forven import config as cfg

    with _RISK_STATE_LOCK:
        state = _get_risk_state()
        daily = kv_get(sim_kv_key("daily_risk"), {})
    all_positions = _get_positions()
    # Live risk display is the real-wallet view (mirrors the "(live)" cap).
    positions = _live_scope_positions(all_positions)
    paper_open_positions = len(all_positions) - len(positions)
    summary = get_portfolio_summary()
    limits = _get_risk_limits()
    settings = _load_risk_settings()
    min_risk_reward_ratio = _get_min_risk_reward_ratio(settings)
    risk_fee_bps, risk_slippage_bps = _get_trade_cost_assumptions(settings)
    recovery = _get_recovery_state()

    # Largest single-trade risk currently committed across all open positions.
    # Display-only: lets the UI show actual per-trade exposure against the
    # max_risk_per_trade ceiling instead of a hardcoded zero. Does NOT affect
    # any gating — `can_open` still enforces `max_risk_per_trade` on its own.
    current_per_trade_risk = 0.0
    for _position in positions.values():
        candidate = _coerce_non_negative_float(_position.get("risk_pct"))
        if candidate is not None and candidate > current_per_trade_risk:
            current_per_trade_risk = candidate
    # Paper counterpart for the Risk page's PAPER scope (display-only).
    current_per_trade_risk_paper = 0.0
    for _position in _paper_scope_positions(all_positions).values():
        candidate = _coerce_non_negative_float(_position.get("risk_pct"))
        if candidate is not None and candidate > current_per_trade_risk_paper:
            current_per_trade_risk_paper = candidate

    return {
        "execution_mode": cfg.get_execution_mode(),
        "system_paused": is_system_paused(),
        "kill_switch_enabled": kill_switch_auto_enabled(),
        "kill_switch_active": state.get("kill_switch_active", False),
        "kill_switch_triggered_at": state.get("kill_switch_triggered_at"),
        "daily_loss_halt": state.get("daily_loss_halt", False),
        "high_water_mark": state.get("high_water_mark", 0),
        "daily_start_equity": daily.get("start_equity", 0),
        "daily_date": daily.get("date"),
        "open_positions": len(positions),
        "open_positions_paper": int(paper_open_positions),
        "live_books": _live_books_status_safe(),
        "current_per_trade_risk": round(float(current_per_trade_risk), 4),
        "current_per_trade_risk_paper": round(float(current_per_trade_risk_paper), 4),
        "recovery_active": bool(recovery.get("recovery_active")),
        "recovery_status": recovery.get("recovery_status"),
        "recovery_started_at": recovery.get("recovery_started_at"),
        "recovery_position_count": int(recovery.get("recovery_position_count", 0) or 0),
        "recovery_discrepancy_count": int(recovery.get("recovery_discrepancy_count", 0) or 0),
        "recovery_requires_operator": bool(recovery.get("recovery_requires_operator", False)),
        "recovery_batch_id": recovery.get("recovery_batch_id"),
        "recovery_summary": recovery.get("recovery_summary"),
        "recovery_open_order_count": int(recovery.get("recovery_open_order_count", 0) or 0),
        "recovery_last_checked_at": recovery.get("recovery_last_checked_at"),
        "recovery_network": recovery.get("recovery_network"),
        "portfolio": summary,
        # PAPER-scope complement of `portfolio` for the Risk page's Live/Paper
        # toggle. Display-only: paper sandboxes never share a budget or gate.
        "portfolio_paper": get_portfolio_summary(scope="paper"),
        # PORT-1: the live account-level budget (dollar risk-to-stop + net exposure
        # vs equity) — distinct from limits.portfolio_budget, the legacy risk-pct
        # slot ledger. The frontend risk page renders this block.
        "portfolio_budget_live": live_portfolio_budget_snapshot(),
        # LIQ-1: order-time liquidity guard state (limits + recent admit/block
        # decisions). Enforcement lives in exchange.liquidity via market_order.
        "liquidity_guard_live": _liquidity_guard_snapshot_safe(),
        "limits": {
            "max_drawdown": float(limits["max_drawdown"]),
            "daily_loss_limit": float(limits["daily_loss_limit"]),
            "max_risk_per_trade": float(limits["max_risk_per_trade"]),
            "portfolio_budget": float(limits["portfolio_budget"]),
            "per_strategy_max": float(limits["per_strategy_max"]),
            "min_risk_reward_ratio": float(min_risk_reward_ratio),
            "risk_fee_bps": float(risk_fee_bps),
            "risk_slippage_bps": float(risk_slippage_bps),
        },
    }
