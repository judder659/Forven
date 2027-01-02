"""Portfolio risk manager — enforces position limits, correlation groups, budget caps.

The resolved network caps drawdown from the high-water mark and loss from
the start of the day. Operators can set tighter limits on either network.
"""

import json
import math
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone

from forven import position_caps
from forven.exchange.entry_guard import EntryBound
from forven.portfolio.limits import (
    ASSET_GROUP, CORRELATION_GROUPS as CORRELATION_GROUPS, _PORTFOLIO_BUDGET_DEFAULTS,
    _budget_pct_setting, _coerce_non_negative_float, exchange_margin_leverage, mainnet_limits, verified_wallets,
)
from forven.db import (
    _bump_kv_write_generation,
    get_db,
    get_db_immediate,
    get_db_best_effort,
    kv_get,
    kv_read_scope,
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
    "max_drawdown": 0.25,
    "daily_loss_limit": 0.08,
    "max_risk_per_trade": 0.02,
}
_MAINNET_LIMITS = {
    "portfolio_budget": 0.01,
    "per_strategy_max": 0.005,
    "max_drawdown": 0.20,
    "daily_loss_limit": 0.06,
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


# RISK-BOUND-1: the per-trade override has its own absolute bound. Drawdown
# and daily loss use the network ceiling after parsing the saved settings.
# A non-finite, zero or negative override is ignored (the profile default
# stands): NaN in particular compares False against every limit, so a NaN
# daily-loss limit used to mean "never halt".
_MAX_RISK_PER_TRADE_CEILING = 0.10


def _bounded_limit_override(raw: object, key: str, ceiling: float | None = None) -> float | None:
    """Parse a positive percentage and apply any separate absolute bound."""
    try:
        fraction = float(raw) / 100.0
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fraction) or fraction <= 0:
        log.warning("Ignoring invalid risk override %s=%r", key, raw)
        return None
    if ceiling is not None and fraction > ceiling:
        log.warning(
            "Risk override %s=%.2f%% exceeds the %.0f%% bound; clamping", key, fraction * 100, ceiling * 100
        )
        return ceiling
    return fraction


_clamp_warnings: dict[str, tuple[float, float, float]] = {}
_clamp_lock = threading.Lock()


def _warn_clamp(key: str, requested: float, ceiling: float, *, network: str) -> None:
    """Log changes immediately and repeat an unchanged warning at most hourly."""
    now = time.monotonic()
    with _clamp_lock:
        previous = _clamp_warnings.get(key)
        if previous and previous[:2] == (requested, ceiling) and now - previous[2] < 3600:
            return
        _clamp_warnings[key] = (requested, ceiling, now)
    log.warning("Risk override %s=%.4f exceeds the %s ceiling %.4f; clamping", key, requested, network, ceiling)


def _get_risk_limits() -> dict[str, float]:
    """Return active risk limits based on the resolved network, merged with user settings."""
    from forven import config as cfg

    mode = str(cfg.get_execution_mode() or "paper").strip().lower()
    on_mainnet = mode == "mainnet" or _orders_resolve_to_mainnet()
    profile = _MAINNET_LIMITS if on_mainnet else _TESTNET_LIMITS
    base_limits = dict(profile)

    # Override with user settings if they exist
    try:
        raw_settings = kv_get("forven:settings", {})
    except Exception:
        raw_settings = {}
    settings = raw_settings if isinstance(raw_settings, dict) else {}
    if not settings:
        return base_limits

    # max_drawdown_pct (e.g. 30 -> 0.30)
    # Preserve the 1% floor. Apply the network ceiling once below, so a high
    # saved value produces only one warning naming the actual limit in force.
    try:
        if "max_drawdown_pct" in settings:
            raw_dd = float(settings["max_drawdown_pct"]) / 100.0
            if not math.isfinite(raw_dd):
                raise ValueError("non-finite max_drawdown_pct")
            if raw_dd < 0.01:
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
            daily_fraction = _bounded_limit_override(settings["max_daily_loss_pct"], "max_daily_loss_pct")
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
                    float(settings["max_daily_loss"]) / cap * 100.0, "max_daily_loss"
                )
                if daily_fraction is not None:
                    base_limits["daily_loss_limit"] = daily_fraction
    except Exception:
        pass

    # Apply the network ceilings after resolving both percentage and legacy
    # dollar settings. Testnet keeps its separate per-trade override policy.
    for key, ceiling in profile.items():
        if not on_mainnet and key not in {"max_drawdown", "daily_loss_limit"}:
            continue
        requested = base_limits[key]
        if requested > ceiling:
            base_limits[key] = ceiling
            _warn_clamp(key, requested, ceiling, network="mainnet" if on_mainnet else "testnet")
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
    locked = mainnet_limits(settings, strict=False)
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
        raw_reason = str(trade.get("failure_reason") or "").strip()
        # Pre-submission concurrency/dedup refusals (already claimed bar or concurrent
        # sweep/same-bar fill bumping book generation) are not exchange failures and
        # must not trip the 6-hour RETRY-STORM-1 breaker across future bars.
        if "entry_event_already_claimed" in raw_reason or "book_changed" in raw_reason:
            continue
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
            last_reason = raw_reason or None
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

# Risk fallback for a live row with no recorded stop (should not exist — live
# opens are refused without one; adopted/recovered rows are the edge case).
# Mirrors sizing.DEFAULT_STOP_LOSS_PCT_FLOOR so the assumption lives in one place.
_BUDGET_NO_STOP_RISK_FRAC = 0.03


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


def assert_entry_unclaimed(trade_id: str) -> None:
    """A second caller cannot turn an ambiguous first attempt into a refusal."""
    with get_db_best_effort() as conn:
        row = conn.execute(
            "SELECT 1 FROM portfolio_strict_preflights WHERE trade_id=?", (trade_id,)
        ).fetchone()
    if row:
        raise SubmissionPending("entry already claimed, reconciliation required")


def confirm_entry_refusal(bound: EntryBound, *, venue_rejected: bool = False) -> None:
    """Only the winning attempt can release a claim after a definitive rejection.

    A local refusal after leverage is safe only before submission. The atomic
    update prevents an unrelated or simultaneous caller from freeing live risk.
    """
    with get_db_immediate(timeout_seconds=0.5) as conn:
        conn.execute(
            """UPDATE portfolio_strict_intents SET refused_ms=?
               WHERE trade_id=? AND refused_ms IS NULL
                 AND EXISTS (SELECT 1 FROM portfolio_strict_preflights p
                             WHERE p.trade_id=portfolio_strict_intents.trade_id AND p.attempt=? AND p.terms=?)
                 AND EXISTS (SELECT 1 FROM trades t WHERE t.id=portfolio_strict_intents.trade_id
                             AND t.execution_type='live' AND t.status='OPEN' AND t.fill_entry_price IS NULL)
                 AND NOT EXISTS (SELECT 1 FROM portfolio_strict_acknowledgements a
                                 WHERE a.trade_id=portfolio_strict_intents.trade_id)
                 AND (? OR NOT EXISTS (SELECT 1 FROM portfolio_strict_submissions s
                                       WHERE s.trade_id=portfolio_strict_intents.trade_id))""",
            (time.time_ns() // 1_000_000, bound.trade_id, bound.attempt, bound.terms, int(venue_rejected)),
        )


class _EquityTickRetry(Exception):
    """Internal signal to re-run recheck_entry once after a small live mark-to-market drop."""


def recheck_entry(
    bound: EntryBound,
    idempotency_key: str | None,
    *,
    submission: tuple[str, float, float] | None = None,
    leverage_change: tuple[int, bool] | None = None,
    retry: bool = False,
) -> None:
    """Re-read registration and independent gates before leverage and each order attempt."""
    for _pass in range(2):
        try:
            _recheck_entry_once(
                bound,
                idempotency_key,
                submission=submission,
                leverage_change=leverage_change,
                retry=retry,
                allow_equity_retry=_pass == 0,
            )
            return
        except _EquityTickRetry:
            continue


def _recheck_entry_once(
    bound: EntryBound,
    idempotency_key: str | None,
    *,
    submission: tuple[str, float, float] | None = None,
    leverage_change: tuple[int, bool] | None = None,
    retry: bool = False,
    allow_equity_retry: bool = False,
) -> None:
    from forven import daemon
    from forven.portfolio.book import current_equity, kv
    from forven.portfolio.confirmation import scope_id
    from forven.portfolio.guards import entry_hold, entry_identity, generation, open_rows
    from forven.portfolio.sizing import fmt, positive
    from dataclasses import replace
    from forven import live_netting
    from forven.scanner import _exchange_margin_leverage, _resolve_trade_vault_address

    if submission and leverage_change or retry and not (submission or leverage_change):
        raise ValueError("invalid_phase")
    if not math.isfinite(bound.expires_at) or time.monotonic() >= bound.expires_at:
        raise ValueError("decision_expired")
    with get_db_best_effort() as conn:
        conn.execute("BEGIN")
        start_book = generation(conn, bound.strategy_id)
        row = conn.execute(
            """SELECT t.* FROM trades t JOIN portfolio_positions p ON p.trade_id=t.id
               WHERE t.id=? AND t.status='OPEN' AND t.execution_type='live' AND p.execution_type='live'
                 AND t.asset=p.asset AND t.direction=p.direction
                 AND COALESCE(NULLIF(t.strategy_id,''),t.strategy)=COALESCE(NULLIF(p.strategy_id,''),p.strategy)
                 AND COALESCE(t.book,'')=COALESCE(p.book,'')""",
            (bound.trade_id,),
        ).fetchone()
    if row is None:
        raise ValueError("reservation_missing")
    sd = parse_trade_signal_data(row["signal_data"])
    side = "long" if bound.buy else "short"
    if (
        row["fill_entry_price"] is not None
        or row["direction"] != side
        or row["asset"] != bound.asset
        or (row["strategy_id"] or row["strategy"]) != bound.strategy_id
        or positive(row["size"]) != bound.units
        or positive(row["entry_price"]) != bound.reference
        or sd.get("entry_finalization_state") != "order_pending"
        or any(
            sd.get(key)
            for key in ("pending_open_reconcile", "pending_close_reconcile", "fill_persistence_failed")
        )
    ):
        raise ValueError("intent_changed")
    from forven.exchange import hyperliquid as hl

    url = hl.constants.TESTNET_API_URL if bound.testnet else hl.constants.MAINNET_API_URL
    stored_stop = float(positive(sd.get("stop_loss_price") or sd.get("stop_loss")))
    if positive(hl.round_to_tick(stored_stop, bound.asset, url)) != bound.stop:
        raise ValueError("stop_changed")
    if bound.exact_size != (sd.get("source") == "manual"):
        raise ValueError("owner_changed")
    manual_key = sd.get("manual_open_idempotency_key") if bound.exact_size else None
    expected_key = f"manual-open:{manual_key}" if manual_key else f"{bound.trade_id}:open"
    if idempotency_key != expected_key or bound.request_key != expected_key:
        raise ValueError("submission_identity_changed")
    if bound.strategy_id.startswith("bot:"):
        from forven.bot_factory.live_exec import live_ceiling
        from forven.bot_factory.live_gate import supports_live_execution
        from forven.db import get_bot

        bot_id = bound.strategy_id.removeprefix("bot:")
        bot = get_bot(bot_id)
        limit = live_ceiling(bot_id)
        if (
            bound.exact_size
            or sd.get("bot_id") != bot_id
            or not bot
            or not supports_live_execution(bot)
            or bot.get("execution_mode") != "live"
            or not limit
            or bound.valuation > positive(limit)
            or (bot.get("live_wallet") and bot["live_wallet"] != row["book"])
        ):
            raise ValueError("bot_authorization_changed")
        capital = positive(bot["capital_allocation"])
        pct = positive(bot["max_position_pct"])
        requested = positive(sd.get("bot_requested_pct"))
        if pct > 100 or not 1 <= requested <= 100 or bound.valuation > capital * pct * requested / 10000:
            raise ValueError("bot_position_cap")
        with get_db_best_effort() as conn:
            other = [
                r
                for r in open_rows(conn)
                if r["strategy_id"] == bound.strategy_id and r["id"] != bound.trade_id
            ]
        committed = sum(
            positive(r["size"])
            * max(
                positive(r["entry_price"]),
                positive(r["fill_entry_price"] or r["entry_price"]),
                positive(r["claimed_upper"] or r["entry_price"]),
            )
            for r in other
        )
        if len(other) >= int(bot["max_concurrent_positions"]) or committed + bound.valuation > capital:
            raise ValueError("bot_capital_cap")
    elif not bound.exact_size:
        from forven.probation import entry_permission

        refusal, scale, _ = entry_permission(bound.strategy_id)
        sizing = sd.get("sizing") or {}
        prior = sd.get("probation") or sizing.get("probation") or {}
        if refusal or positive(prior.get("size_pct", 100)) != positive(scale) * 100:
            raise ValueError("authorization_changed")
        if prior and bound.units > positive(prior.get("authorized_units")):
            raise ValueError("stage_cap_exceeded")
    if hl._effective_testnet(bound.testnet) is not bound.testnet:
        raise ValueError("network_changed")
    if not is_trading_allowed()[0]:
        raise ValueError("trading_halted")
    from forven.exchange.entry_guard import account_tag

    vault = _resolve_trade_vault_address(bound.trade_id, strict=True)
    if bound.account_tag != account_tag(vault or hl._configured_main_wallet()):
        raise ValueError("account_changed")

    def event_identity() -> str:
        return entry_identity(
            account=bound.account_tag,
            strategy=bound.strategy_id,
            asset=bound.asset,
            side=side,
            data=sd,
            now_ms=time.time_ns() // 1_000_000,
        )

    event_key = event_identity()
    # A caller-provided bound is a limit, never proof. Recreate the collar
    # from the stored intent and current venue metadata and account route.
    netted = live_netting.active_for(vault)
    expected = hl.strict_bound(
        trade_id=bound.trade_id,
        strategy_id=bound.strategy_id,
        asset=row["asset"],
        direction=side,
        units=row["size"],
        reference=row["entry_price"],
        stop=stored_stop,
        take_profit=sd.get("take_profit_price") or sd.get("take_profit"),
        testnet=bound.testnet,
        vault=vault,
        netted=netted,
        manual=bound.exact_size,
        manual_request=manual_key,
        pool_revision=bound.pool_revision,
    )
    if (
        bound.expires_at > expected.expires_at
        or not bound.attempt
        or replace(expected, attempt=bound.attempt, expires_at=bound.expires_at) != bound
    ):
        raise ValueError("terms_changed")
    required_leverage = _exchange_margin_leverage(row["leverage"] if row["leverage"] is not None else 1)
    if required_leverage is None:
        raise ValueError("leverage_invalid")
    if netted:
        required_leverage = max(required_leverage, int(live_netting.coin_leverage(bound.asset) or 0))
    cross = hl.configured_margin_is_cross()
    if leverage_change and leverage_change != (required_leverage, cross):
        raise ValueError("leverage_changed")
    if required_leverage > hl.mainnet_leverage_cap():
        raise ValueError("leverage_cap")
    scope = daemon.account_scope(bound.testnet)
    with get_db_best_effort() as conn:
        conn.execute("BEGIN")
        equity = current_equity(
            conn,
            network="testnet" if bound.testnet else "mainnet",
            account_scope=scope,
            now_ms=time.time_ns() // 1_000_000,
            netted=bound.netted,
        )

    if hold := entry_hold(
        get_db_best_effort,
        exclude={bound.trade_id},
        netting_account=live_netting._stop_account(bound.testnet) or "",
    ):
        raise ValueError(hold)
    if bound.netted:
        if not live_netting.active_for(None) or live_netting.coin_block_reason(bound.asset):
            raise ValueError("netting_unavailable")
        from forven import shared_pool

        rows = live_netting.open_rows()
        if not any(r["trade_id"] == bound.trade_id for r in rows):
            raise ValueError("slot_registration_missing")
        if not shared_pool.pool_active():
            plan = live_netting.slot_state(float(equity), store_cache=False)
            if not plan:
                raise ValueError("slot_plan_unavailable")
            weights = plan.get("weights") or {}
            if positive(live_netting.slots_in_use(rows, weights)) > positive(plan["slots"]):
                raise ValueError("slot_full")
    loss = bound.adverse_risk
    notional = bound.valuation
    if loss > positive(resolve_live_per_trade_risk_cap()) * equity:
        raise ValueError("per_trade_cap")
    if bound.exact_size:
        if loss > positive(row["risk_pct"]) * equity:
            raise ValueError("allocation_exceeded")
        if sd.get("manual_risk_budget_usd") is not None and loss > positive(sd["manual_risk_budget_usd"]):
            raise ValueError("ticket_budget_exceeded")
    if not check_live_strategy_ceiling(bound.strategy_id, float(notional))[0]:
        raise ValueError("strategy_cap")
    allowed, _ = check_live_portfolio_budget(
        bound.asset,
        side,
        add_risk_usd=float(loss),
        add_notional_usd=float(notional),
        equity=float(equity),
        book=row["book"],
        exclude_trade_ids={bound.trade_id},
        leverage=required_leverage,
        require_mainnet=True,
        bound=bound,
    )
    if not allowed:
        raise ValueError("portfolio_budget")
    if time.monotonic() >= bound.expires_at:
        raise ValueError("decision_expired")
    if submission is None and leverage_change is None:
        with get_db_best_effort() as conn:
            if conn.execute(
                "SELECT 1 FROM portfolio_strict_preflights WHERE trade_id=?", (bound.trade_id,)
            ).fetchone():
                raise SubmissionPending("leverage already claimed, reconciliation required")
            if conn.execute(
                "SELECT 1 FROM portfolio_strict_intents WHERE event_key=?", (event_key,)
            ).fetchone():
                raise ValueError("entry_event_already_claimed")
        return
    if submission is not None or leverage_change is not None:
        # The uniqueness constraint is the last fence between independent
        # processes. A duplicate is ambiguous, never a definitive no-fill.
        with get_db_immediate(timeout_seconds=0.5) as conn:
            # A winning caller can already have sent this very same attempt.
            # Test its durable claim before classifying any concurrent book change.
            if (
                submission
                and not retry
                and conn.execute(
                    "SELECT 1 FROM portfolio_strict_submissions WHERE trade_id=?",
                    (bound.trade_id,),
                ).fetchone()
            ):
                raise SubmissionPending("submission already claimed, reconciliation required")
            current = conn.execute(
                """SELECT t.* FROM trades t JOIN portfolio_positions p ON t.id=p.trade_id
                   WHERE t.id=? AND p.execution_type='live' AND t.asset=p.asset AND t.direction=p.direction
                   AND COALESCE(t.book,'')=COALESCE(p.book,'')
                   AND COALESCE(NULLIF(t.strategy_id,''),t.strategy)=COALESCE(NULLIF(p.strategy_id,''),p.strategy)""",
                (bound.trade_id,),
            ).fetchone()
            if not current or tuple(current) != tuple(row):
                raise ValueError("registration_changed")
            if generation(conn, bound.strategy_id) != start_book:
                # A competing process may have won this exact trade.
                if conn.execute(
                    "SELECT 1 FROM portfolio_strict_preflights WHERE trade_id=? AND attempt!=?",
                    (bound.trade_id, bound.attempt),
                ).fetchone():
                    raise SubmissionPending("entry already claimed, reconciliation required")
                raise ValueError("book_changed")
            latest_equity = current_equity(
                conn,
                network="testnet" if bound.testnet else "mainnet",
                account_scope=scope,
                now_ms=time.time_ns() // 1_000_000,
                netted=bound.netted,
            )
            if latest_equity != equity:
                from decimal import Decimal
                from forven import shared_pool

                if (
                    shared_pool.pool_active()
                    and latest_equity > 0
                    and equity > 0
                    and abs(latest_equity - equity) <= equity * Decimal("0.02")
                ):
                    if loss > positive(resolve_live_per_trade_risk_cap()) * latest_equity:
                        raise ValueError("per_trade_cap")
                    if bound.exact_size and loss > positive(row["risk_pct"]) * latest_equity:
                        raise ValueError("allocation_exceeded")
                    if latest_equity < equity:
                        if allow_equity_retry:
                            raise _EquityTickRetry()
                        raise ValueError("equity_changed")
                else:
                    raise ValueError("equity_changed")
            if not bound.exact_size and not bound.strategy_id.startswith("bot:") and kv(conn,"forven:settings").get("live_allocator")=="pool":
                from forven.portfolio.pool_access import permission
                from forven.portfolio.shared_stress import measure
                from forven.shared_pool import _read_settings
                from forven.portfolio.execution_view import signal_window
                signal_window(sd,time.time_ns()//1_000_000)
                _,fresh_scale,auth=permission(conn,bound.strategy_id)
                if positive(fresh_scale)*100!=positive(prior.get("size_pct",100)):
                    raise ValueError("authorization_changed")
                if auth and auth.get("max_loss_usd") is not None:
                    cfg=_read_settings(kv(conn,"forven:settings"))
                    stressed=measure([{"asset":bound.asset,"direction":side,"notional_usd":bound.valuation,
                        "units":bound.units,"mark_price":bound.worst_price,"stop_price":bound.stop,
                        "risk_usd":bound.adverse_risk,"size_decimals":bound.decimals}],gap_pct=cfg["live_pool_disaster_gap_pct"],
                        slip_pct=cfg["live_pool_stop_slip_pct"],cost_bps=cfg["live_pool_remaining_cost_bps"])
                    if stressed[bound.asset]["adverse"]>positive(auth["max_loss_usd"]):
                        raise ValueError("normal_size_exception_loss_exceeded")
            if time.monotonic() >= bound.expires_at:
                raise ValueError("decision_expired")
            previous = conn.execute(
                "SELECT * FROM portfolio_strict_preflights WHERE trade_id=?", (bound.trade_id,)
            ).fetchone()
            if event_key != event_identity():
                raise ValueError("entry_identity_changed")
            if leverage_change and not retry:
                if (
                    previous
                    or not conn.execute(
                        """INSERT INTO portfolio_strict_preflights
                       (trade_id,attempt,terms,leverage,is_cross,claimed_ms,units,worst_price,upper_price,stop,reserved_usd)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                        (
                            bound.trade_id,
                            bound.attempt,
                            bound.terms,
                            required_leverage,
                            int(cross),
                            time.time_ns() // 1_000_000,
                            fmt(bound.units),
                            fmt(bound.worst_price),
                            fmt(bound.upper_price),
                            fmt(bound.stop),
                            fmt(loss),
                        ),
                    ).rowcount
                ):
                    raise SubmissionPending("leverage already claimed, reconciliation required")
                # A conflicting business event on a different trade never sent
                # this new order. Roll back its entire preflight atomically.
                if not conn.execute(
                    "INSERT INTO portfolio_strict_intents(event_key,trade_id) VALUES(?,?) ON CONFLICT DO NOTHING",
                    (event_key, bound.trade_id),
                ).rowcount:
                    raise ValueError("entry_event_already_claimed")
                caller = (
                    "manual"
                    if bound.exact_size
                    else "bot"
                    if bound.strategy_id.startswith("bot:")
                    else "scanner"
                )
                conn.execute(
                    """INSERT INTO portfolio_strict_context
                       (trade_id,scope_id,account_tag,source,strategy_id,asset,side,book,netted,decision_id,at_ms)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        bound.trade_id,
                        scope_id(scope),
                        bound.account_tag,
                        caller,
                        bound.strategy_id,
                        bound.asset,
                        side,
                        row["book"],
                        int(bound.netted),
                        sd.get("portfolio_decision_id"),
                        time.time_ns() // 1_000_000,
                    ),
                )
                return
            if not previous:
                raise ValueError("leverage_not_confirmed")
            if not conn.execute(
                """SELECT 1 FROM portfolio_strict_context WHERE trade_id=? AND scope_id=? AND account_tag=?
                   AND strategy_id=? AND asset=? AND side=? AND book IS ? AND netted=?""",
                (
                    bound.trade_id,
                    scope_id(scope),
                    bound.account_tag,
                    bound.strategy_id,
                    bound.asset,
                    side,
                    row["book"],
                    int(bound.netted),
                ),
            ).fetchone():
                raise ValueError("account_changed")
            if previous["attempt"] != bound.attempt:
                raise SubmissionPending("leverage already claimed, reconciliation required")
            if not conn.execute(
                "SELECT 1 FROM portfolio_strict_intents WHERE event_key=? AND trade_id=? AND refused_ms IS NULL",
                (event_key, bound.trade_id),
            ).fetchone():
                raise ValueError("entry_identity_changed")
            if (
                previous["terms"] != bound.terms
                or previous["leverage"] != required_leverage
                or previous["is_cross"] != int(cross)
            ):
                raise ValueError("leverage_changed")
            if leverage_change:
                if previous["confirmed_ms"] is not None:
                    raise SubmissionPending("leverage already confirmed")
                return
            if previous["confirmed_ms"] is None:
                raise ValueError("leverage_not_confirmed")
            client_id, units, limit = submission
            if not client_id or bound.testnet:
                raise ValueError("submission_identity_missing")
            if bound.pool_revision or "pool_open_corr_sizing" in sd:
                from forven.shared_pool import reviewed_sizing, sizing_plan_matches, structural_plan_revision

                # The scanner checked the share at reservation and after leverage.
                # Quote collection, queuing and an HTTP refusal can all outlive it.
                # Rebuild the same decision under the actual submission lock.
                plan = sd.get("pool_open_corr_sizing")
                if not bound.pool_revision or not isinstance(plan, dict):
                    raise ValueError("pool_sizing_missing")
                _, current_plan = reviewed_sizing(
                    conn, bound.strategy_id, network="mainnet", account_scope=scope,
                    candidate_asset=bound.asset, candidate_result_id=sd.get("validation_result_id"),
                    candidate_timeframe=sd.get("validation_timeframe"),
                    book=row["book"] or "main", netted=bound.netted, exclude_trade_id=bound.trade_id,
                    routed_equity=plan.get("routed_equity_usd"), authorized_slice=plan["authorized_slice_usd"],
                    preflight=(bound.attempt, bound.terms), submitted_client=client_id if retry else None,
                )
                expected_plan = {**plan, "generation": current_plan["generation"]}
                matches, changed = sizing_plan_matches(current_plan, expected_plan)
                if structural_plan_revision(current_plan) != bound.pool_revision or not matches:
                    log.warning(
                        "[%s] Submission pool sizing drift rejected for %s: changed=%s",
                        bound.strategy_id, bound.trade_id, changed or ["pool_revision"],
                    )
                    raise ValueError("pool_sizing_changed")
                if time.monotonic() >= bound.expires_at:
                    raise ValueError("decision_expired")
            if retry:
                if conn.execute(
                    "SELECT 1 FROM portfolio_strict_acknowledgements WHERE trade_id=?", (bound.trade_id,)
                ).fetchone():
                    raise SubmissionPending("entry already acknowledged, reconciliation required")
                claimed = conn.execute(
                    """SELECT 1 FROM portfolio_strict_submissions WHERE trade_id=? AND account_tag=?
                       AND client_id=? AND units=? AND price_limit=? AND stop=? AND reserved_usd=?""",
                    (
                        bound.trade_id,
                        bound.account_tag,
                        client_id,
                        fmt(positive(units)),
                        fmt(positive(limit)),
                        fmt(bound.stop),
                        fmt(loss),
                    ),
                ).fetchone()
                if not claimed:
                    raise ValueError("submission_changed")
                return
            inserted = conn.execute(
                """INSERT INTO portfolio_strict_submissions
                   (trade_id,account_tag,client_id,decision_id,submitted_ms,asset,side,units,price_limit,stop,reserved_usd)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                (
                    bound.trade_id,
                    bound.account_tag,
                    client_id,
                    sd.get("portfolio_decision_id"),
                    time.time_ns() // 1_000_000,
                    bound.asset,
                    side,
                    fmt(positive(units)),
                    fmt(positive(limit)),
                    fmt(bound.stop),
                    fmt(loss),
                ),
            ).rowcount
            if not inserted:
                raise SubmissionPending("submission already claimed, reconciliation required")


def confirm_entry_leverage(bound: EntryBound) -> None:
    """Only a positive venue response can complete the claimed preflight."""
    with get_db_immediate(timeout_seconds=0.5) as conn:
        updated = conn.execute(
            """UPDATE portfolio_strict_preflights SET confirmed_ms=? WHERE trade_id=? AND attempt=? AND terms=?
               AND confirmed_ms IS NULL AND EXISTS (SELECT 1 FROM portfolio_strict_intents e
               WHERE e.trade_id=portfolio_strict_preflights.trade_id AND e.refused_ms IS NULL)""",
            (time.time_ns() // 1_000_000, bound.trade_id, bound.attempt, bound.terms),
        ).rowcount
        if not updated:
            raise SubmissionPending("leverage confirmation lost, reconcile before retrying")


class SubmissionPending(RuntimeError):
    """An existing submission is authoritative, including a missing reply."""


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
    from forven.portfolio.guards import open_rows, row_hold
    from forven.portfolio.protection import pending_charge, stop_price
    from forven.portfolio.confirmation import unresolved

    try:
        with get_db() as conn:
            db_rows = open_rows(conn)
            from forven.portfolio.book import kv
            from forven.price_snapshot import fresh_prices
            marks = fresh_prices(kv(conn, "daemon_state"))
            ticks=kv(conn,"forven:live_netting:last_sweep").get("resting_stop_ticks") or {}
            triggers = {}
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='live_netting_stops'").fetchone():
                triggers = {(v[0], v[1]):v[2] for v in conn.execute(
                    "SELECT coin,direction,price FROM live_netting_stops WHERE error IS NULL")}
        issue = row_hold(db_rows, exclude=excluded)
    except Exception as exc:
        log.warning("Portfolio budget: could not read open live trades: %s", exc)
        db_rows, issue = [], "book_unavailable"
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
        if not math.isfinite(notional):
            issue = "book_incomplete"
            continue
        stop = _coerce_non_negative_float(stop_price(sd))
        if stop:
            risk_usd = max(0.0, (entry - stop) * size * sign)
        else:
            stops_missing += 1
            risk_usd = notional * _BUDGET_NO_STOP_RISK_FRAC
        if row.get("claimed_risk") is not None and unresolved(row):
            try:
                pending_risk, pending_gross = pending_charge(row)
                risk_usd = max(risk_usd, float(pending_risk))
                notional = max(notional, float(pending_gross))
            except (ValueError, OverflowError):
                issue = "book_incomplete"
                continue
        if not math.isfinite(risk_usd) or not math.isfinite(notional):
            issue = "book_incomplete"
            continue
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
        mark = marks.get(asset_u)
        pending = unresolved(row)
        if pending and mark:
            mark = max(mark, entry) if sign > 0 else min(mark, entry)
        rows.append({
            "mark_price":mark, "units":size,
            "target_price":sd.get("take_profit_price"),
            "size_decimals":(ticks.get(asset_u) or {}).get("size_decimals"),
            "emergency_trigger":((ticks.get(asset_u) or {}).get("price") or triggers.get((asset_u,direction))) if (asset_u,direction) in triggers else None,
            "forward_risk_usd":max(risk_usd if pending else 0, sign*(mark-stop)*size) if mark and stop else None,
            "trade_id": str(row.get("id")), "asset": asset_u, "direction": direction,
            "strategy_id": row.get("strategy_id"), "notional_usd": notional,
            "margin_usd": margin, "risk_usd": risk_usd, "stop_price": stop,
            "group": group, "book": book_label,
        })
    if not math.isfinite(total_risk_usd):
        issue = "book_incomplete"
    return {
        "available": not issue, "reason": issue,
        "stress_error": issue or ("mark_missing" if any(not p["mark_price"] for p in rows) else None),
        # The no-stop estimate remains diagnostic only. Admission requires available.
        "total_risk_usd": total_risk_usd if issue in (None, "protection_unknown") else None,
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


def _loss_room(eq: float, *, required:bool) -> tuple[float,float]:
    from datetime import datetime as utc_datetime, timezone as utc_zone
    limits = _get_risk_limits()
    daily = kv_get(sim_kv_key("daily_risk"), {}) or {}
    start = _coerce_non_negative_float(daily.get("start_equity"))
    peak = _coerce_non_negative_float(_get_risk_state().get("high_water_mark"))
    if required and (not start or not peak or daily.get("date") != utc_datetime.now(utc_zone.utc).date().isoformat()):
        raise ValueError("current daily and peak equity required")
    return (eq - (1 - limits["daily_loss_limit"]) * (start or eq),
            eq - (1 - limits["max_drawdown"]) * max(eq,peak or eq))


def pool_view(equity: float | None, exposure: dict, settings: dict | None = None) -> dict:
    from forven import shared_pool
    from forven.portfolio import ownership
    from forven.portfolio.execution_view import recent

    view = shared_pool.pool_snapshot(equity, exposure, settings)
    if view["active"]:
        view["sender"] = "dedicated" if ownership.configured() == "pool" else "scanner"
        try:
            day, dd = _loss_room(float(equity), required=True)
            normal_used = view["normal_risk_used_usd"]
            if normal_used is None:
                raise ValueError("normal risk unavailable")
            normal_limits = {
                f"normal ({view.get('max_total_risk_pct', 5):g}%)": float(view["total_risk_limit_usd"]),
                "daily loss": float(day),
                "drawdown": float(dd),
            }
            name, limit = min(normal_limits.items(), key=lambda pair: pair[1])
            normal_room = round(limit - float(normal_used), 2)
            emerg_room = view.get("emergency_room_usd")
            if emerg_room is not None and float(emerg_room) < normal_room:
                name = f"emergency ({view.get('max_emergency_risk_pct', 10):g}%)"
            typical = view.get("typical_trade_risk_usd")
            room_trades = (
                max(0, int(max(0.0, normal_room) // float(typical)))
                if typical and float(typical) > 0 and view.get("stress_error") is None
                else None
            )
            view.update(
                limiting_budget=name,
                daily_room_usd=round(day, 2),
                drawdown_room_usd=round(dd, 2),
                normal_room_usd=normal_room,
                stress_room_usd=emerg_room,
                estimated_room_trades=room_trades,
            )
        except (TypeError, ValueError, KeyError, ArithmeticError):
            view.update(limiting_budget=None, normal_room_usd=None, stress_room_usd=None)
        try:
            with get_db_best_effort() as conn:
                view["decisions"] = recent(conn)
        except Exception:
            view["decisions"] = None
    return view


def check_live_portfolio_budget(
    asset: str, direction: str, *,
    add_risk_usd: float, add_notional_usd: float, equity: float | None = None,
    book: str | None = None, book_equity_usd: float | None = None,
    exclude_trade_ids: "set[str] | None" = None,
    leverage: float | None = None, require_mainnet: bool = False,
    bound: EntryBound | None = None,
    proposal: dict | None = None,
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
    wallet = None
    verified = {}
    book_label = str(book or "main").strip().lower() or "main"
    if require_mainnet:
        from forven.portfolio.book import kv

        if book_label == "master":
            return False, "portfolio budget: master reserve is not a trading wallet"
        try:
            with get_db_best_effort() as conn:
                conn.execute("BEGIN")
                settings = mainnet_limits(kv(conn, "forven:settings"))
                account = kv(conn, "daemon_state").get("exchange_account") or {}
                verified = verified_wallets(account)
                wallet = verified[book_label]
        except Exception:
            return False, "portfolio budget: verified mainnet wallet and settings required"
    else:
        settings = _load_risk_settings()
    exposure = live_portfolio_exposure(exclude_trade_ids=exclude_trade_ids)
    if not exposure["available"]:
        return False, f"portfolio budget: {exposure['reason']}. Reconcile positions before opening."
    if require_mainnet and (exposure["per_book"].keys() - (verified.keys() - {"master"})):
        return False, "portfolio budget: open exposure on an unverified wallet"
    if not bool(settings.get("live_portfolio_budget_enabled", True)):
        return True, "portfolio budget disabled"
    eq = _coerce_non_negative_float(equity) or _live_aggregate_equity()
    if not eq:
        return False, (
            "portfolio budget: account equity unavailable — refusing the live open "
            "(fail closed) until the daemon equity snapshot recovers"
        )
    asset_u = str(asset or "").strip().upper()
    direction = str(direction or "").strip().lower()
    sign = -1.0 if direction == "short" else 1.0
    add_risk = _coerce_non_negative_float(add_risk_usd)
    add_notional = _coerce_non_negative_float(add_notional_usd)
    if not asset_u or direction not in ("long", "short") or add_risk is None or add_notional is None:
        return False, "portfolio budget: invalid proposed exposure"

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
    if wallet or book_label != "main":
        book_eq = (
            float(wallet["accountValue"]) if wallet else
            _coerce_non_negative_float(book_equity_usd) or _book_equity_from_snapshot(book_label)
        )
        if not book_eq:
            return False, (
                f"book budget: the {book_label} wallet's balance is unavailable — refusing "
                "the live open (fail closed) until the wallet read recovers"
            )
        margin_pct = _budget_pct_setting(settings, "live_max_book_margin_pct")
        max_book_margin = margin_pct / 100.0 * book_eq
        book_margin = float((exposure["per_book"].get(book_label) or {}).get("margin_usd", 0.0))
        if wallet:
            # Do not count the same exposure twice or credit a projected close.
            book_margin = max(book_margin, float(wallet["totalMarginUsed"]))
        add_margin = add_notional / exchange_margin_leverage(leverage)
        if book_margin + add_margin > max_book_margin:
            return False, (
                f"book budget: the {book_label} wallet already ties up ${book_margin:,.0f} of margin; "
                f"this order needs ${add_margin:,.0f} more, above {margin_pct:g}% of its "
                f"${book_eq:,.0f} equity (${max_book_margin:,.0f}). Fund the {book_label} wallet "
                "or run fewer live strategies on this side"
            )

    from forven import shared_pool

    if shared_pool.pool_active(settings):
        # Shared-capital pool enforces 1% trade, 1% coin, 1.5% outage coin, 2.5% total,
        # daily room and drawdown room without hedge credit, alongside the mainnet backstops below.
        if exposure.get("stress_error"):
            return False, f"shared pool: {exposure['stress_error']}"
        try:
            _daily_lim_usd, _dd_lim_usd = _loss_room(eq,required=require_mainnet)
        except ValueError as error:
            return False,f"shared pool: {error}"
        _day_used_usd = _dd_used_usd = 0
        candidate = proposal
        if bound is not None:
            if not bound.exact_size:
                fits, why = shared_pool.check_order_floors(
                    units=bound.units, price=bound.reference, worst_price=bound.worst_price,
                    stop_price=bound.stop, side=direction, take_profit=bound.take_profit, settings=settings)
                if not fits:
                    return False, str(why)
            candidate = {"units":bound.units,"mark_price":bound.worst_price,"stop_price":bound.stop,
                         "target_price":bound.take_profit,"size_decimals":bound.decimals}
            add_risk = bound.adverse_risk
            add_notional = bound.valuation
        if candidate and not (bound and bound.exact_size):
            from forven.portfolio.shared_stress import exit_paths
            try:
                peers=[r for r in exposure["positions"] if r["asset"]==asset_u and r.get("book","main")==book_label]
                exit_paths([*peers,{**candidate,"direction":direction}],shared_pool._read_settings(settings))
            except (ValueError,KeyError,TypeError,ArithmeticError) as exc:
                return False,f"shared pool: {exc}"
        _pool_ok, _pool_why = shared_pool.check_pool_limits(
            asset=asset_u,
            direction=direction,
            add_risk_usd=add_risk,
            add_notional_usd=add_notional,
            equity_usd=eq,
            open_positions=exposure["positions"],
            candidate=candidate,
            daily_loss_used_usd=_day_used_usd,
            daily_loss_limit_usd=_daily_lim_usd,
            drawdown_used_usd=_dd_used_usd,
            drawdown_limit_usd=_dd_lim_usd,
            settings=settings,
        )
        if not _pool_ok:
            return False, _pool_why
        add_risk, add_notional = float(add_risk), float(add_notional)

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
        from forven import live_netting, shared_pool

        if shared_pool.pool_active():
            basis = float(shared_pool.sizing_amount(eq))
            cohort = live_cohort_ids()
            return basis, {
                "cohort_size": len(cohort) if cohort is not None else None,
                "account_equity_usd": round(eq, 2),
                "slice_usd": round(basis, 4),
                "allocator": "pool",
                "netting": True,
            }
        # NETTING-1: strategies share coins, so capital is divided into slots
        # taken only while a strategy is in a trade, not into one fixed share
        # per live strategy.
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


def admission_halt_reason(conn: sqlite3.Connection) -> str | None:
    """Check the operator and live account in the admission writer's snapshot.

    Never take the risk worker's lock while holding the database writer lock.
    The automatic protection preference is independent of an active halt.
    """
    with kv_read_scope(connection=conn):
        if is_system_paused():
            return "System paused by operator"
        recovery = kv_get("daemon_state", {})
        state = kv_get("risk_state", {})
        if not isinstance(recovery, dict) or not isinstance(state, dict):
            return "Live account risk state unavailable"
        if recovery.get("recovery_active"):
            return "Startup exchange recovery active"
        return _account_halt_reason(state)


def go_live_refusal(conn: sqlite3.Connection, strategy_id: str, candidate_weight: float | None = None) -> str | None:
    """Why ``strategy_id`` may not go live now, or None when it can.

    ``candidate_weight``: the share of normal size it will trade at (live
    probation's start size); full size when None.
    """
    if halt := admission_halt_reason(conn):
        return halt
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
    if any(isinstance(value, bool) or not _coerce_non_negative_float(value)
           for value in (size, price, *(() if stop_loss is None else (stop_loss,)))):
        return False, "live risk clamp needs a positive finite size, entry and stop"
    if cap is not None and (isinstance(cap, bool) or not _coerce_non_negative_float(cap)):
        return False, "live risk clamp needs a positive finite cap"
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
    shared_pool_snap = pool_view(eq if eq else None, exposure, settings)
    if shared_pool_snap["active"]:
        limits_pct["live_max_total_open_risk_pct"] = min(
            limits_pct["live_max_total_open_risk_pct"],
            float(shared_pool_snap["max_total_risk_pct"]),
        )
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
        "allocator": shared_pool_snap["allocator"],
        "shared_pool": shared_pool_snap,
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
        "available": exposure["available"],
        "unavailable_reason": exposure["reason"],
        "total_open_risk_usd": exposure["total_risk_usd"] if exposure["available"] else None,
        "total_open_risk_limit_usd": round(max_risk_usd, 2) if max_risk_usd else None,
        "total_open_risk_used_frac": (
            round(exposure["total_risk_usd"] / max_risk_usd, 4) if exposure["available"] and max_risk_usd else None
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
                if acc.get("exposure_verified", True) is not True:
                    return False, 0.0, "Cannot verify exchange margin. Reconcile before opening."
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
                    if not _pb_exposure["available"]:
                        return False, 0.0, f"Portfolio budget unavailable: {_pb_exposure['reason']}. Reconcile first."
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

        # Rule 1: Assets outside a known correlation group are treated as their
        # OWN singleton group (group == asset) so Rules 2-4 still apply — they no
        # longer bypass the per-asset and portfolio-budget gates (H5).
        if not group:
            group = asset

        # Rule 2: No duplicate positions on same asset
        if netting_on:
            from forven import live_netting, shared_pool

            _coin_blocked = live_netting.coin_block_reason(asset)
            if _coin_blocked:
                return False, 0.0, f"Live entry paused: {_coin_blocked}"
            if not shared_pool.pool_active(settings):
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

@contextmanager
def _position_writer() -> Iterator[sqlite3.Connection]:
    """Always acquire the position lock before entering SQLite's writer lock."""
    with _POSITION_LOCK, get_db_immediate(timeout_seconds=2) as conn:
        yield conn


def bind_position(
    create: Callable[[sqlite3.Connection], str],
    register_position: Callable[[str, sqlite3.Connection], None],
) -> str:
    from forven.portfolio import binding

    return binding.bind(create, register_position, _position_writer())


def register(
    trade_id: str, asset: str, direction: str, strategy: str,
    risk_pct: float, entry_price: float = 0.0,
    execution_type: str | None = None,
    book: str | None = None,
    *, _conn: sqlite3.Connection | None = None,
) -> None:
    """Record a newly opened position.

    execution_type scopes the position for can_open()'s concurrency / exposure
    checks (paper & simulation rows are isolated per session; live rows pool
    against the shared real wallet). book is the live direction sub-account
    label ("long"/"short"/"main") used for routing/reconciliation. When not
    supplied both are resolved from the owning trade row so every caller stamps
    them consistently.
    """
    if _conn is not None and not _conn.in_transaction:
        raise RuntimeError("registration requires an open transaction")
    with _POSITION_LOCK if _conn is None else nullcontext():
        with get_db() if _conn is None else nullcontext(_conn) as conn:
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
        strategy_id = t["strategy_id"] if "strategy_id" in t.keys() else None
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
                _sd.get("entry_finalization_state") in ("order_pending", "reconcile_required", "pending_reconciliation")
                or _sd.get("fill_persistence_failed")
                or (_sd.get("pending_open_reconcile") and conn.execute(
                    "SELECT 1 FROM portfolio_strict_preflights WHERE trade_id=?", (t["id"],),
                ).fetchone() is not None)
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
    seen: set[str] = set()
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
        if asset in seen:
            raise ValueError("Duplicate exchange asset. Wait for a complete wallet update.")
        seen.add(asset)
        if signed_size == 0:
            continue
        leverage_raw = position.get("leverage")
        if isinstance(leverage_raw, dict):
            leverage_value = leverage_raw.get("value")
        else:
            leverage_value = leverage_raw
        # Some position-only feeds omit price or leverage entirely. Supplied
        # but invalid terms may never silently become a zero entry or 1x margin.
        from forven.portfolio.sizing import positive

        entry = float(positive(position["entryPx"])) if "entryPx" in position else 0.0
        leverage = float(positive(leverage_value)) if "leverage" in position else 1.0
        normalized_positions.append(
            {
                "asset": asset,
                "size": abs(signed_size),
                "direction": "long" if signed_size > 0 else "short",
                "entry_price": entry,
                "leverage": leverage,
                "raw": position,
            }
        )
    return normalized_positions


def _snapshot_exchange_state(
    testnet: bool, *, open_orders: list[dict] | None = None, account_address: str | None = None,
    expected_wallet: tuple[bool, str] | None = None,
) -> dict[str, object]:
    from forven.exchange.hyperliquid import get_all_mids, get_open_orders, get_positions

    pos_kwargs = {"account_address": account_address} if account_address else {}
    if expected_wallet is not None:
        pos_kwargs["expected_wallet"] = expected_wallet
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
    incomplete = "Incomplete exchange orders. Wait for a complete wallet update."
    if not isinstance(resolved_open_orders, list):
        raise ValueError(incomplete)
    ids: set[str] = set()
    for order in resolved_open_orders:
        if not isinstance(order, dict):
            raise ValueError(incomplete)
        coin = order.get("coin") or order.get("asset")
        oid = order.get("oid") or order.get("order_id")
        if (not isinstance(coin, str) or not coin.strip() or type(oid) not in (str, int)
                or str(oid).strip().lower() in {"", "0", "none", "null"} or str(oid).strip() in ids):
            raise ValueError(incomplete)
        ids.add(str(oid).strip())

    price_map: dict[str, float] = {}
    try:
        mids = get_all_mids(testnet=testnet)
        if isinstance(mids, dict):
            price_map = {str(k).upper(): float(v) for k, v in mids.items()
                         if not isinstance(v, bool) and math.isfinite(float(v)) and float(v) > 0}
    except Exception:
        price_map = {}

    return {
        "raw_positions": list(hl_positions),
        "positions": normalized,
        "open_orders": list(resolved_open_orders),
        "price_map": price_map,
    }


def _get_reduce_only_orders_for_asset(open_orders: list[dict] | None, asset: str) -> list[dict]:
    from forven.portfolio.protection import reduces_only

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
        if not reduces_only(raw_order):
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
    expected_wallet: tuple[bool, str] | None = None,
) -> tuple[list[dict], list[dict]]:
    from forven.exchange.hyperliquid import cancel_order
    from forven.portfolio.protection import reduces_only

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
        if order_asset != normalized_asset or not reduces_only(order):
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
            if expected_wallet is not None:
                cancel_kwargs["expected_wallet"] = expected_wallet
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
    expected_wallet: tuple[bool, str] | None = None,
) -> list[dict]:
    if open_orders is None:
        try:
            from forven.exchange.hyperliquid import get_open_orders

            oo_kwargs = {"account_address": vault_address} if vault_address else {}
            if expected_wallet is not None:
                oo_kwargs["expected_wallet"] = expected_wallet
            open_orders = get_open_orders(testnet=testnet, **oo_kwargs)
        except Exception:
            open_orders = []
    cancelled, _ = _cancel_reduce_only_orders_for_asset(
        asset,
        testnet=testnet,
        open_orders=open_orders,
        vault_address=vault_address,
        only_oids=only_oids,
        expected_wallet=expected_wallet,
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


class _LotChanged(ValueError):
    """A close owner or newer lot makes the reconciliation snapshot obsolete."""


_LOT_FIELDS = (
    "asset", "direction", "book", "size", "fill_entry_price", "opened_at", "signal_data",
    "strategy_id", "strategy", "execution_type", "entry_price", "fill_exit_price", "source", "leverage",
)


def _lot_version(trade: dict) -> tuple:
    return tuple(trade[key] for key in _LOT_FIELDS)


def _refresh_signals(trade: dict) -> dict:
    from forven.portfolio import maker_close
    from forven.transition_evidence import result_object

    data = parse_trade_signal_data(trade["signal_data"])
    if ((not data and result_object(trade["signal_data"]) is None)
            or maker_close.KEY in data or maker_close.emergency_pending(data)):
        raise _LotChanged("Exit ownership unconfirmed")
    return dict(data)


def _commit_lot_refresh(
    conn: sqlite3.Connection, trade: dict, signals: dict, *, entry: float | None = None,
    size: float | None = None,
) -> None:
    """Compare the exact OPEN lot before applying only this refresh's fields.

    The wallet read and protection check can span venue calls. Keep them out
    of a write transaction and never replace a concurrent close or partial fill.
    """
    serialized = json.dumps(signals)
    changed = conn.execute(
        """UPDATE trades SET signal_data=?, entry_price=COALESCE(?,entry_price),
               fill_entry_price=COALESCE(?,fill_entry_price), size=COALESCE(?,size)
           WHERE id=? AND status='OPEN' AND asset IS ? AND direction IS ? AND book IS ?
           AND size IS ? AND fill_entry_price IS ? AND opened_at IS ? AND signal_data IS ?
           AND strategy_id IS ? AND strategy IS ? AND execution_type IS ?
           AND entry_price IS ? AND fill_exit_price IS ? AND source IS ? AND leverage IS ?""",
        (serialized, entry, entry, size, trade["id"], *_lot_version(trade)),
    )
    if changed.rowcount != 1:
        raise _LotChanged("Lot changed during reconciliation")
    trade["signal_data"] = serialized
    if entry is not None:
        trade.update(entry_price=entry, fill_entry_price=entry, size=size)


def _persist_trade_protection_metadata(
    conn: sqlite3.Connection, trade_id: str, protection: dict[str, object],
) -> None:
    normalized_trade_id = str(trade_id or "").strip()
    if not normalized_trade_id:
        return
    row = conn.execute(
        "SELECT * FROM trades WHERE id = ? AND status = 'OPEN'",
        (normalized_trade_id,),
    ).fetchone()
    if not row or _lot_version(dict(row)) != protection["lot_version"]:
        raise _LotChanged("Protection snapshot no longer matches the lot")
    trade_row = dict(row)
    signal_data = _refresh_signals(trade_row)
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

    _commit_lot_refresh(conn, trade_row, signal_data)


def _finalize_matched_open_trade(conn: sqlite3.Connection, trade: dict, position: dict) -> dict | None:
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

    signal_data = _refresh_signals(trade)
    if trade["direction"] != position["direction"] or trade["asset"] != position["asset"]:
        raise _LotChanged("Pending close or changed position")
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
    # A pre-existing legacy close may still need its stops observed. Only
    # attach protection metadata to the unchanged lot while it is pending.
    if signal_data.get("pending_close_reconcile") or signal_data.get("partial_closes"):
        raise _LotChanged("Cannot change the entry or quantity after an exit claim or partial close")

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

    _commit_lot_refresh(conn, trade, signal_data, entry=entry_price, size=position_size)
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
    expected_wallet: tuple[bool, str] | None = None,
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
        if expected_wallet is not None:
            stop_kwargs["expected_wallet"] = expected_wallet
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
        address = _norm_addr(books.book_address(book, settings=settings))
        # A missing short or deleted named wallet cannot be reconciled against master.
        if address is None and str(book).strip().lower() != books.LONG_BOOK:
            return _UNRESOLVABLE_ROUTE
        return address
    except Exception:
        return _UNRESOLVABLE_ROUTE


def _recover_exit_from_fills(
    asset: str,
    trade: dict,
    *,
    testnet: bool,
    account_address: str | None,
    expected_wallet: tuple[bool, str] | None = None,
) -> dict | None:
    """Recover the first complete, unambiguous exit for this account and lot."""
    asset_u = str(asset or "").strip().upper()
    direction = str(trade.get("direction") or "").strip().lower()
    if not asset_u or direction not in {"long", "short"}:
        return None
    try:
        target = float(trade["size"])
        opened = datetime.fromisoformat(str(trade.get("opened_at") or trade.get("created_at")))
        if opened.tzinfo is None:
            opened = opened.replace(tzinfo=timezone.utc)
        start_ms = int(opened.timestamp() * 1000)
    except (TypeError, ValueError, OverflowError, OSError, KeyError):
        return None
    if not math.isfinite(target) or target <= 0 or isinstance(trade["size"], bool):
        return None

    try:
        from forven.exchange.hyperliquid import get_user_fills
        fills = get_user_fills(
            testnet, account_address=account_address, start_time_ms=start_ms,
            **({"expected_wallet": expected_wallet} if expected_wallet else {}),
        )
    except Exception:
        return None
    end_ms = int(get_now().timestamp() * 1000)
    matched: list[tuple[int, dict]] = []
    if not isinstance(fills, list):
        return None
    for fill in fills:
        if not isinstance(fill, dict) or str(fill.get("coin") or "").strip().upper() != asset_u:
            continue
        action = " ".join(str(fill.get("dir")).lower().split())
        if action not in {f"close {direction}", "open long", "open short"}:
            continue
        try:
            timestamp = int(str(fill["time"]))
        except (KeyError, ValueError):
            return None
        if start_ms <= timestamp <= end_ms:
            matched.append((timestamp, fill))

    total = notional = 0.0
    fee: float | None = 0.0
    pnl: float | None = 0.0
    order_ids: list[str] = []
    seen: set[tuple] = set()
    # A later re-open and close must never contribute to this position.
    for timestamp, fill in sorted(matched, key=lambda item: item[0]):
        if str(fill["dir"]).strip().lower().startswith("open"):
            if total:
                return None  # A new entry breaks the chain of partial reductions.
            continue
        try:
            price = float(str(fill["px"]))
            size = float(str(fill["sz"]))
            if "startPosition" in fill:
                before = float(str(fill["startPosition"]))
                expected = (target - total) * (1 if direction == "long" else -1)
                if not math.isclose(before, expected, rel_tol=1e-10):
                    return None
        except (KeyError, ValueError, OverflowError):
            return None
        if not (0 < price < math.inf and 0 < size < math.inf):
            return None
        if fill.get("side") and fill["side"] != ("A" if direction == "long" else "B"):
            return None
        oid = str(fill.get("oid") or "").strip()
        tid = str(fill["tid"]).strip() if fill.get("tid") is not None else ""
        identity = (tid,) if tid else (timestamp, oid, price, size)
        if identity in seen:
            return None
        seen.add(identity)
        if oid and oid not in order_ids:
            order_ids.append(oid)
        total += size
        notional += price * size
        fee = _add_fill_amount(fee, fill.get("fee"))
        pnl = _add_fill_amount(pnl, fill.get("closedPnl"))
        if not math.isclose(total, target, rel_tol=1e-12):
            if total > target:
                return None
            continue
        if not 0 < notional / total < math.inf:
            return None
        return {
            "exit_price": notional / total,
            "fee_usd": fee,
            "closed_pnl": pnl,
            "closed_at": datetime.fromtimestamp(timestamp / 1000, tz=timezone.utc).isoformat(),
            "fill_count": len(seen),
            "recovered_size": total,
            "order_id": order_ids[0] if len(order_ids) == 1 else None,
            "order_ids": order_ids,
        }
    return None


def _add_fill_amount(total: float | None, value: object) -> float | None:
    """A missing fee or venue PnL is unknown for the entire group."""
    if total is None:
        return None
    try:
        result = total + float(str(value))
    except (ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def settle_verified_flat_trade(
    trade: dict, *, testnet: bool, account_address: str | None, close_reason: str,
    unique_lot: bool, expected_wallet: tuple[bool, str] | None = None,
) -> dict | None:
    """Flat proves closure. Only a complete lot can supply the execution price."""
    recovered = _recover_exit_from_fills(
        trade["asset"], trade, testnet=testnet, account_address=account_address, expected_wallet=expected_wallet,
    ) if unique_lot else None
    sd = parse_trade_signal_data(trade.get("signal_data"))
    extra = {}
    if sd.get("pending_close_reason"):
        extra["reconciled_close_reason"] = sd["pending_close_reason"]
    price = None
    if recovered:
        price = recovered["exit_price"]
        extra.update({
            "exit_recovered_from": "exchange_fill_ledger",
            "reconcile_filled_size": recovered["recovered_size"],
            "reconcile_fill_price": price,
            "reconcile_remaining_size": 0.0,
            "exit_fee_usd": recovered["fee_usd"],
            "exit_closed_pnl_exchange": recovered["closed_pnl"],
            "exit_fill_count": recovered["fill_count"],
        })
        if recovered["order_ids"]:
            extra["exit_exchange_order_id"] = recovered["order_id"]
            extra["exit_exchange_order_ids"] = recovered["order_ids"]
    elif trade.get("fill_exit_price") is not None:
        extra["unverified_exit_fill_price"] = trade["fill_exit_price"]
    # Check the exact lot under the writer lock after the network request.
    from forven.daemon import account_scope
    from forven.portfolio import maker_close
    from forven.trade_state import trade_close_batch

    snapshot = {key: trade[key] for key in _LOT_FIELDS if key in trade}
    with trade_close_batch() as batch:
        if expected_wallet is not None:
            wallet = _exit_wallet(account_address, testnet)
            if (testnet is not expected_wallet[0] or not expected_wallet[1] or wallet[:2] != expected_wallet
                    or _trade_routed_address(trade) != _norm_addr(account_address)
                    or sd.get("netting_account") not in (None, wallet[2])):
                return None
            maker_close.require_entry_owner(
                batch.connection, trade["id"], expected_wallet[1], testnet=testnet, scope_lookup=account_scope,
            )
        return close_trade_record(
            trade["id"], expected_open_fields=snapshot, only_if_open=True, batch=batch,
            exit_price=price, signal_exit_price=price, fill_exit_price=price,
            close_reason=close_reason, close_incomplete=not recovered,
            close_price_source="exchange_fill_ledger" if recovered else "unverified_exchange_exit",
            closed_at=recovered["closed_at"] if recovered else None, extra_signal_data=extra,
        )


def _reconcile_claims(testnet: bool, scope_address: str | None) -> tuple:
    """A route or active order change invalidates a concurrent wallet read.

    Only the original account and position owner may retire or repair a strict
    trade. Previously authorized orders cannot be inferred flat on a new wallet.
    """
    from forven import daemon
    from forven.exchange import hyperliquid as hl
    from forven.exchange.entry_guard import account_tag
    from forven.portfolio.confirmation import active_claims

    with get_db_best_effort() as conn:
        claims = active_claims(conn)
    scoped = tuple(row for row in claims if _trade_routed_address(row) == scope_address)
    if not scoped:
        return ()
    account = account_tag(scope_address or hl._configured_main_wallet())
    scope = daemon.account_scope(False)
    netted = scope_address is None and _live_netting_on()
    if (
        testnet
        or not account
        or not scope
        or any(
            row["account_tag"] != account
            or row["book"] != row["claimed_book"]
            or row["asset"] != row["claimed_asset"]
            or row["direction"] != row["claimed_side"]
            or row["netted"] != int(netted)
            for row in scoped
        )
    ):
        raise ValueError("Order wallet or position owner changed. Reconcile the original account.")
    return (account, scope, netted, scoped)


def _restore_matched_receipts(
    snapshot: dict, scope_address: str | None, netted: bool, *, lot_versions: dict[str, tuple] | None = None,
) -> list[str]:
    """No I/O at the venue. Replay only a locally acknowledged order and an independently matched wallet."""
    from forven import daemon, live_netting
    from forven.exchange import hyperliquid as hl
    from forven.exchange.entry_guard import account_tag
    from forven.portfolio.confirmation import restore, strict_ids, unresolved

    with get_db_best_effort() as conn:
        ids = strict_ids(conn)
        if not ids:
            return []
        rows = [
            dict(t)
            for t in conn.execute("SELECT * FROM trades WHERE status='OPEN' AND execution_type='live'")
        ]
    trades = [t for t in rows if _trade_routed_address(t) == scope_address]
    if not any(t["id"] in ids and unresolved(t) for t in trades):
        return []
    if lot_versions is not None and any(lot_versions.get(t["id"]) != _lot_version(t) for t in trades):
        return []
    route = account_tag(scope_address or hl._configured_main_wallet())
    scope = daemon.account_scope(False)
    netting_account = live_netting._stop_account(False) if netted else None
    with get_db_immediate(timeout_seconds=0.5) as conn:
        current = [
            dict(t)
            for t in conn.execute("SELECT * FROM trades WHERE status='OPEN' AND execution_type='live'")
        ]
        if rows != current:
            return []
        recovered = restore(
            conn,
            trades=trades,
            positions=snapshot["positions"],
            orders=snapshot["open_orders"],
            account_scope=scope,
            account_tag=route,
            netted=netted,
            netting_account=netting_account,
            now_ms=time.time_ns() // 1_000_000,
        )
        if lot_versions is not None:
            # Advance only to our own committed row. A subsequent writer must
            # still invalidate this pass, even on a newly recovered lot.
            for tid in recovered:
                current_lot = conn.execute("SELECT * FROM trades WHERE id=?", (tid,)).fetchone()
                lot_versions[tid] = _lot_version(dict(current_lot))
        return recovered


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
    scope_address = _norm_addr(account_address)
    try:
        wallet = _exit_wallet(account_address, testnet)
        expected_wallet = (testnet, wallet[1]) if wallet[1] else None
        before = _reconcile_claims(testnet, scope_address)
        with get_db_best_effort() as reader:
            lot_versions = {
                row["id"]: _lot_version(dict(row)) for row in reader.execute(
                    """SELECT *
                       FROM trades WHERE status='OPEN' AND execution_type='live'"""
                )
            }
        snapshot = _snapshot_exchange_state(
            testnet=testnet, open_orders=open_orders, account_address=account_address, expected_wallet=expected_wallet,
        )
        observed_ms = time.time_ns() // 1_000_000
        if (before != _reconcile_claims(testnet, scope_address)
                or wallet != _exit_wallet(account_address, testnet)
                or (expected_wallet and wallet[0] is not testnet)):
            raise ValueError("A live order or account changed during the wallet read. Retry reconciliation.")
    except Exception as e:
        # Tag connectivity/read failures so the daemon can distinguish "can't see
        # the exchange" (self-healing, must NOT latch an operator-required halt)
        # from a real DB-vs-exchange divergence. See daemon._is_reconcile_fetch_unavailable.
        return {
            "error": f"Could not fetch exchange positions: {e}",
            "error_kind": "fetch_unavailable",
        }

    netted = before[2] if before else scope_address is None and _live_netting_on()
    from forven.daemon import account_scope
    from forven.portfolio import maker_close
    from forven.portfolio.confirmation import strict_ids, unresolved
    from forven.portfolio.protection import working_order_issue

    # Issue a hold on additions after normal exit and protection handling.
    # Do not cancel unknown orders or prevent verified reductions.
    working_issue = None if testnet else working_order_issue(snapshot.get("open_orders"))
    recovered = []
    if not testnet:
        try:
            recovered = _restore_matched_receipts(snapshot, scope_address, netted, lot_versions=lot_versions)
        except Exception:
            # The regular reconciliation still owns protection and confirmed closes.
            log.warning("Could not restore a strict entry. Keeping its risk reserved.", exc_info=True)

    if netted:
        # NETTING-1: on a shared position a trade has no exchange position of its
        # own to be matched to, so the per-trade matcher below (ghost closes,
        # orphan adoption, per-trade stop repair) must not run. The engine checks
        # the net position per coin instead and never trades to correct it.
        from forven import live_netting

        try:
            result = live_netting.reconcile(snapshot, testnet=testnet)
            if working_issue:
                result["discrepancies"].append(working_issue)
                result["synced"] = False
            if recovered:
                result.setdefault("resolved_actions", []).extend(
                    {"type": "entry_receipt_recovered", "trade_id": tid} for tid in recovered
                )
            return result
        except Exception as e:
            return {"error": f"Netting reconcile failed: {e}"}

    normalized_positions = list(snapshot.get("positions") or [])
    open_orders = list(snapshot.get("open_orders") or [])
    price_map = dict(snapshot.get("price_map") or {})

    adopted_positions: list[dict] = []
    adoption_messages: list[str] = []
    resolved_actions: list[dict] = [
        {"type": "entry_receipt_recovered", "trade_id": tid} for tid in recovered
    ]
    discrepancies = []
    # Expected-state observations (e.g. local paper trades absent from the
    # exchange by design). Kept OUT of `discrepancies`: every consumer treats
    # a non-empty discrepancy list as "recovery needed" and blocks new entries,
    # so an informational entry here would freeze paper trading forever.
    informational: list[dict] = []
    ghost_trades: list[dict] = []
    verified_position_rows: list[dict] = []

    with get_db() as conn:
        db_trades = conn.execute("SELECT * FROM trades WHERE status = 'OPEN'").fetchall()
        db_trades = [dict(t) for t in db_trades]
        # SAFETY GUARD: only consider trades that route to THIS pass's account.
        # A trade in another sub-account is invisible here, so it can never be
        # mistaken for a ghost and auto-closed. With books disabled every trade
        # routes to None (master), so this is a no-op vs. the pre-books behavior.
        db_trades = [t for t in db_trades if _trade_routed_address(t) == scope_address]
        changed_lots = {
            t["id"] for t in db_trades if t["execution_type"] == "live"
            and lot_versions.get(t["id"]) != _lot_version(t)
        }
        # Even without strict preflight records, a previous exit binds the
        # remaining exposure to one wallet. Never adopt another wallet's
        # quantity, stops or empty snapshot as evidence about that residual.
        for trade in db_trades:
            if trade["execution_type"] != "live":
                continue
            data = parse_trade_signal_data(trade["signal_data"])
            try:
                maker_close.require_recorded_route(
                    data, wallet[1], testnet=testnet, book=trade["book"], scope_lookup=account_scope,
                )
            except ValueError:
                changed_lots.add(trade["id"])
            if any(data.get(key) not in (None, wallet[2]) for key in ("netting_account", "reconcile_account")):
                changed_lots.add(trade["id"])
        claimed = strict_ids(conn)
        outstanding = {t["id"] for t in db_trades if t["id"] in claimed and unresolved(t)}
        discrepancies.extend({
            "type": "entry_execution_unverified",
            "details": f"Trade {tid} has no matched order receipt. Its risk remains reserved.",
        } for tid in sorted(outstanding))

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
                    if trade["id"] not in outstanding and trade["id"] not in changed_lots:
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
                if matched_open_trade and matched_open_trade["id"] in changed_lots:
                    matched_open_trade = None
                if matched_open_trade and matched_open_trade["id"] in claimed:
                    # An aggregate position is never the source of a strict entry fill.
                    if matched_open_trade["id"] not in outstanding and (
                        matched_open_trade["direction"] != position["direction"]
                        or not math.isclose(float(matched_open_trade["size"]), float(position["size"]), rel_tol=1e-10)
                        or not math.isclose(float(matched_open_trade["fill_entry_price"]), float(position["entry_price"]), rel_tol=1e-9)
                    ):
                        discrepancies.append({
                            "type": "entry_execution_mismatch",
                            "details": f"Trade {matched_open_trade['id']} does not match its verified wallet position.",
                        })
                    elif matched_open_trade["id"] not in outstanding:
                        verified_position_rows.append(matched_open_trade)
                elif matched_open_trade:
                    try:
                        finalized_action = _finalize_matched_open_trade(conn, matched_open_trade, position)
                        if finalized_action:
                            conn.commit()  # Never queue a close writer behind stop placement I/O.
                            resolved_actions.append(finalized_action)
                    except _LotChanged:
                        changed_lots.add(matched_open_trade["id"])
                        matched_open_trade = None
                _repair_kwargs = {"account_address": account_address} if account_address else {}
                protection, open_orders = _repair_position_protection(
                    position,
                    matched_trade=matched_open_trade,
                    open_orders=open_orders,
                    price_map=price_map,
                    testnet=testnet,
                    expected_wallet=expected_wallet,
                    **_repair_kwargs,
                )
                if matched_open_trade and (
                    protection.get("placed_order_id")
                    or protection.get("placement_error")
                    or protection.get("stop_source")
                ):
                    try:
                        _persist_trade_protection_metadata(
                            conn, matched_open_trade["id"],
                            {**protection, "lot_version": _lot_version(matched_open_trade)},
                        )
                        conn.commit()
                    except _LotChanged:
                        changed_lots.add(matched_open_trade["id"])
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
                    expected_wallet=expected_wallet,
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
                    expected_wallet=expected_wallet,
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

    discrepancies.extend({
        "type": "lot_reconciliation_pending",
        "details": f"Trade {tid} changed or has a pending close. Verify its receipt and refresh the wallet.",
    } for tid in sorted(changed_lots))
    if verified_position_rows:
        # Timing is optional. Never hold a telemetry write lock during a venue request.
        from forven.portfolio.timeline import bracket_check

        try:
            with get_db_best_effort(0.01) as evidence:
                for verified in verified_position_rows:
                    bracket_check(evidence, verified, snapshot["open_orders"], observed_ms)
        except Exception:
            log.warning("First stop observation unavailable", exc_info=True)

    if ghost_trades:
        from forven.trade_payload import protection_ids

        for trade in ghost_trades:
            tid = str(trade.get("id") or "").strip()
            asset_key = str((trade or {}).get("asset") or "").strip().upper()
            trade_signal_data = parse_trade_signal_data(trade.get("signal_data"))
            close_reason = (
                "pending_close_reconcile_confirmed"
                if bool(trade_signal_data.get("pending_close_reconcile"))
                else "reconcile_missing_on_exchange"
            )
            closed = settle_verified_flat_trade(
                trade, testnet=testnet, account_address=account_address, close_reason=close_reason,
                unique_lot=sum(not is_local_only_paper_trade(t) for t in db_by_asset[asset_key]) == 1,
                expected_wallet=expected_wallet,
            )
            if closed and closed.get("updated"):
                release(str(tid))
                cancelled_orders, open_orders = _cancel_reduce_only_orders_for_asset(
                    asset_key,
                    testnet=testnet,
                    open_orders=open_orders,
                    vault_address=account_address,
                    only_oids=set(protection_ids(trade)),
                    expected_wallet=expected_wallet,
                )
                resolved_actions.append(
                    {
                        "type": "missing_on_exchange",
                        "trade_id": tid,
                        "asset": asset_key,
                        "action": "auto_closed",
                        "close_incomplete": closed["close_incomplete"],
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

    if working_issue:
        discrepancies.append(working_issue)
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
            return {"synced": False, "error": "Cannot verify the open trade routes. Retry reconciliation."}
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
        return {"synced": False, "error": "Cannot enumerate the trading wallets. Retry reconciliation."}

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
        synced = False
        log.warning("Could not verify all open trade routes after reconciliation", exc_info=True)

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
            if len(catchup_rows) != len(unresolved_ids):
                synced = False
            for _row in catchup_rows:
                _addr = _trade_routed_address(dict(_row))
                if _addr != _UNRESOLVABLE_ROUTE:
                    reresolved_addresses.add(_addr)
                else:
                    synced = False
        except Exception:
            synced = False
            log.warning("Could not recheck unreadable wallet routes", exc_info=True)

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


def _exit_wallet(vault: str | None, default_testnet: bool = True) -> tuple[bool | None, str, str]:
    """Capture both existing account-tag formats without persisting an address."""
    from forven.exchange import hyperliquid as hl
    from forven.exchange.entry_guard import account_tag
    from forven.portfolio.maker_close import netting_account_tag

    try:
        testnet = hl.resolve_configured_testnet(default_testnet)
        address = vault or hl._configured_main_wallet()
        return testnet, account_tag(address), netting_account_tag(address, testnet)
    except Exception:
        return None, "", ""


def _owns_emergency_lots(
    lots: list[dict], wallet: tuple[bool | None, str, str], conn: sqlite3.Connection,
) -> bool:
    from forven.daemon import account_scope
    from forven.portfolio import maker_close

    testnet, account, netting = wallet
    for lot in lots:
        maker_close.require_entry_owner(
            conn, lot["id"], account, testnet=testnet is not False, scope_lookup=account_scope,
        )
        signals = json.loads(lot["signal_data"] or "{}")
        if not isinstance(signals, dict) or any(
            signals.get(key) not in (None, netting) for key in ("netting_account", "reconcile_account")
        ):
            return False
        if maker_close.KEY in signals:
            claim = signals[maker_close.KEY]
            if (testnet is None or not account or not isinstance(claim, dict)
                    or claim.get("network") != ("testnet" if testnet else "mainnet") or claim.get("account") != account
                    or ("lot_identity" in claim and claim["lot_identity"] != maker_close.lot_identity(lot))
                    or claim.get("asset") != lot["asset"] or claim.get("book") != lot["book"]
                    or claim.get("entry") != lot["fill_entry_price"] or claim.get("lot") != lot["size"]
                    or claim.get("buy") is not (lot["direction"] == "short")
                    or claim.get("netting_account") != (signals.get("netting_account") or None)):
                return False
    return True


def close_all_positions() -> list[dict]:
    """Emergency position closure — used by kill-switch.

    Closes all open positions via HyperLiquid market orders.
    Returns list of closure results.
    """
    from forven.exchange.hyperliquid import close_position, get_positions

    from forven.emergency_ledger import BookExposure, position_snapshot
    from forven.execution_results import extract_filled_order_ids, parse_close_receipt

    results: list[dict] = []
    settlements: list[tuple[list[dict], float, dict, tuple, str | None, dict]] = []

    def report_gap(reason: str) -> None:
        log.error("Kill-switch verification incomplete: %s", reason)
        results.append({"error": reason, "close_pending": True})

    # The emergency exit must still run if the local ledger is unavailable.
    # Snapshot ids once so a concurrent new entry cannot inherit an older fill.
    try:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT * FROM trades "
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

        snapshots = {row["id"]: dict(row) for row in rows}
        positions_with_account: list[tuple[str, float, str | None, tuple]] = []
        for close_acct in close_accounts:
            try:
                wallet = _exit_wallet(close_acct)
                acct_kwargs = {"account_address": close_acct} if close_acct else {}
                if wallet[1]:
                    acct_kwargs["expected_wallet"] = wallet[:2]
                snap = get_positions(**acct_kwargs)
                if _exit_wallet(close_acct) != wallet:
                    raise ValueError("Account changed during position snapshot")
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
                    positions_with_account.append((*parsed, close_acct, wallet))

        for coin, szi, close_acct, wallet in positions_with_account:
            side = "sell" if szi > 0 else "buy"
            size = abs(szi)
            account_key = str(close_acct or "").strip().lower()
            local = exposure.get((account_key, coin.upper()), BookExposure())
            strategy_ids = local.strategy_ids
            strategy_id = _first_item(strategy_ids) if len(strategy_ids) == 1 else None
            lots = [snapshots[tid] for tid in local.trade_ids]
            # A changed wallet may still need emergency reduction. Its receipt
            # must never supersede another wallet's pending exit.
            try:
                with get_db() as conn:
                    owns_lots = _owns_emergency_lots(lots, wallet, conn) and _exit_wallet(close_acct) == wallet
            except Exception:
                owns_lots = False
            trade_ids = local.trade_ids if owns_lots else []
            versions = []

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
                    marker = mark_trade_pending_close_reconcile(
                        trade_id,
                        close_reason="kill_switch",
                        close_price_source="kill_switch_close",
                        requested_at=preclose_marked_at,
                        extra_signal_data={
                            "kill_switch_close_preclose_marked_at": preclose_marked_at,
                        },
                    )
                    original = snapshots[trade_id]
                    if not marker or not marker.get("updated") or (
                        marker.get("trade") and _lot_version(marker["trade"]) != _lot_version(original)
                    ):
                        local.uncertain = True
                    else:
                        version = dict(original)
                        if "signal_data" in marker:
                            version["signal_data"] = json.dumps(marker["signal_data"])
                        versions.append(version)
                except Exception as _premark_exc:
                    local.uncertain = True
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
                if _exit_wallet(close_acct) != wallet:
                    close_error = "emergency_wallet_changed"
                    break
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
                        coin, remaining_size, side, slippage_bps=slip_bps,
                        expected_wallet=wallet[:2], **close_kwargs,
                    )
                except Exception as exc:
                    # A lost IOC acknowledgement is not proof of zero fills.
                    # Leave the original marker for the account-bound sweep.
                    close_error = f"emergency_receipt_unverified:{type(exc).__name__}"
                    break
                else:
                    if isinstance(close_response, dict) and (
                        close_response.get("close_pending") or _exit_wallet(close_acct) != wallet
                        or close_response.get("close_account", wallet[1]) != wallet[1]
                        or close_response.get("close_testnet", wallet[0]) is not wallet[0]
                    ):
                        close_error = "emergency_receipt_unverified"
                        break
                    close_error = _close_result_error(close_response)
                    if close_error is not None:
                        from forven.portfolio import maker_close

                        if not maker_close.rejected(maker_close.single_status(close_response)) and not (
                            isinstance(close_response, dict) and close_response.get("ioc_rejected") is True
                        ):
                            break
                    if close_error is None:
                        # M8: a no-error response can still be a PARTIAL fill —
                        # roll the residual into the next, wider slippage tier
                        # rather than declaring success and stranding it.
                        receipt = parse_close_receipt(close_response, remaining_size)
                        if receipt.outcome == "unknown":
                            close_error = "emergency_quantity_unverified"
                            break
                        residual = receipt.residual_size
                        if receipt.filled_size:
                            response_ids = extract_filled_order_ids(close_response)
                            if len(response_ids) > 1 or any(oid in order_ids for oid in response_ids):
                                close_error = "conflicting_emergency_order"
                                break
                            order_ids.extend(response_ids)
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
            if close_error is None and (not owns_lots or not local.matches(szi)):
                close_error = "local_position_needs_reconciliation"
            if close_error is None:
                total = math.fsum(qty for qty, _ in fills)
                close_px = math.fsum((qty / total) * price for qty, price in fills)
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
                if versions:
                    settlements.append((versions, close_px, close_meta, wallet, close_acct, result_entry))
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

    from forven.trade_state import trade_close_batch

    for versions, exit_price, metadata, wallet, close_acct, result in settlements:
        try:
            with trade_close_batch() as batch:
                if (_exit_wallet(close_acct) != wallet
                        or not _owns_emergency_lots(versions, wallet, batch.connection)):
                    raise _LotChanged("Emergency fill owner changed")
                for lot in versions:
                    closed = close_trade_record(
                        lot["id"], batch=batch,
                        expected_open_fields={key: lot[key] for key in _LOT_FIELDS},
                        signal_exit_price=exit_price, exit_price=exit_price, fill_exit_price=exit_price,
                        close_reason="kill_switch", close_price_source="kill_switch_close",
                        extra_signal_data=metadata,
                    )
                    if not closed or not closed.get("updated"):
                        raise _LotChanged("Emergency fill no longer matches the original lots")
        except (ValueError, sqlite3.Error):
            result.update(error="Emergency fill needs local reconciliation", close_pending=True)
            continue
        for lot in versions:
            release(lot["id"])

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


def _account_halt_reason(state: dict) -> str | None:
    if state.get("kill_switch_active"):
        return "Kill-switch active — all trading halted until manual reset"
    if state.get("daily_loss_halt"):
        try:
            day = datetime.strptime(state["daily_loss_halt_date"], "%Y-%m-%d").date()
        except (KeyError, TypeError, ValueError):
            return "Daily loss halt date unavailable — check account risk"
        if day >= get_today():
            return "Daily loss limit reached — no new positions until tomorrow"
    return None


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
    if reason := _account_halt_reason(_get_live_risk_state()):
        return False, reason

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
