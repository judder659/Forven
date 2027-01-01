"""Forven Trading Daemon — data ingestion and hard-risk loop.

Responsibilities:
- Ingest live market prices (WS + fallback polling)
- Publish a shared price snapshot cache for scanner workers
- Enforce hard risk controls (kill-switch, daily-loss halt)
- Reconcile exchange/account state and emit heartbeats

Non-responsibilities:
- Strategy signal generation
- Strategy entry/exit decisions
- Scanner execution scheduling
"""

import asyncio
import hashlib
import json
import logging
import math
import os
import signal
import sqlite3
import sys
import threading
import time
import traceback
from collections.abc import Callable
from datetime import datetime, timezone
from uuid import uuid4

from forven.async_utils import spawn

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - non-Windows fallback
    msvcrt = None

from forven.service_lock import ServiceLock, read_service_pid
from forven.venue_activity import has_unsettled_exchange_activity
from forven.config import FORVEN_HOME, ensure_dirs, get_execution_mode
from forven.db import (
    get_db, init_runtime_db, kv_get, kv_read_scope, kv_set_best_effort, log_activity,
)
from forven.exchange.hyperliquid import (
    HyperLiquidFeed,
    _get_creds,
    get_account_value,
    get_all_mids,
    get_open_orders,
    get_positions,
    resolve_configured_testnet,
)
from forven.exchange.risk import (
    close_all_positions,
    get_risk_status,
    reconcile_all_books,
    sync_from_trades,
    update_equity,
)
from forven.market_cache import normalize_prices, publish_price_snapshot, publish_candle_snapshot
from forven.market_data import (
    fetch_market_candles,
    fetch_binance_prices,
    resolve_market_data_source,
    BinancePriceFeed,
    dataframe_to_ohlcv_rows,
)
from forven.runtime_health import compute_runtime_code_fingerprint, pid_exists
from forven.system_mode_policy import autonomous_runtime_allowed

log = logging.getLogger("forven.daemon")


def _get_testnet() -> bool:
    """Resolve HyperLiquid testnet preference, defaulting to the shared exchange helper."""
    def _truthy(value: object) -> bool:
        return str(value or "").strip().lower() in {"1", "true", "yes", "on", "y"}

    try:
        creds = _get_creds()
    except Exception:
        creds = None
    if isinstance(creds, dict):
        raw = creds.get("USE_TESTNET")
        if raw is not None and str(raw).strip():
            return _truthy(raw)

    try:
        settings = kv_get("forven:settings", {}) or {}
    except Exception:
        settings = {}
    if isinstance(settings, dict) and settings.get("hyperliquid_testnet") is not None:
        return _truthy(settings.get("hyperliquid_testnet"))

    return resolve_configured_testnet(default_testnet=True)


# Data/Risk loop config
_BASE_COINS = ["ETH", "BTC", "SOL"]


def _normalize_coin_symbol(value: object) -> str:
    raw = str(value or "").strip().upper()
    if not raw:
        return ""
    for separator in ("/", "-", "_"):
        if separator in raw:
            raw = raw.split(separator, 1)[0]
            break
    for suffix in ("USDT", "USD", "PERP"):
        if raw.endswith(suffix) and len(raw) > len(suffix):
            raw = raw[: -len(suffix)]
            break
    return raw.strip()


# The daemon loop asks for the active coins on every price tick and every feed
# poll. Reading them means two database queries (open trades, and a scan of the
# strategies table), and on a large install those took up to 35 s, run straight
# on the loop: every step that was waiting on the loop timed out with it
# (update_equity, get_account_value, liquidation_check; ~35 a day). The set
# changes rarely, so loop callers read a cached copy and a background task
# refreshes it in a worker thread.
ACTIVE_COINS_REFRESH_SECONDS = 30.0
_active_coins_lock = threading.Lock()
_active_coins_cache: list[str] | None = None
_active_coins_cached_at = 0.0


def _load_active_coins() -> list[str]:
    """Base coins plus assets from open trades and active strategies (database read)."""
    coins = set(_BASE_COINS)
    try:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT DISTINCT asset, symbol FROM trades WHERE status = 'OPEN'"
            ).fetchall()
        for row in rows:
            asset = _normalize_coin_symbol(row["asset"] or row["symbol"])
            if asset:
                coins.add(asset)
    except Exception:
        pass
    try:
        with get_db() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT symbol
                FROM strategies
                WHERE LOWER(COALESCE(stage, status, '')) LIKE 'paper%'
                   OR LOWER(COALESCE(stage, status, '')) LIKE 'live%'
                   OR LOWER(COALESCE(stage, status, '')) LIKE 'deploy%'
                   OR LOWER(COALESCE(status, '')) LIKE 'paper%'
                   OR LOWER(COALESCE(status, '')) LIKE 'live%'
                   OR LOWER(COALESCE(status, '')) LIKE 'deploy%'
                """
            ).fetchall()
        for row in rows:
            asset = _normalize_coin_symbol(row["symbol"] if hasattr(row, "keys") else row[0])
            if asset:
                coins.add(asset)
    except Exception:
        pass
    return sorted(coins)


def _reset_active_coins_cache() -> None:
    """Forget the cached coins (tests, fresh databases)."""
    global _active_coins_cache, _active_coins_cached_at
    with _active_coins_lock:
        _active_coins_cache = None
        _active_coins_cached_at = 0.0


def _refresh_active_coins() -> list[str]:
    """Re-read the active coins and store them. Call from a worker thread."""
    global _active_coins_cache, _active_coins_cached_at
    coins = _load_active_coins()
    with _active_coins_lock:
        _active_coins_cache = coins
        _active_coins_cached_at = time.monotonic()
    return list(coins)


def _active_coins() -> list[str]:
    """Return base coins plus assets from open trades and active strategies.

    Served from the cache whenever there is one, even a stale one: the daemon's
    refresher keeps it current, and a database read here would block the loop.
    Only the very first call (no cache yet) reads the database inline.
    """
    with _active_coins_lock:
        cached = _active_coins_cache
    if cached is not None:
        return list(cached)
    return _refresh_active_coins()


async def _active_coins_refresher() -> None:
    """Keep the active-coin cache current from a worker thread."""
    while not shutdown.is_set():
        try:
            await asyncio.to_thread(_refresh_active_coins)
        except Exception:
            log.debug("active coin refresh failed", exc_info=True)
        await asyncio.sleep(ACTIVE_COINS_REFRESH_SECONDS)


HEARTBEAT_INTERVAL = 300  # 5 minutes
PRICE_FALLBACK_POLL_INTERVAL = 15  # seconds
CANDLE_CACHE_REFRESH_INTERVAL = 90  # seconds
CANDLE_CACHE_BARS = 360
# H7: minimum seconds between liquidation-distance sweeps (bounds REST load on
# the shared account breaker since _run_tick is not itself interval-gated).
LIQ_CHECK_INTERVAL_SECONDS = 60
_LAST_LIQ_CHECK = [0.0]
# Resting-order mark watcher: minimum seconds between armed stop/TP checks (WS
# ticks can arrive many times per second; level checks don't need sub-second
# granularity) and the bounded time for a check + any resulting DB closes.
MARK_WATCH_MIN_INTERVAL_SECONDS = 1.0
MARK_WATCH_TIMEOUT_SECONDS = 15.0
_LAST_MARK_WATCH = [0.0]
# Netting engine shadow (forven.netting_shadow): records what a shared live
# account would hold and send. Off by default, sends no orders.
NETTING_SHADOW_INTERVAL_SECONDS = 60.0
NETTING_SHADOW_TIMEOUT_SECONDS = 20.0
_LAST_NETTING_SHADOW = [0.0]
# NETTING-1: the live netting engine's upkeep pass (books vs exchange per coin,
# disaster stops). Two exchange reads per pass, and only while the engine is on
# and has something to look after.
LIVE_NETTING_INTERVAL_SECONDS = 20.0
LIVE_NETTING_TIMEOUT_SECONDS = 30.0
_LAST_LIVE_NETTING = [0.0]
# KS-1: while the kill-switch is persisted-active, re-flatten any residual
# position on this cadence (a missed/partial/failed first flatten, a restart
# between state-persist and flatten, or a close timeout) instead of relying on
# the one-shot transition tick. Throttled so an unfillable position can't hot-loop.
KILL_REFLATTEN_INTERVAL_SECONDS = 60
_LAST_KILL_REFLATTEN = [0.0]
# Last-known-good per-account equity, used to ride out a transient sub-account
# read that returns 0/fails so the books-aggregate can't fake a drawdown and
# trip the kill-switch on a glitch (keyed by lowercased address; master="__master__").
_BOOK_EQUITY_CACHE: dict[str, float] = {}
_BOOK_CACHE_LOCK = threading.Lock()
_BOOK_CACHE_GENERATION = 0
_BOOK_CACHE_SCOPE: str | None = None
# PNL-2: guard the books-disabled fast path against a transient books_enabled()
# flip. Once books are confirmed ON, a single False read (e.g. a kv glitch) must
# not crater the aggregate to a master-only value and fake a drawdown; require
# books-off to persist for a few ticks before trusting the master-only path.
_LAST_BOOKS_ENABLED: bool = False
_BOOKS_DISABLED_STREAK: int = 0
_BOOKS_OFF_CONFIRM_TICKS: int = 3
# DRAIN-1: per-account CLEAN-zero streak. A read that SUCCEEDS (no exception) and
# reports ~0 equity is TRUTH — an operator draining/defunding a wallet — not a
# transient glitch. Substituting last-known-good forever keeps the aggregate
# inflated and the HWM high; when the cache finally clears (restart) the sudden
# drop computes a phantom drawdown and trips a false kill-switch. So after a few
# CONSECUTIVE clean-zero reads on an account that previously had funds we ACCEPT
# the zero, purge its cache entry, and signal the risk engine to re-baseline the
# step-down (a drain, not a loss). A raised/errored read never counts toward this
# streak (that stays on the last-known-good path); a positive read resets it.
# The streak requirement — not the magnitude — is what distinguishes a drain from
# a trading loss, so a genuine loss still flows through as drawdown.
_BOOK_CLEAN_ZERO_STREAK: dict[str, int] = {}
_BOOK_CLEAN_ZERO_CONFIRM_TICKS: int = 3


def clear_book_equity_cache() -> int:
    """DRAIN-1: purge the per-account last-known-good equity cache (and clean-zero
    streaks). The operator equity re-baseline action calls this so the documented
    recovery path fully resets the stale substitution state — otherwise a wallet
    the operator intentionally drained keeps getting its old balance substituted
    from cache, re-inflating the aggregate the operator just re-baselined away.
    Returns the number of cached account entries cleared."""
    global _BOOK_CACHE_GENERATION, _BOOK_CACHE_SCOPE
    with _BOOK_CACHE_LOCK:
        n = len(_BOOK_EQUITY_CACHE)
        _BOOK_EQUITY_CACHE.clear()
        _BOOK_CLEAN_ZERO_STREAK.clear()
        _BOOK_CACHE_SCOPE = None
        _BOOK_CACHE_GENERATION += 1
    if n:
        log.info("book equity: cleared %d cached last-known-good account entr%s (operator re-baseline)",
                 n, "y" if n == 1 else "ies")
    return n


def _env_float(name: str, default: float, minimum: float = 0.1) -> float:
    try:
        raw = os.getenv(name)
        if raw is None or not str(raw).strip():
            return max(minimum, float(default))
        return max(minimum, float(raw))
    except Exception:
        return max(minimum, float(default))


PRICE_SNAPSHOT_TIMEOUT_SECONDS = _env_float("FORVEN_DAEMON_PRICE_SNAPSHOT_TIMEOUT_SECONDS", 6)
RISK_ACCOUNT_TIMEOUT_SECONDS = _env_float("FORVEN_DAEMON_ACCOUNT_TIMEOUT_SECONDS", 10)
RISK_UPDATE_TIMEOUT_SECONDS = _env_float("FORVEN_DAEMON_RISK_UPDATE_TIMEOUT_SECONDS", 8)
# PER-ACCOUNT reconcile budget. reconcile_all_books runs one sequential pass per
# wallet (master + direction books + named wallets + any open-trade-routed
# account), each making several exchange round-trips — a fixed total budget
# sized for one wallet started "timing out" the moment the operator registered
# a second account, and 15 minutes of those false timeouts tripped the
# sustained-outage operator halt against a perfectly healthy exchange. See
# _reconcile_timeout_seconds for the account-count scaling.
RISK_RECONCILE_TIMEOUT_SECONDS = _env_float("FORVEN_DAEMON_RECONCILE_TIMEOUT_SECONDS", 20)


def _reconcile_timeout_seconds() -> float:
    """Total reconcile budget = per-account budget × (accounts + 1 headroom)."""
    accounts = 1
    try:
        from forven.exchange import books

        accounts = max(1, len(books.active_book_addresses()))
    except Exception:
        accounts = 1
    return RISK_RECONCILE_TIMEOUT_SECONDS * (accounts + 1)
# CR-2: a single transient reconcile error/timeout (testnet REST blip) must not
# freeze ALL new entries + flag 'requires operator'. Only escalate to a hard
# block after this many CONSECUTIVE errors; real discrepancies still block at once.
_RECONCILE_ERROR_ESCALATE_AFTER = int(_env_float("FORVEN_DAEMON_RECONCILE_ERROR_ESCALATE_AFTER", 3))
# After a transient error, retry on this short cadence instead of the full 600s.
_RECONCILE_ERROR_RETRY_SECONDS = _env_float("FORVEN_DAEMON_RECONCILE_ERROR_RETRY_SECONDS", 45)
# A pure CONNECTIVITY/read failure ("could not fetch exchange positions" — a 504
# burst tripping the breaker, a REST timeout) is NOT a divergence: we have no
# information about exchange state, so it must NOT latch an operator-required hard
# halt that freezes unattended trading on a transient testnet blip. While the
# exchange is unreachable, new live opens are already fail-closed per-call by
# can_open Rule 0c (it cannot verify margin) and existing positions keep their
# on-exchange protective stops, so a brief outage is safe to ride out silently.
# We only escalate to a hard halt + operator alert after a SUSTAINED outage,
# measured by ELAPSED TIME rather than a small consecutive-error count (the count
# is why a normal testnet 504 burst hard-halted overnight). This is the sole
# remaining outage detector after the breaker is made 504-tolerant (FIX 1b).
_RECONCILE_OUTAGE_ESCALATE_SECONDS = _env_float(
    "FORVEN_DAEMON_RECONCILE_OUTAGE_ESCALATE_SECONDS", 900
)
# Substrings that mark a reconcile error as a connectivity/read failure rather
# than a real DB-vs-exchange divergence.
_RECONCILE_CONNECTIVITY_MARKERS = (
    "could not fetch exchange positions",
    "circuit breaker",
    "gateway timeout",
    "bad gateway",
    "service unavailable",
    "timed out",
    "timeout",
    "connection",
    "temporarily unavailable",
    " 502",
    " 503",
    " 504",
)
RISK_CLOSE_TIMEOUT_SECONDS = _env_float("FORVEN_DAEMON_CLOSE_TIMEOUT_SECONDS", 20)
HEARTBEAT_SEND_TIMEOUT_SECONDS = _env_float("FORVEN_DAEMON_HEARTBEAT_TIMEOUT_SECONDS", 20)
FALLBACK_MIDS_TIMEOUT_SECONDS = _env_float("FORVEN_DAEMON_MIDS_TIMEOUT_SECONDS", 8)
CANDLE_FETCH_TIMEOUT_SECONDS = _env_float("FORVEN_DAEMON_CANDLE_TIMEOUT_SECONDS", 12)
SHUTDOWN_GRACE_SECONDS = _env_float("FORVEN_DAEMON_SHUTDOWN_GRACE_SECONDS", 5)

shutdown = asyncio.Event()
_daemon_service_lock: ServiceLock | None = None

# Lock byte offset — must NOT overlap with PID data at offset 0.
# On Windows, msvcrt.locking places a mandatory lock that prevents reads of the
# locked region. Offset 1024 keeps the PID readable by start_all.ps1.
_DAEMON_LOCK_BYTE_OFFSET = 1024
_task_warning_last_logged_at: dict[str, float] = {}
_TASK_WARNING_THROTTLE_SECONDS = 60.0


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_recovery_state() -> dict[str, object]:
    return {
        "recovery_active": False,
        "recovery_status": "idle",
        "recovery_started_at": None,
        "recovery_position_count": 0,
        "recovery_discrepancy_count": 0,
        "recovery_requires_operator": False,
        "recovery_batch_id": None,
        "recovery_summary": "",
        "recovery_open_order_count": 0,
        "recovery_last_checked_at": None,
        "recovery_network": None,
    }


def _set_recovery_state(state: dict, **updates) -> dict[str, object]:
    payload = _default_recovery_state()
    for key in payload:
        if key in state:
            payload[key] = state.get(key)
    payload.update(updates)
    for key, value in payload.items():
        state[key] = value
    return payload


def _recovery_hold(state: dict) -> bool:
    """A transient read error can change the status label without lifting a hold."""
    return bool(
        state.get("recovery_requires_operator")
        or state.get("recovery_discrepancy_count")
        or str(state.get("recovery_status") or "").strip().lower() in {"blocked", "error"}
    )


def _recorded_exchange_exposure(state: dict) -> bool:
    """Keep the last observed positions and orders until that route can be checked again."""
    return bool(state.get("recovery_position_count") or state.get("recovery_open_order_count"))


def _recovery_route_in_use(state: dict) -> bool:
    """Preserve the verified route for trades opened since the last reconciliation."""
    if _recovery_hold(state) or _recorded_exchange_exposure(state):
        return True
    if not (state.get("recovery_network") or state.get("last_reconcile_scope") or state.get("recovery_account_scope")):
        return False
    try:
        # During owner handoff this uses the writer's view of both the receipt
        # and new activity. A reservation may not have a trade or order ID yet.
        with kv_read_scope() as conn:
            return has_unsettled_exchange_activity(conn)
    except (sqlite3.Error, OSError):
        log.warning("Cannot check open trades. Retaining the previous exchange route.")
        return True


def _recovery_network_changed(state: dict, network: str) -> bool:
    prior = state.get("recovery_network")
    return bool(prior and prior != network and _recovery_route_in_use(state))


def _checked_reconciliation(recon: object, network: str) -> dict:
    """Require positive evidence of alignment before resolving a recovery gate."""
    if not isinstance(recon, dict):
        return {"error": "Reconciliation timed out or returned no data."}
    issues = recon.get("discrepancies")
    if isinstance(issues, list) and issues:
        # A confirmed discrepancy takes precedence over a simultaneous fetch
        # error. Do not let the transient retry path defer a real hold.
        return {**recon, "error": None, "synced": False}
    if recon.get("error"):
        return recon
    if "testnet" in recon and recon["testnet"] is not (network == "testnet"):
        return {"error": f"Reconciliation did not verify the selected {network} network.", "invalid": True}
    if recon.get("degraded") or recon.get("unreachable_books"):
        books = recon.get("unreachable_books")
        missing = ", ".join(map(str, books)) if isinstance(books, (list, tuple)) else ""
        return {
            "error": f"Partial reconciliation could not read {missing or 'all accounts'}.",
            "error_kind": "fetch_unavailable",
        }
    count = recon.get("exchange_open")
    if recon.get("synced") is not True or not isinstance(issues, list) or type(count) is not int or count < 0:
        return {"error": "Incomplete position reconciliation. Verify all accounts and retry.", "invalid": True}
    return recon


def _running_recovery_owner(state: dict) -> bool:
    """A sibling API or an external daemon may already own the risk loop."""
    from forven.runtime_health import read_daemon_lock_pid

    pid, started = state.get("pid"), state.get("start_ts")
    if (
        state.get("running") is not True or type(pid) is not int or pid <= 0
        or type(started) not in (int, float) or not math.isfinite(started) or started <= 0
    ):
        return False
    path = FORVEN_HOME / "daemon.lock"
    if read_daemon_lock_pid(path) != pid:
        return False
    # A saved PID can belong to the next process after a crash. Require the
    # original process generation as well as the OS lock, never a PID alone.
    import psutil

    try:
        process = psutil.Process(pid)
        return (
            process.create_time() <= started + 1.0 and process.is_running()
            and _is_daemon_lock_held(path) and read_daemon_lock_pid(path) == pid
        )
    except (OSError, psutil.Error, OverflowError, ValueError):
        return False


def _hold_until_reconciled(state: dict) -> bool:
    """Preserve the original reason, evidence and start time across handoffs."""
    if _recovery_hold(state) or state.get("recovery_status") == "checking":
        if state.get("recovery_active") is True:
            return False
        state["recovery_active"] = True
    else:
        _set_recovery_state(
            state,
            recovery_active=True,
            recovery_status="checking",
            recovery_started_at=_iso_now(),
            recovery_summary="Startup exchange reconcile pending — new entries blocked until the boot reconcile verifies the exchange.",
        )
    return True


def mark_boot_recovery_pending() -> None:
    """Close entry admission before bot recovery, API traffic or runtime dispatch.

    Multiple API workers and the runtime owner can arrive in either order.
    Serialize the decision with daemon writes. A healthy external daemon does
    not run a new boot reconcile just because another HTTP worker started.
    """
    from forven.db import kv_set, kv_write_scope

    with kv_write_scope():
        state = kv_get("daemon_state", {})
        if not isinstance(state, dict):
            raise RuntimeError("Invalid daemon recovery state. Review the database before restarting.")
        if not _recovery_hold(state) and state.get("recovery_status") != "checking" and _running_recovery_owner(state):
            return
        if not _hold_until_reconciled(state):
            return
        kv_set("daemon_state", state)
    log.info("BOOT-1: new entries blocked until startup recovery verifies the exchange.")


def clear_boot_recovery_pending(reason: str = "daemon_unavailable") -> None:
    """Release a simple checking stamp only in paper mode, never an operator hold."""
    from forven.db import kv_set, kv_write_scope

    # The mode label alone does not identify the exchange route. A graduated
    # strategy or an armed bot can still have a real wallet in global paper mode.
    if get_execution_mode() != "paper":
        log.error("Daemon unavailable. Live entries remain blocked until recovery is verified.")
        return
    try:
        credentials = _get_creds()
    except FileNotFoundError:
        credentials = None
    except Exception:
        log.error("Unable to read exchange credentials. Check permissions and restart the daemon.")
        return
    if credentials is not None and credentials != {"USE_TESTNET": "true"}:
        log.error("Daemon unavailable. Exchange entries remain blocked until recovery is verified.")
        return
    with kv_write_scope():
        state = kv_get("daemon_state", {})
        if not isinstance(state, dict) or _recovery_hold(state):
            return
        if (
            str(state.get("recovery_status") or "").strip().lower() != "checking"
            or not _unconfigured_paper_profile(state)
            or _running_recovery_owner(state)
        ):
            return
        _set_recovery_state(
            state,
            recovery_active=False,
            recovery_status=str(reason or "daemon_unavailable"),
            recovery_last_checked_at=_iso_now(),
            recovery_summary="Paper simulation available. Restart the daemon before using exchange entries.",
        )
        kv_set("daemon_state", state)
    log.info("BOOT-1: released paper startup-recovery gate (%s).", reason)


def publish_recovery_operator_state(
    state: dict, *, action_key: str = "exchange_recovery",
    write: Callable[[str, object], object] = kv_set_best_effort,
) -> dict[str, object]:
    recovery = _default_recovery_state()
    for key in recovery:
        recovery[key] = state.get(key, recovery[key])

    status = str(recovery.get("recovery_status") or "idle").strip().lower() or "idle"
    action_status = "ok"
    if status == "error":
        action_status = "fail"
    elif bool(recovery.get("recovery_active")) or bool(recovery.get("recovery_requires_operator")):
        action_status = "warn"

    summary = str(recovery.get("recovery_summary") or "").strip()
    if not summary:
        network = str(recovery.get("recovery_network") or "unknown")
        summary = f"Hyperliquid {network} recovery state is {status}."

    details = {
        "active": bool(recovery.get("recovery_active")),
        "status": status,
        "started_at": recovery.get("recovery_started_at"),
        "position_count": int(recovery.get("recovery_position_count", 0) or 0),
        "discrepancy_count": int(recovery.get("recovery_discrepancy_count", 0) or 0),
        "requires_operator": bool(recovery.get("recovery_requires_operator", False)),
        "batch_id": recovery.get("recovery_batch_id"),
        "summary": summary,
        "open_order_count": int(recovery.get("recovery_open_order_count", 0) or 0),
        "last_checked_at": recovery.get("recovery_last_checked_at"),
        "network": recovery.get("recovery_network"),
    }

    raw_state = kv_get("ops_manual_action_state", {}) or {}
    operator_state = raw_state if isinstance(raw_state, dict) else {}
    operator_state[str(action_key).strip() or "exchange_recovery"] = {
        "status": action_status,
        "summary": summary,
        "updated_at": _iso_now(),
        "details": details,
    }
    write("ops_manual_action_state", operator_state)
    return details


def store_daemon_state(state: dict) -> None:
    """Save recovery and its operator view inside the caller's KV writer."""
    from forven.db import kv_set

    kv_set("daemon_state", state)
    try:
        publish_recovery_operator_state(state, write=kv_set)
    except Exception:
        # The entry gate must still commit when only the summary is unavailable.
        log.warning("Could not refresh the operator recovery summary. Check Diagnostics.", exc_info=True)


def _replace_recovery(target: dict, source: dict) -> None:
    """Replace only recovery evidence. Keep live prices and worker health fresh."""
    for key in target.keys() | source.keys():
        if key.startswith(("recovery_", "last_reconcile")) or key == "reconciliation_issues":
            if key in source:
                target[key] = source[key]
            else:
                target.pop(key, None)


def _persist_daemon_state(state: dict) -> dict[str, object] | None:
    from forven.db import _is_sqlite_lock_error, kv_write_scope

    try:
        with kv_write_scope(timeout_seconds=0.25):
            stored = kv_get("daemon_state", {})
            if not isinstance(stored, dict):
                raise RuntimeError("Invalid recovery record. Check database health before resuming entries.")
            if stored.get("start_ts") and any(
                stored.get(key) != state.get(key) for key in ("pid", "start_ts", "running")
            ):
                # A late write from the outgoing worker must not resurrect it.
                return None
            if stored.get("recovery_operator_revision") != state.get("recovery_operator_revision"):
                # Manual decisions can arrive during a price tick, a slow venue
                # read, or even while the daemon waits for this writer lock.
                _replace_recovery(state, stored)
            store_daemon_state(state)
    except Exception as exc:
        if not _is_sqlite_lock_error(exc):
            raise
        log.warning("Skipping daemon status update due to SQLite lock contention")
        return None
    return state


def _network_label(testnet: bool) -> str:
    return "testnet" if bool(testnet) else "mainnet"


def _is_connectivity_error_text(text: object) -> bool:
    """True when an error string looks like a connectivity/read failure (not a
    DB-vs-exchange divergence)."""
    lowered = str(text or "").strip().lower()
    if not lowered:
        return False
    return any(marker in lowered for marker in _RECONCILE_CONNECTIVITY_MARKERS)


def _is_reconcile_fetch_unavailable(recon: object) -> bool:
    """Classify a reconcile result as a connectivity/read failure.

    Prefers the explicit error_kind tag stamped by reconcile_exchange_positions
    (error_kind='fetch_unavailable'); falls back to matching the error message so
    the daemon-constructed timeout/exception errors (which carry no tag) are also
    recognised. NEVER treats a result that carries real discrepancies as a fetch
    failure — a divergence must keep the immediate hard-halt path.
    """
    if not isinstance(recon, dict):
        return False
    if recon.get("discrepancies"):
        return False
    if str(recon.get("error_kind") or "").strip().lower() == "fetch_unavailable":
        return True
    return _is_connectivity_error_text(recon.get("error"))


def _seconds_since(iso_ts: object) -> float:
    """Elapsed seconds since an ISO-8601 timestamp; 0.0 if unparseable."""
    raw = str(iso_ts or "").strip()
    if not raw:
        return 0.0
    try:
        then = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return 0.0
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - then).total_seconds())


def _count_exchange_positions(payload: dict | None) -> int:
    if not isinstance(payload, dict):
        return 0
    count = 0
    for raw_position in payload.get("positions", []):
        position = raw_position.get("position", raw_position) if isinstance(raw_position, dict) else {}
        try:
            signed_size = float(position.get("szi", 0) or 0)
        except Exception:
            signed_size = 0.0
        if signed_size != 0:
            count += 1
    return count


def _count_sub_account_holdings(testnet: bool) -> tuple[int, int]:
    """Positions and open orders held on book/named sub-accounts (not the master).

    The startup summary used to read only the master wallet, so with direction
    books or named wallets on it reported "0 open orders" while the books held
    their stop orders. Best-effort: an unreadable account is skipped, since this
    only feeds the summary counts (reconcile reads every account on its own).
    """
    try:
        from forven.exchange import books

        addresses = {addr for _label, addr in books.active_book_addresses() if addr}
    except Exception:
        return 0, 0
    positions = 0
    orders = 0
    for addr in sorted(addresses):
        try:
            positions += _count_exchange_positions(get_positions(testnet=testnet, account_address=addr))
            payload = get_open_orders(testnet=testnet, account_address=addr)
            orders += len(payload) if isinstance(payload, list) else 0
        except Exception as exc:
            log.debug("Startup recovery: could not read sub-account %s: %s", addr, exc)
    return positions, orders


def _normalize_exchange_account_snapshot(
    account_snapshot: dict | None,
    *,
    testnet: bool,
    synced_at: str | None = None,
) -> dict[str, object] | None:
    if not isinstance(account_snapshot, dict):
        return None
    synced = str(synced_at or _iso_now())
    snapshot = {
        "accountValue": float(account_snapshot.get("accountValue", 0) or 0),
        "totalMarginUsed": float(account_snapshot.get("totalMarginUsed", 0) or 0),
        "totalNtlPos": float(account_snapshot.get("totalNtlPos", 0) or 0),
        "withdrawable": float(
            account_snapshot.get("withdrawable", account_snapshot.get("totalRawUsd", 0)) or 0
        ),
        "source": str(account_snapshot.get("source") or "exchange"),
        "network": _network_label(testnet),
        # A cached sub-account can stabilize risk monitoring, but cannot
        # establish current wallet room for an operator action.
        "degraded": account_snapshot.get("degraded", False) is not False,
        # BOOK-BUDGET-1: per-wallet equity breakdown ({label: usd}), when known.
        "books": dict(account_snapshot.get("books") or {}) if isinstance(account_snapshot.get("books"), dict) else {},
        "synced_at": synced,
    }
    if not testnet:
        from forven.portfolio.limits import wallet_evidence

        # A display default of zero is not a margin receipt. Keep the raw
        # per-wallet amounts from this tick, never the last-known-good cache.
        if snapshot["source"] == "exchange":
            receipt = wallet_evidence(account_snapshot)
            snapshot["entry_wallets"] = {"main": receipt}
            snapshot["exposure_verified"] = receipt is not None
        elif snapshot["source"] in {"books_only", "books_aggregate"}:
            snapshot["entry_wallets"] = account_snapshot.get("entry_wallets") or {}
    if account_snapshot.get("account_scope"):
        snapshot["account_scope"] = account_snapshot["account_scope"]
    return snapshot


def _persist_exchange_account_snapshot(
    state: dict,
    account_snapshot: dict | None,
    *,
    testnet: bool,
    synced_at: str | None = None,
) -> dict[str, object] | None:
    normalized = _normalize_exchange_account_snapshot(
        account_snapshot,
        testnet=testnet,
        synced_at=synced_at,
    )
    if not normalized:
        return None
    state["exchange_account"] = dict(normalized)
    account_equity = float(normalized.get("accountValue", 0) or 0)
    if account_equity > 0:
        state["account_equity"] = account_equity
    state["account_equity_synced_at"] = normalized.get("synced_at")
    return normalized


def _unconfigured_paper_profile(state: dict | None = None) -> bool:
    """Check local evidence before skipping an unavailable exchange account.

    Earlier installs saved a Testnet preference on first boot. New installs
    leave that value unset so they can use externally configured credentials.
    Neither case rules out an existing deployment or unresolved exposure.
    """
    if get_execution_mode() != "paper" or (state and _recorded_exchange_exposure(state)):
        return False
    from pathlib import Path
    from forven.exchange.hyperliquid import _get_creds_path

    try:
        settings = kv_get("forven:settings", {})
        preference = settings.get("hyperliquid_testnet")
        if (preference is not None and preference is not True) or any(settings.get(field) for field in (
            "hyperliquid_wallet", "hyperliquid_api_address", "hyperliquid_has_key",
            "live_books_enabled", "hyperliquid_long_book_address", "hyperliquid_short_book_address",
        )):
            return False
        secrets = kv_get("forven:settings:secrets", {})
        if not isinstance(secrets, dict) or secrets.get("hyperliquid_private_key"):
            return False
        if any(os.environ.get(field) for field in (
            "FORVEN_HL_WALLET_ADDRESS", "FORVEN_HL_API_KEY", "FORVEN_HL_API_SECRET", "FORVEN_HL_CREDS_PATH",
            "HL_WALLET_ADDRESS", "HL_API_KEY", "HL_API_SECRET",
        )):
            return False
        if os.environ.get("FORVEN_ALLOW_MAINNET", "").strip().lower() in {"1", "true", "yes", "on", "y"}:
            return False
        try:
            (Path(_get_creds_path()) / "settings.json").lstat()
        except FileNotFoundError:
            pass
        else:
            return False
        with kv_read_scope() as conn:
            if has_unsettled_exchange_activity(conn):
                return False
            exposure = conn.execute(
                """SELECT 1 FROM strategies WHERE stage='live_graduated' OR status='live_graduated'
                   UNION ALL SELECT 1 FROM bot_configs WHERE LOWER(TRIM(execution_mode))='live'
                   LIMIT 1"""
            ).fetchone()
        return exposure is None
    except Exception:
        # Unreadable local metadata cannot establish an unconfigured profile.
        return False


_UNCONFIRMED_LIVE_NETWORK = (
    "New entries are on hold. Select the active wallet's network explicitly. For an external wallet, "
    "set FORVEN_HL_USE_TESTNET to true for Testnet or false for Mainnet, then restart and verify reconciliation."
)


def live_network_unconfirmed(mode: str, credentials: dict | None = None) -> bool:
    """Never treat a legacy routing fallback as an operator's network choice."""
    if mode not in {"live", "mainnet"}:
        return False
    if credentials is None:
        try:
            credentials = _get_creds()
        except FileNotFoundError as exc:
            if str(exc).startswith("HyperLiquid credentials are not configured."):
                return False
            raise
    if not any(credentials.get(k) for k in ("HL_WALLET_ADDRESS", "HL_API_KEY", "HL_API_SECRET")):
        return False

    # The legacy reader maps every non-null, unrecognized Settings flag to
    # false. Verify the source value before trusting the resolved network.
    from forven.venue_activity import parse_testnet_choice

    choice = parse_testnet_choice(credentials.get("USE_TESTNET"))
    settings = kv_get("forven:settings", {})
    if not isinstance(settings, dict) or choice is None:
        return True
    raw = settings.get("hyperliquid_testnet")
    return raw is not None and parse_testnet_choice(raw) is not choice


def _exchange_credentials_status() -> tuple[bool, str | None]:
    try:
        credentials = _get_creds()
        if live_network_unconfirmed(get_execution_mode(), credentials):
            return False, _UNCONFIRMED_LIVE_NETWORK
    except Exception as exc:
        return False, str(exc)
    if credentials == {"USE_TESTNET": "true"} and _unconfigured_paper_profile():
        return False, "No Hyperliquid account configured."
    return True, None


def _is_pid_running(pid: int | None) -> bool:
    """Check whether a PID appears to still be alive."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        return pid_exists(pid)
    except Exception:
        return False


def _sweep_orphan_multiprocessing_workers() -> int:
    """Kill zombie multiprocessing spawn_main workers whose parent process is dead.

    Why: on Windows, taskkill /F or an unclean crash of a forven process does not terminate
    its `ProcessPoolExecutor` children (spawn-context workers). Those orphans hold open
    SQLite connections with pinned WAL reader snapshots, which blocks WAL checkpoint. The
    WAL file grows unbounded and writers eventually fail with "database is locked".

    Only an unambiguously dead parent, this checkout and an open handle
    on this profile's exact SQLite files establish ownership. An unavailable
    process snapshot or a generic Python worker is never sufficient.
    """
    try:
        import psutil  # type: ignore
    except ImportError:
        return 0

    from pathlib import Path

    from forven.config import FORVEN_DB

    killed = 0
    own_pid = os.getpid()
    checkout = Path(__file__).resolve().parent.parent
    db_path = FORVEN_DB.resolve()
    profile_files = {db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")}
    try:
        for proc in psutil.process_iter(["pid", "name", "ppid"]):
            try:
                info = proc.info
                pid = info.get("pid")
                if pid == own_pid:
                    continue
                name = (info.get("name") or "").lower()
                if not name.startswith("python"):
                    continue
                ppid = info.get("ppid")
                if not isinstance(ppid, int) or ppid <= 1 or psutil.pid_exists(ppid):
                    continue
                arguments = proc.cmdline()
                if "--multiprocessing-fork" not in arguments or not any(
                    "from multiprocessing.spawn import spawn_main" in arg for arg in arguments
                ):
                    continue
                if Path(proc.cwd()) != checkout:
                    continue
                if not any(Path(handle.path) in profile_files for handle in proc.open_files()):
                    continue
                if proc.ppid() != ppid or psutil.pid_exists(ppid):
                    continue
                proc.kill()
                killed += 1
                log.warning(
                    "Sweeper killed orphan mp worker PID %s (dead parent %s)",
                    pid, ppid,
                )
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            except Exception as err:
                log.debug("Sweeper could not inspect process: %s", err)
    except Exception as err:
        log.warning("Orphan mp sweeper failed: %s", err)
    return killed


def _is_daemon_lock_held(lock_path) -> bool:
    """Check whether the daemon singleton lock is currently held."""
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                return False
            except BlockingIOError:
                return True
        elif msvcrt is not None:
            try:
                os.lseek(fd, _DAEMON_LOCK_BYTE_OFFSET, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                acquired = True
                return False
            except (IOError, OSError):
                return True
        return False
    finally:
        if acquired:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:
                    os.lseek(fd, _DAEMON_LOCK_BYTE_OFFSET, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except Exception:
                pass
        try:
            os.close(fd)
        except Exception:
            pass


def get_daemon_lock_status() -> dict[str, object]:
    """Return singleton lock health for the daemon process."""
    current_pid = os.getpid()
    lock_path = FORVEN_HOME / "daemon.lock"
    supported = fcntl is not None or msvcrt is not None

    status = {
        "singleton_supported": supported,
        "singleton_enforced": supported,
        "lock_path": str(lock_path),
        "current_pid": current_pid,
        "held_by_current_process": bool(_daemon_service_lock is not None and _daemon_service_lock.held),
        "lock_held": False,
        "active_pid": None,
        "active_pid_running": False,
        "other_process_active": False,
        "stale_pid": None,
    }

    if not supported:
        status["reason"] = "file locking unavailable"
        return status

    ensure_dirs()
    if _daemon_service_lock is not None and _daemon_service_lock.held:
        status["lock_held"] = True
        status["active_pid"] = current_pid
        status["active_pid_running"] = True
        return status

    lock_held = _is_daemon_lock_held(lock_path)
    active_pid = read_service_pid(lock_path)
    active_pid_running = _is_pid_running(active_pid)

    status["lock_held"] = bool(lock_held)
    status["active_pid"] = active_pid
    status["active_pid_running"] = bool(active_pid_running)
    status["other_process_active"] = bool(lock_held)
    if active_pid and not active_pid_running and not lock_held:
        status["stale_pid"] = active_pid
        status["active_pid"] = None

    return status


def _coerce_bounded_int(value, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except Exception:
        parsed = int(default)
    return max(minimum, min(maximum, parsed))


def _runtime_candle_refresh_interval() -> int:
    settings = kv_get("forven:settings", {})
    payload = settings if isinstance(settings, dict) else {}
    return _coerce_bounded_int(
        payload.get("daemon_candle_cache_refresh_seconds"),
        CANDLE_CACHE_REFRESH_INTERVAL,
        15,
        3600,
    )


_STEP_CODE_DIR = os.path.dirname(os.path.abspath(__file__))
# Set while async_market_loop runs; names what blocks the loop when it stalls.
_LOOP_STALL_WATCHDOG = None


def _describe_stuck_step(started: dict) -> str:
    """Say where a timed-out step is, so the log line names the cause.

    A step that never got a worker thread waited for the pool; one that is
    running is named by the innermost frames of its thread (a database call,
    an exchange request, strategy code). Diagnostics only: never raises.
    """
    try:
        ident = started.get("ident")
        if ident is None:
            return "never started: no free worker thread"
        waited = max(0.0, float(started.get("at", 0.0)) - float(started.get("queued_at", 0.0)))
        frame = sys._current_frames().get(ident)
        if frame is None:
            return "finished as the timeout fired"
        if frame.f_code.co_name == "_worker" and frame.f_code.co_filename.replace("\\", "/").endswith(
            "concurrent/futures/thread.py"
        ):
            # The worker thread is back waiting for work: the step finished, but
            # the daemon loop was too busy to collect the result in time.
            watchdog = _LOOP_STALL_WATCHDOG
            blocked = (
                f"; last loop stall {watchdog.last_stall_seconds:.1f}s"
                if watchdog is not None and watchdog.stalls
                else ""
            )
            return f"step had finished; the daemon loop was blocked and late to collect it{blocked}"
        stack = traceback.extract_stack(frame)
        shown = list(reversed(stack[-3:]))
        # Library frames alone (ssl, sqlite3, threading) do not say which step
        # code made the call, so the innermost Forven frame is always named.
        ours = next((entry for entry in reversed(stack[:-3]) if _STEP_CODE_DIR in entry.filename), None)
        if ours is not None and not any(_STEP_CODE_DIR in entry.filename for entry in shown):
            shown.append(ours)
        where = " < ".join(f"{os.path.basename(entry.filename)}:{entry.lineno} {entry.name}" for entry in shown)
        queued = f"waited {waited:.1f}s for a thread, " if waited >= 0.5 else ""
        return f"{queued}still running at {where}"
    except Exception:
        return "position unknown"


async def _to_thread_with_timeout(task_name: str, timeout_seconds: float, fn, *args, **kwargs):
    """Run a sync function in a thread with bounded timeout."""
    timeout = max(0.1, float(timeout_seconds or 0.1))
    now = time.time()
    last_logged_at = float(_task_warning_last_logged_at.get(task_name, 0.0) or 0.0)
    should_log = (now - last_logged_at) >= _TASK_WARNING_THROTTLE_SECONDS
    started: dict = {"queued_at": time.monotonic()}

    def _call():
        started["at"] = time.monotonic()
        started["ident"] = threading.get_ident()
        return fn(*args, **kwargs)

    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_call),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        if should_log:
            _task_warning_last_logged_at[task_name] = now
            log.warning("%s timed out after %.1fs (%s)", task_name, timeout, _describe_stuck_step(started))
        return None
    except Exception as exc:
        if should_log:
            _task_warning_last_logged_at[task_name] = now
            log.warning("%s failed: %s", task_name, exc)
        return None


def _acquire_daemon_lock() -> bool:
    global _daemon_service_lock

    if _daemon_service_lock is not None and _daemon_service_lock.held:
        return False
    ensure_dirs()
    lock = ServiceLock(FORVEN_HOME / "daemon.lock", offset=_DAEMON_LOCK_BYTE_OFFSET)
    if not lock.try_acquire():
        return False
    _daemon_service_lock = lock
    return True


def _release_daemon_lock() -> None:
    global _daemon_service_lock

    lock, _daemon_service_lock = _daemon_service_lock, None
    if lock is not None:
        lock.release()


# --- Discord heartbeat ---


def send_heartbeat(state: dict, prices: dict):
    """Record daemon heartbeat locally without spamming Discord."""
    with get_db() as conn:
        open_c = conn.execute("SELECT COUNT(*) as c FROM trades WHERE status='OPEN'").fetchone()["c"]
        closed_c = conn.execute("SELECT COUNT(*) as c FROM trades WHERE status='CLOSED'").fetchone()["c"]

    sent_msg = ""
    try:
        from forven.strategies.sentiment import analyze_sentiment

        sent = analyze_sentiment()
        sent_msg = f"\nSentiment: {sent['composite']} ({sent['interpretation']}) | F&G: {sent['fng']['score']}"
        state["sentiment"] = sent
    except Exception as e:
        log.warning("Sentiment failed: %s", e)

    regime_msg = ""
    try:
        from forven.regime import detect_all_regimes

        regimes = detect_all_regimes()
        regime_parts = [f"{a}={r.regime}" for a, r in regimes.items()]
        regime_msg = f"\nRegime: {' | '.join(regime_parts)}"
    except Exception:
        pass

    uptime = int(time.time() - state.get("start_ts", time.time()))
    msg = (
        f"FORVEN HEARTBEAT — {datetime.now(timezone.utc).strftime('%H:%M UTC')}\n"
        f"Uptime: {uptime // 60}m | Ticks: {state.get('tick_count', 0)} | "
        f"Trades: {open_c} open, {closed_c} closed\n"
        f"BTC=${prices.get('BTC', '?'):,} ETH=${prices.get('ETH', '?'):,} SOL=${prices.get('SOL', '?'):,}"
        f"{sent_msg}{regime_msg}"
    )

    log_activity("info", "daemon", f"Heartbeat | ticks={state.get('tick_count', 0)} | open={open_c}", {"message": msg})


_WRONG_RECOVERY_WALLET = (
    "Cannot verify the wallet for this hold. Check the original account in Live Trades and reconcile again."
)


def _recovery_wallet_matches(state: dict, testnet: bool) -> bool:
    expected = state.get("recovery_account_scope")
    return expected is None or (bool(expected) and expected == account_scope(testnet))


def _begin_reconcile_read(state: dict) -> None:
    """Retire the old success receipt without forgetting which wallet has exposure."""
    previous = state.get("last_reconcile_scope")
    if previous and not state.get("recovery_account_scope") and _recovery_route_in_use(state):
        state["recovery_account_scope"] = previous
    state.pop("last_reconcile_scope", None)


def _record_reconcile_wallet(state: dict, testnet: bool, checked_scope: str | None, recon: dict) -> None:
    """A confirmed discrepancy belongs to a particular wallet just as a clean check does."""
    if not checked_scope or recon.get("testnet") is not testnet or checked_scope != account_scope(testnet):
        return
    if recon.get("discrepancies"):
        state["recovery_account_scope"] = checked_scope
    elif recon.get("synced") is True and not recon.get("error"):
        state["last_reconcile_scope"] = checked_scope


def run_startup_recovery_preflight(state: dict) -> dict[str, object]:
    """Verify exchange state before the daemon loop starts accepting new entries."""
    mode = str(get_execution_mode() or "paper").strip().lower()
    testnet = _get_testnet()
    network = _network_label(testnet)
    # Bind a successful reconciliation to the wallet observed on both
    # sides of the read. Display-only position refreshes cannot renew it.
    _begin_reconcile_read(state)
    checked_scope = account_scope(testnet)
    batch_id = f"startup-{uuid4().hex[:12]}"
    started_at = _iso_now()

    # CR-1 carry-forward: a genuine block (real divergence / sustained outage)
    # persisted across the restart must NOT be silently cleared if the FIRST boot
    # reconcile then hits a transient 504 — that would defeat CR-1. Capture it
    # before the "checking" overwrite below so the connectivity branches can
    # preserve it. ('exchange_unreachable'/'checking'/'ok'/'resolved' are NOT
    # genuine blocks.)
    prior_genuine_block = _recovery_hold(state)
    prior_network = state.get("recovery_network")
    creds_available, creds_error = _exchange_credentials_status()
    if not creds_available and creds_error == _UNCONFIRMED_LIVE_NETWORK:
        # No network was checked. Keep an existing hold/exposure bound to
        # its original network; never stamp a new hold with a guessed route.
        state["recovery_network_unconfirmed"] = True
        return _set_recovery_state(
            state, recovery_active=True, recovery_status="blocked", recovery_requires_operator=True,
            recovery_network=prior_network if _recovery_route_in_use(state) else None,
            recovery_summary=creds_error, recovery_last_checked_at=started_at,
        )
    state.pop("recovery_network_unconfirmed", None)
    if _recovery_network_changed(state, network):
        return _set_recovery_state(
            state, recovery_active=True, recovery_status="blocked", recovery_requires_operator=True,
            recovery_summary=f"Reconcile the outstanding {prior_network} hold before switching to {network}.",
            recovery_last_checked_at=started_at,
        )

    if not _recovery_wallet_matches(state, testnet):
        return _set_recovery_state(
            state, recovery_active=True, recovery_status="blocked", recovery_requires_operator=True,
            recovery_summary=_WRONG_RECOVERY_WALLET, recovery_last_checked_at=started_at,
        )

    _set_recovery_state(
        state,
        recovery_active=True,
        recovery_status="checking",
        recovery_started_at=started_at,
        recovery_position_count=state.get("recovery_position_count", 0),
        recovery_discrepancy_count=state.get("recovery_discrepancy_count", 0),
        recovery_requires_operator=prior_genuine_block,
        recovery_batch_id=batch_id,
        recovery_summary=f"Startup recovery check running against Hyperliquid {network}.",
        recovery_open_order_count=state.get("recovery_open_order_count", 0),
        recovery_last_checked_at=started_at,
        recovery_network=network,
    )

    if not creds_available:
        if mode == "paper" and not prior_genuine_block and _unconfigured_paper_profile(state):
            return _set_recovery_state(
                state,
                recovery_active=False,
                recovery_status="skipped_no_credentials",
                recovery_requires_operator=False,
                recovery_summary=(
                    f"Startup recovery skipped on Hyperliquid {network}: "
                    "credentials not configured for exchange-backed paper trading."
                ),
                recovery_last_checked_at=_iso_now(),
            )
        return _set_recovery_state(
            state,
            recovery_active=True,
            recovery_status="error",
            recovery_requires_operator=True,
            recovery_summary=(
                f"Startup recovery could not verify Hyperliquid {network}: "
                f"{creds_error or 'missing credentials'}"
            ),
            recovery_last_checked_at=_iso_now(),
        )

    try:
        positions_payload = get_positions(testnet=testnet)
        open_orders_payload = get_open_orders(testnet=testnet)
        account_snapshot = get_account_value(
            testnet=testnet,
            require_connection=mode in {"live", "mainnet"},
        )
        if not _recovery_wallet_matches(state, testnet):
            return _set_recovery_state(
                state, recovery_active=True, recovery_status="error", recovery_requires_operator=True,
                recovery_summary=_WRONG_RECOVERY_WALLET, recovery_last_checked_at=_iso_now(),
            )
        sync_from_trades()
        recon = reconcile_all_books(
            testnet=testnet,
            adopt_missing_in_sqlite=True,
            open_orders=open_orders_payload,
            recovery_batch_id=batch_id,
        )
        if testnet != _get_testnet():
            return _set_recovery_state(
                state, recovery_active=True, recovery_status="error", recovery_requires_operator=True,
                recovery_summary="Network changed during startup. Check the exchange network and reconcile again.",
                recovery_last_checked_at=_iso_now(),
            )
        if (not _recovery_wallet_matches(state, testnet)
                or (checked_scope and checked_scope != account_scope(testnet))):
            return _set_recovery_state(
                state, recovery_active=True, recovery_status="error", recovery_requires_operator=True,
                recovery_summary=_WRONG_RECOVERY_WALLET, recovery_last_checked_at=_iso_now(),
            )
        recon = _checked_reconciliation(recon, network)
        if isinstance(recon, dict) and int(recon.get("adopted_count", 0) or 0) > 0:
            sync_from_trades()
    except Exception as exc:
        # A transient connectivity error on the FIRST boot reconcile (e.g. a
        # testnet 504 burst that tripped the breaker) must NOT latch an
        # operator-required halt that survives the restart — new live opens are
        # already fail-closed per-call by can_open Rule 0c while the exchange is
        # unreachable, and the periodic reconcile will retry on the short cadence.
        # Only a genuine (non-connectivity) preflight error stays a hard halt.
        # A carried-forward genuine block is preserved (don't clear on a 504).
        if _is_connectivity_error_text(exc) and not prior_genuine_block:
            state["recovery_first_unreachable_at"] = _iso_now()
            return _set_recovery_state(
                state,
                recovery_active=False,
                recovery_status="exchange_unreachable",
                recovery_requires_operator=False,
                recovery_summary=(
                    f"Startup recovery cannot reach Hyperliquid {network} "
                    f"(transient, auto-retrying — no action needed): {exc}"
                ),
                recovery_last_checked_at=_iso_now(),
            )
        return _set_recovery_state(
            state,
            recovery_active=True,
            recovery_status="error",
            recovery_requires_operator=True,
            recovery_summary=f"Startup recovery failed on Hyperliquid {network}: {exc}",
            recovery_last_checked_at=_iso_now(),
        )

    position_count = _count_exchange_positions(positions_payload)
    open_order_count = len(open_orders_payload) if isinstance(open_orders_payload, list) else 0
    sub_positions, sub_orders = _count_sub_account_holdings(testnet)
    position_count += sub_positions
    open_order_count += sub_orders
    discrepancy_count = len(recon.get("discrepancies", []) or []) if isinstance(recon, dict) else 0
    summary = (
        f"Startup recovery checked Hyperliquid {network}: "
        f"{position_count} exchange positions, {open_order_count} open orders, "
        f"{discrepancy_count} discrepancies."
    )
    adopted_count = int(recon.get("adopted_count", 0) or 0) if isinstance(recon, dict) else 0
    if adopted_count > 0:
        summary = f"{summary} Adopted {adopted_count} exchange position(s) into local management."

    if isinstance(account_snapshot, dict):
        _persist_exchange_account_snapshot(
            state,
            account_snapshot,
            testnet=testnet,
            synced_at=_iso_now(),
        )

    if (
        isinstance(recon, dict)
        and recon.get("error")
        and _is_reconcile_fetch_unavailable(recon)
        and not prior_genuine_block
    ):
        # Boot-time connectivity failure: soft, self-healing — see the except
        # branch above. Don't latch a hard halt across the restart, but DO keep a
        # carried-forward genuine block (prior_genuine_block) intact.
        state["recovery_first_unreachable_at"] = _iso_now()
        return _set_recovery_state(
            state,
            recovery_active=False,
            recovery_status="exchange_unreachable",
            recovery_requires_operator=False,
            recovery_position_count=position_count,
            recovery_summary=(
                f"{summary} Exchange unreachable (transient, auto-retrying — no action needed)."
            ),
            recovery_open_order_count=open_order_count,
            recovery_last_checked_at=_iso_now(),
        )

    if not isinstance(recon, dict) or recon.get("error"):
        return _set_recovery_state(
            state,
            recovery_active=True,
            recovery_status="error",
            recovery_position_count=position_count,
            recovery_discrepancy_count=max(discrepancy_count, int(state.get("recovery_discrepancy_count") or 0)),
            recovery_requires_operator=True,
            recovery_summary=f"Reconciliation failed on {network}. New entries remain blocked. Check all accounts and retry.",
            recovery_open_order_count=open_order_count,
            recovery_last_checked_at=_iso_now(),
        )

    active = discrepancy_count > 0
    if not active:
        state.pop("recovery_account_scope", None)
    _record_reconcile_wallet(state, testnet, checked_scope, recon)
    return _set_recovery_state(
        state,
        recovery_active=active,
        recovery_status="blocked" if active else "ok",
        recovery_position_count=position_count,
        recovery_discrepancy_count=discrepancy_count,
        recovery_requires_operator=active,
        recovery_summary=(
            f"{summary} New entries remain blocked."
            if active
            else f"{summary} Exchange state is aligned for startup."
        ),
        recovery_open_order_count=open_order_count,
        recovery_last_checked_at=_iso_now(),
    )


def _update_recovery_state_from_reconcile(state: dict, recon: dict | None, *, source: str) -> None:
    network = str(state.get("recovery_network") or _network_label(_get_testnet()))
    checked_at = _iso_now()
    recon = _checked_reconciliation(recon, network)
    if recon.get("invalid"):
        _set_recovery_state(
            state, recovery_active=True, recovery_requires_operator=True, recovery_status="error",
            recovery_summary=f"{recon['error']} New entries remain blocked.", recovery_last_checked_at=checked_at,
        )
        return
    if recon.get("error"):
        # CR-2: distinguish a transient reconcile error from a real divergence.
        # Count consecutive errors; below the escalation threshold record a SOFT
        # 'error_transient' status that does NOT set recovery_active /
        # requires_operator (so new entries keep flowing). Only after N in a row
        # do we hard-block. _set_recovery_state carries prior recovery_active
        # forward, so a block from a genuine discrepancy is preserved.
        streak = int(state.get("recovery_error_streak", 0) or 0) + 1
        state["recovery_error_streak"] = streak

        # A pure CONNECTIVITY/read failure ("could not fetch exchange positions")
        # is NOT a divergence. Escalating it on a small consecutive-error COUNT is
        # exactly what hard-halted unattended trading on an ordinary testnet 504
        # burst. Keep it a SOFT, self-healing 'exchange_unreachable' state — do
        # NOT touch recovery_active/recovery_requires_operator (so any prior
        # genuine block is preserved, but a transient read failure never latches a
        # new one). New live opens stay fail-closed per-call via can_open Rule 0c,
        # and existing positions keep their on-exchange stops. Only after a
        # SUSTAINED outage (elapsed time, not count) do we raise a real hard halt
        # + operator alert.
        if _is_reconcile_fetch_unavailable(recon):
            first_unreachable_at = state.get("recovery_first_unreachable_at")
            if not first_unreachable_at:
                first_unreachable_at = checked_at
                state["recovery_first_unreachable_at"] = first_unreachable_at
            outage_seconds = _seconds_since(first_unreachable_at)
            if outage_seconds < _RECONCILE_OUTAGE_ESCALATE_SECONDS:
                _set_recovery_state(
                    state,
                    recovery_status="exchange_unreachable",
                    recovery_summary=(
                        f"{source.capitalize()} reconciliation cannot reach Hyperliquid "
                        f"{network} (transient, auto-retrying — no action needed): "
                        f"{recon.get('error')}"
                    ),
                    recovery_last_checked_at=checked_at,
                )
                return
            _set_recovery_state(
                state,
                recovery_active=True,
                recovery_status="error",
                recovery_requires_operator=True,
                recovery_summary=(
                    f"{source.capitalize()} reconciliation could not reach Hyperliquid "
                    f"{network} for {int(outage_seconds // 60)}m (sustained outage): "
                    f"{recon.get('error')}"
                ),
                recovery_last_checked_at=checked_at,
            )
            return

        # Non-connectivity error: keep the original CR-2 count-based escalation.
        if streak < _RECONCILE_ERROR_ESCALATE_AFTER:
            _set_recovery_state(
                state,
                recovery_status="error_transient",
                recovery_summary=(
                    f"{source.capitalize()} reconciliation error "
                    f"{streak}/{_RECONCILE_ERROR_ESCALATE_AFTER} on Hyperliquid {network} "
                    f"(transient, retrying): {recon.get('error')}"
                ),
                recovery_last_checked_at=checked_at,
            )
            return
        _set_recovery_state(
            state,
            recovery_active=True,
            recovery_status="error",
            recovery_requires_operator=True,
            recovery_summary=(
                f"{source.capitalize()} reconciliation failed {streak}x on Hyperliquid {network}: "
                f"{recon.get('error')}"
            ),
            recovery_last_checked_at=checked_at,
        )
        return

    # A clean reconcile (or a real discrepancy) clears the transient-error streak
    # and the sustained-outage timer.
    state["recovery_error_streak"] = 0
    state["recovery_first_unreachable_at"] = None
    discrepancy_count = len(recon.get("discrepancies", []) or [])
    position_count = recon.get("exchange_open", 0)
    if type(position_count) is not int or position_count < 0:
        position_count = 0
    if discrepancy_count > 0:
        _set_recovery_state(
            state,
            recovery_active=True,
            recovery_status="blocked",
            recovery_position_count=position_count,
            recovery_discrepancy_count=discrepancy_count,
            recovery_requires_operator=True,
            recovery_summary=(
                f"{source.capitalize()} reconciliation found {discrepancy_count} "
                f"discrepancies on Hyperliquid {network}; new entries remain blocked."
            ),
            recovery_last_checked_at=checked_at,
        )
        return

    state.pop("recovery_account_scope", None)
    state.pop("recovery_network_unconfirmed", None)
    next_status = "resolved" if state.get("recovery_active") else "ok"
    summary = (
        f"{source.capitalize()} reconciliation resolved exchange recovery on Hyperliquid {network}."
        if next_status == "resolved"
        else f"{source.capitalize()} reconciliation confirmed Hyperliquid {network} is aligned."
    )
    _set_recovery_state(
        state,
        recovery_active=False,
        recovery_status=next_status,
        recovery_position_count=position_count,
        recovery_discrepancy_count=0,
        recovery_requires_operator=False,
        recovery_summary=summary,
        recovery_last_checked_at=checked_at,
    )


def _equity_includes_master() -> bool:
    """Whether the master wallet counts toward the live equity basis (EQ-BASIS-1).

    Default False: with books enabled, only the direction sub-accounts hold
    at-risk capital."""
    try:
        settings = kv_get("forven:settings", {}) or {}
        if isinstance(settings, dict):
            return bool(settings.get("live_equity_include_master", False))
    except Exception:
        pass
    return False


def account_scope(testnet: bool) -> str | None:
    """Fingerprint the effective public wallet routing, never the signing credentials."""
    from forven.exchange import books, hyperliquid
    from forven.sim.clock import is_sim_active

    if is_sim_active():
        return None
    try:
        master = hyperliquid._configured_main_wallet().strip().lower()
        if not master:
            return None
        enabled = books.books_enabled()
        routes = sorted((str(label).strip().lower(), str(addr or master).strip().lower())
                        for label, addr in books.active_book_addresses())
        identity = [testnet, master, enabled, enabled and _equity_includes_master(), routes]
        return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    except Exception:
        return None


def _wallet_amount(value: object) -> float:
    """Only a finite explicit zero can advance the wallet drain counter."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("Missing wallet amount")
    amount = float(value)
    if not math.isfinite(amount) or amount < 0:
        raise ValueError("Invalid wallet amount")
    return amount


def _book_aware_account_value(testnet: bool = True) -> dict | None:
    """Account value for the GLOBAL risk cycle, aggregated across direction books.

    With books disabled this is just the master wallet (unchanged). With books
    enabled, capital is split across funded sub-accounts, so the drawdown /
    daily-loss kill-switch sums accountValue + margin across every book
    sub-account — otherwise a loss bleeding a sub-account would never trip the
    global switch. The master wallet is EXCLUDED by default (EQ-BASIS-1: trades
    can only touch the books, so master reserve funds are not at-risk capital);
    live_equity_include_master opts it back in.

    ROBUST to transient reads: a single sub-account whose accountValue read
    momentarily returns 0 / fails (a degraded read, or funds mid-transfer) must
    NOT shrink the aggregate — that previously faked a large drawdown and tripped
    the kill-switch, flattening live positions on a glitch. So each account's
    last-known-good value is substituted on a non-positive/failed read. A genuine
    positive-but-lower balance still flows through (real losses are still caught).
    If an account has never read successfully (no last-known) and reads
    non-positive, the aggregate is UNRELIABLE → return None so the risk cycle
    skips this tick rather than acting on incomplete data.
    """
    global _LAST_BOOKS_ENABLED, _BOOKS_DISABLED_STREAK, _BOOK_CACHE_GENERATION, _BOOK_CACHE_SCOPE
    drain_accepted = False  # DRAIN-1: a clean-zero streak purged an inflated cache this tick
    try:
        from forven.exchange import books

        scope = account_scope(testnet)
        if not books.books_enabled():
            # PNL-2: distinguish a transient books_enabled() flip from a genuine
            # operator disable. If books were recently confirmed ON, a brief
            # False read would crater equity to master-only (far below the
            # books-aggregate HWM) and trip the kill-switch on a glitch. Skip the
            # tick until books-off is confirmed for a few consecutive reads.
            _BOOKS_DISABLED_STREAK += 1
            if _LAST_BOOKS_ENABLED and _BOOKS_DISABLED_STREAK < _BOOKS_OFF_CONFIRM_TICKS:
                log.warning(
                    "book equity: books_enabled() read False after being enabled "
                    "(streak=%d/%d); skipping equity tick rather than cratering to "
                    "master-only",
                    _BOOKS_DISABLED_STREAK,
                    _BOOKS_OFF_CONFIRM_TICKS,
                )
                return None
            _LAST_BOOKS_ENABLED = False
            result = get_account_value(testnet=testnet)
            if scope != account_scope(testnet):
                return None
            if scope and isinstance(result, dict) and result.get("source") != "paper":
                return {**result, "account_scope": scope}
            return result

        _LAST_BOOKS_ENABLED = True
        _BOOKS_DISABLED_STREAK = 0

        # EQ-BASIS-1: with books enabled, live orders route ONLY to the direction
        # sub-accounts — the master wallet is reserve capital no trade can touch.
        # Counting it inflates every equity-denominated risk number (portfolio
        # budget, hard caps, drawdown/daily-loss base): a testnet master holding
        # ~$36k of mock funds swamped ~$600 of real trading capital in the books.
        # Default to books-only; live_equity_include_master opts the master back
        # in. The source label changes with the composition ("books_only" vs
        # "books_aggregate") so the risk engine's basis-change re-baseline
        # re-anchors the HWM / daily start instead of comparing across bases.
        # Stage changes locally. A reset or another completed read invalidates
        # this attempt without holding a lock across exchange calls.
        with _BOOK_CACHE_LOCK:
            generation = _BOOK_CACHE_GENERATION
            reuse = scope is not None and scope == _BOOK_CACHE_SCOPE
            balances = _BOOK_EQUITY_CACHE.copy() if reuse else {}
            streaks = _BOOK_CLEAN_ZERO_STREAK.copy() if reuse else {}
        include_master = _equity_includes_master()
        wallet_entries = list(books.active_book_addresses())
        # If the long book already uses the master, keep its trading label.
        # Adding a reserve alias first would hide the spendable long wallet.
        if include_master and not any(not addr for _, addr in wallet_entries):
            wallet_entries.insert(0, ("master", None))
        wallets: list[tuple[str, str | None]] = []
        seen: set[str] = set()
        for label, addr in wallet_entries:
            key = (str(addr).strip().lower() if addr else "")
            if key in seen:
                continue
            seen.add(key)
            wallets.append((str(label or "master").strip().lower(), addr))
        source_label = "books_aggregate" if include_master else "books_only"

        total_val = total_margin = total_ntl = 0.0
        unreliable = False
        # KS-CACHE-LOG (2026-06-29 false kill-switch): a stale/inflated value in
        # _BOOK_EQUITY_CACHE silently poisoned the aggregate for hours because the
        # substitution path was debug-only. Track per-wallet provenance and emit a
        # LOUD, DURABLE (api.log) evidence line whenever any wallet falls back to
        # cache or a read fails — so a recurrence can be diagnosed live, BEFORE the
        # operator restarts (which wipes this in-memory cache and the evidence).
        substituted = False
        read_failed = False
        breakdown: list[str] = []
        # BOOK-BUDGET-1: per-wallet balances ride the snapshot (label -> equity)
        # so the per-book budget gate and the risk page can see each wallet's
        # capacity without extra exchange round-trips.
        books_equity: dict[str, float] = {}
        entry_wallets: dict[str, dict[str, str] | None] = {}
        for label, addr in wallets:
            key = (str(addr).strip().lower() if addr else "__master__")
            slot = label if addr else "__master__"
            kwargs = {"account_address": addr} if addr else {}
            raised = False
            err_reason = ""
            try:
                # EQ-BASIS-4: require a REAL exchange read for every wallet slot.
                # Without this, a transient client/breaker failure while the
                # execution mode is "paper" returns the daemon's OWN bookkeeping
                # (get_account_value's paper fallback: daily.current_equity →
                # daemon.account_equity) as if it were this wallet's balance — a
                # self-referential feedback loop that grew the aggregate by one
                # books-worth per tick (55 x $665.79 = the $36.6k phantom equity)
                # and can compound without bound. A failed read must RAISE and
                # ride the last-known-good / unreliable paths below instead.
                acc = get_account_value(testnet=testnet, require_connection=True, **kwargs)
                if not isinstance(acc, dict) or acc.get("degraded", False) is not False or acc.get("source") == "paper":
                    raise ValueError("Unverified wallet response")
                if not testnet:
                    from forven.portfolio.limits import wallet_evidence

                    entry_wallets[label] = wallet_evidence(acc)
                val = _wallet_amount(acc.get("accountValue"))
                margin = _wallet_amount(acc.get("totalMarginUsed", 0))
                notional = _wallet_amount(acc.get("totalNtlPos", 0))
            except Exception as exc:
                acc, val, raised = None, 0.0, True
                err_reason = type(exc).__name__
            if val > 0:
                balances[key] = val  # last-known-good
                streaks.pop(key, None)  # DRAIN-1: real funds -> reset streak
                total_val += val
                books_equity[label] = round(val, 2)
                breakdown.append(f"{slot}=${val:,.2f}(live)")
                total_margin += margin
                total_ntl += notional
            else:
                if raised:
                    read_failed = True
                cached = balances.get(key)
                # DRAIN-1: a read that SUCCEEDED and reports ~0 is a CLEAN zero
                # (truth), not a transient glitch. Track a consecutive-clean-zero
                # streak per account; a raised/errored read is NOT clean and never
                # advances (or resets) it — that path keeps riding last-known-good.
                clean_zero = (not raised)
                if clean_zero:
                    zstreak = streaks.get(key, 0) + 1
                    streaks[key] = zstreak
                else:
                    zstreak = streaks.get(key, 0)
                if (
                    cached is not None and cached > 0
                    and clean_zero
                    and zstreak >= _BOOK_CLEAN_ZERO_CONFIRM_TICKS
                ):
                    # Confirmed drain: the exchange has reported ~0 for this account
                    # cleanly N times running. Accept the zero, PURGE the stale
                    # last-known-good so it stops inflating the aggregate, and flag
                    # the tick so the risk engine re-baselines the step-down instead
                    # of counting an operator drain as a drawdown (see update_equity's
                    # rebaseline hook). A raised read never reaches here.
                    balances.pop(key, None)
                    streaks.pop(key, None)
                    drain_accepted = True
                    books_equity[label] = 0.0
                    breakdown.append(f"{slot}=$0(DRAINED,{zstreak} clean reads)")
                    log.warning(
                        "book equity: ACCEPTED clean-zero DRAIN for %s after %d "
                        "consecutive clean reads — purged cached $%.2f; re-baselining "
                        "the equity step-down (operator drain, not a drawdown)",
                        slot, zstreak, cached,
                    )
                elif cached is not None and cached > 0:
                    # Had funds before, now reads 0/failed but not yet a confirmed
                    # drain => transient glitch (or a drain still building its
                    # streak). Substitute last-known-good so it can't fake a drawdown.
                    total_val += cached
                    books_equity[label] = round(float(cached), 2)
                    substituted = True
                    _zsuffix = f", clean-zero streak {zstreak}/{_BOOK_CLEAN_ZERO_CONFIRM_TICKS}" if clean_zero else ""
                    breakdown.append(f"{slot}=${cached:,.2f}(CACHED{_zsuffix})")
                    log.warning(
                        "book equity: SUBSTITUTED cached $%.2f for %s (live read %s%s) — "
                        "stale cache can poison the aggregate",
                        cached, slot, err_reason or "returned 0/non-positive", _zsuffix,
                    )
                elif raised:
                    # Read ERRORED with no history => genuinely unknown; skip tick.
                    unreliable = True
                    breakdown.append(f"{slot}=ERR({err_reason})")
                else:
                    # else: read returned 0 with no history => a legitimately EMPTY
                    # account (e.g. master drained, all capital in the sub-accounts).
                    # Count it as $0 — do NOT mark unreliable, or the daemon could
                    # never compute equity for a valid empty-master config. No cache
                    # to purge, so the clean-zero streak just harmlessly accrues.
                    breakdown.append(f"{slot}=$0(empty)")
        if unreliable or total_val <= 0 or not all(map(math.isfinite, (total_val, total_margin, total_ntl))):
            log.warning(
                "book-aware equity read incomplete/unreliable this tick; skipping risk update [%s]",
                ", ".join(breakdown) or "no accounts",
            )
            return None
        if scope != account_scope(testnet):
            return None
        if scope is not None:
            with _BOOK_CACHE_LOCK:
                if generation != _BOOK_CACHE_GENERATION:
                    return None
                _BOOK_CACHE_SCOPE = scope
                _BOOK_EQUITY_CACHE.clear()
                _BOOK_EQUITY_CACHE.update(balances)
                _BOOK_CLEAN_ZERO_STREAK.clear()
                _BOOK_CLEAN_ZERO_STREAK.update(streaks)
                _BOOK_CACHE_GENERATION += 1
        if substituted or read_failed:
            log.warning(
                "book-aware equity used DEGRADED reads: total=$%.2f source=%s [%s]",
                total_val, source_label, ", ".join(breakdown),
            )
        return {
            "accountValue": total_val,
            "account_scope": scope,
            "totalMarginUsed": total_margin,
            "totalNtlPos": total_ntl,
            "totalRawUsd": total_val,
            "source": source_label,
            "books": books_equity,
            **({"entry_wallets": entry_wallets} if not testnet else {}),
            # DRAIN-1: signals update_equity to re-baseline the (lower) step-down
            # instead of computing a drawdown against the pre-drain HWM.
            "drain_accepted": drain_accepted,
            # HALT-CONFIRM-2: a tick built on substituted/failed reads may still
            # update equity, but it must never CONFIRM a halt latch — the
            # 2026-07-28 false halt was confirmed 3-for-3 inside one 429 storm.
            "degraded": bool(substituted or read_failed),
        }
    except Exception:
        # Hard failure: skip rather than fall back to a master-only value that
        # would itself look like a huge drawdown when books hold most of the capital.
        return None


def _check_liquidation_distances() -> dict:
    """H7: warn the operator when any OPEN position drifts toward liquidation.

    The only margin gate today is at OPEN time (80%); nothing watches an open
    position's distance to its liquidation price. This sweeps every account
    (master + direction sub-accounts) each tick and alerts (throttled via the
    notification cooldown) at warn / critical distance thresholds. Best-effort —
    never raises into the risk loop.

    Also returns a compact {"ASSET:direction": {...}} snapshot of the exchange's
    reported mark / unrealized PnL / entry for every open position, so the live
    session view can show the authoritative exchange P&L without issuing its own
    (WS-starving) exchange call — it reuses the positions this sweep already fetches.
    Returns {} on any failure.
    """
    snapshot: dict[str, dict] = {}
    try:
        from forven.db import kv_get
        from forven.exchange import books
        from forven.exchange.hyperliquid import get_all_mids, get_positions
        from forven.notifications import emit_notification

        s = kv_get("forven:settings", {}) or {}
        try:
            warn_pct = max(0.0, float(s.get("liq_distance_warn_pct", 15)) / 100.0)
            crit_pct = max(0.0, float(s.get("liq_distance_critical_pct", 7)) / 100.0)
        except Exception:
            warn_pct, crit_pct = 0.15, 0.07

        accounts: list[tuple[str | None, str]] = [(None, "master")]
        try:
            if books.books_enabled():
                for label, addr in books.active_book_addresses():
                    accounts.append((addr, label))
        except Exception:
            pass

        testnet = _get_testnet()
        seen: set[str] = set()
        for addr, label in accounts:
            key = str(addr or "").strip().lower()
            if key in seen:
                continue
            seen.add(key)
            try:
                data = get_positions(testnet=testnet, **({"account_address": addr} if addr else {}))
                mids = get_all_mids(testnet=testnet)
            except Exception:
                continue
            for p in (data.get("positions", []) if isinstance(data, dict) else []):
                pos = p.get("position", p) if isinstance(p, dict) else {}
                coin = str(pos.get("coin") or "").strip().upper()
                try:
                    szi = float(pos.get("szi", 0) or 0)
                    liq = float(pos.get("liquidationPx") or 0)
                    mark = float(mids.get(coin, 0) or 0)
                except Exception:
                    continue
                if not coin or szi == 0 or mark <= 0:
                    continue
                # Record the exchange's authoritative position economics for the live
                # session view (keyed by asset+direction; last account wins on a dup).
                try:
                    direction = "long" if szi > 0 else "short"
                    snapshot[f"{coin}:{direction}"] = {
                        "asset": coin,
                        "direction": direction,
                        "mark_price": mark,
                        "entry_price": (float(pos.get("entryPx") or 0) or None),
                        "unrealized_pnl": float(pos.get("unrealizedPnl") or 0),
                        "size": abs(szi),
                    }
                except Exception:
                    pass
                if liq <= 0:
                    # Hyperliquid omits per-position liquidationPx for cross-margin
                    # positions (the liq price is account-wide). We can't compute a
                    # per-position distance for those — surface it instead of
                    # silently skipping, so cross-margin operators aren't lulled by
                    # the absence of alerts. (Default margin mode is isolated, which
                    # always carries a per-position liquidationPx.)
                    log.debug(
                        "Liquidation check: no per-position liqPx for %s on %s "
                        "(cross-margin?) — not monitored", coin, label,
                    )
                    continue
                dist = abs(mark - liq) / mark
                if dist <= crit_pct:
                    sev, lvl = "critical", "CRITICAL"
                elif dist <= warn_pct:
                    sev, lvl = "warning", "WARNING"
                else:
                    continue
                try:
                    emit_notification(
                        "risk_critical",
                        severity=sev,
                        source="daemon",
                        title=f"Liquidation risk: {coin} ({label})",
                        summary=f"{coin} is {dist:.1%} from liquidation on {label}",
                        body=(
                            f"{lvl}: {coin} position on '{label}' is {dist:.1%} from its liquidation "
                            f"price (mark {mark}, liqPx {liq}). Consider reducing or adding margin."
                        ),
                        dedupe_key=f"liq_distance:{label}:{coin}",
                    )
                except Exception:
                    pass
    except Exception as exc:
        log.debug("Liquidation-distance check failed: %s", exc)
    return snapshot


async def _run_risk_cycle() -> dict:
    """Run hard risk checks each tick; handle kill-switch and daily-loss halts."""
    snapshot = {"equity": None, "risk_check": None, "account": None}
    try:
        testnet = _get_testnet()
        requested_at = _iso_now()
        acct = await _to_thread_with_timeout(
            "daemon.get_account_value",
            RISK_ACCOUNT_TIMEOUT_SECONDS,
            _book_aware_account_value,
            testnet=testnet,
        )
        if not isinstance(acct, dict) or testnet != _get_testnet():
            return snapshot
        if acct.get("account_scope") and acct["account_scope"] != account_scope(testnet):
            return snapshot
        snapshot["testnet"] = testnet
        snapshot["requested_at"] = requested_at
        raw_equity = acct.get("accountValue")
        if raw_equity is None or isinstance(raw_equity, bool):
            return snapshot
        equity = float(raw_equity)
        if not math.isfinite(equity) or equity < 0:
            return snapshot
        if equity == 0:
            snapshot["account"] = dict(acct)
            return snapshot
        equity_source = acct.get("source", "exchange")
        # DRAIN-1: an accepted clean-zero drain is a genuine step-down in at-risk
        # capital, not a loss — re-baseline the HWM/daily start to it so the drop
        # can't compute a phantom drawdown and trip the kill-switch.
        drain_accepted = bool(acct.get("drain_accepted"))

        risk_check = await _to_thread_with_timeout(
            "daemon.update_equity",
            RISK_UPDATE_TIMEOUT_SECONDS,
            update_equity,
            equity,
            equity_source,
            rebaseline=drain_accepted,
            degraded=bool(acct.get("degraded")),
        )
        if not isinstance(risk_check, dict):
            return snapshot

        snapshot["risk_check"] = dict(risk_check or {})
        # EQ-BASIS-2: a sample the risk validator REJECTED (implausible ceiling,
        # >100x jump) must not leak into the daemon_state mirrors — account_equity
        # and exchange_account feed the portfolio-budget denominator and the
        # dashboard directly, bypassing the validator. Keep the last good mirrors.
        if risk_check.get("rejected"):
            log.warning(
                "risk cycle: equity sample $%.2f REJECTED (%s) — not persisting to daemon_state",
                equity, risk_check.get("reject_reason"),
            )
        else:
            # Publish a positive balance only after validation completed.
            # A timeout or exception above must leave the mirrors untouched.
            snapshot["equity"] = equity
            snapshot["account"] = dict(acct)
        # KS-1: drive the flatten off the PERSISTED kill_switch flag, not only the
        # one-shot transition action. The first trip flattens immediately; while
        # the switch stays active, re-sweep on a throttled cadence so a residual
        # position left by a missed/partial/failed/timed-out first flatten (or a
        # restart mid-flatten) is still closed — close_all_positions is a safe
        # no-op when already flat.
        kill_switch_active = bool(risk_check.get("kill_switch"))
        first_trip = risk_check.get("action") == "kill_switch"
        now_mono = time.time()
        do_flatten = first_trip or (
            kill_switch_active
            and now_mono - _LAST_KILL_REFLATTEN[0] >= KILL_REFLATTEN_INTERVAL_SECONDS
        )
        if kill_switch_active and do_flatten:
            _LAST_KILL_REFLATTEN[0] = now_mono
            log.critical(
                "KILL SWITCH — %s",
                "closing all positions" if first_trip else "re-sweeping for residual positions",
            )
            results = await _to_thread_with_timeout(
                "daemon.close_all_positions",
                RISK_CLOSE_TIMEOUT_SECONDS,
                close_all_positions,
            )
            if not isinstance(results, list):
                results = []
            # KS-3: report what ACTUALLY closed vs. failed, not just a count that
            # implies success — a partial/failed flatten must read as incomplete.
            closed_ok = [r for r in results if not (isinstance(r, dict) and r.get("error"))]
            failed = [r for r in results if isinstance(r, dict) and r.get("error")]
            if first_trip or results:
                try:
                    from forven.notifications import emit_notification

                    halt_line = (
                        f"Closed {len(closed_ok)}/{len(results)} positions."
                        + (f" {len(failed)} FAILED — will retry until flat." if failed else " Trading halted.")
                    )
                    await _to_thread_with_timeout(
                        "daemon.alert.kill_switch",
                        HEARTBEAT_SEND_TIMEOUT_SECONDS,
                        emit_notification,
                        "risk_critical",
                        severity="critical",
                        source="daemon",
                        title="Kill switch triggered" if first_trip else "Kill switch — residual position swept",
                        summary=f"Drawdown: {risk_check['drawdown_pct']:.1%} | {halt_line}",
                        body=(
                            "KILL SWITCH TRIGGERED\n"
                            f"Drawdown: {risk_check['drawdown_pct']:.1%}\n"
                            f"Equity: ${equity:,.2f} | HWM: ${risk_check['high_water_mark']:,.2f}\n"
                            f"{halt_line}"
                        ),
                        metadata={
                            "drawdown_pct": risk_check["drawdown_pct"],
                            "equity": equity,
                            "high_water_mark": risk_check["high_water_mark"],
                            "closed_positions": len(closed_ok),
                            "failed_positions": len(failed),
                            "first_trip": first_trip,
                        },
                    )
                except Exception:
                    pass
        elif risk_check.get("action") == "daily_halt":
            try:
                from forven.notifications import emit_notification

                await _to_thread_with_timeout(
                    "daemon.alert.daily_halt",
                    HEARTBEAT_SEND_TIMEOUT_SECONDS,
                    emit_notification,
                    "risk_critical",
                    severity="warn",
                    source="daemon",
                    title="Daily loss limit reached",
                    summary=f"Daily PnL: {risk_check['daily_pnl_pct']:.1%}",
                    body=(
                        "DAILY LOSS LIMIT\n"
                        f"Daily PnL: {risk_check['daily_pnl_pct']:.1%}\n"
                        "No new positions until tomorrow."
                    ),
                    metadata={"daily_pnl_pct": risk_check["daily_pnl_pct"]},
                )
            except Exception:
                pass
    except Exception as e:
        log.warning("Equity check failed: %s", e)
    return snapshot


def _hl_price_api_is_reachable() -> bool:
    """True when a ``get_all_mids()`` call would actually reach the exchange.

    STALE-REPUBLISH-1: with the HyperLiquid price breaker OPEN, ``get_all_mids``
    does not fetch — it returns ``_cached_mids_snapshot()``, i.e. the daemon's OWN
    ``daemon_state["last_prices"]``. Handing that back to the tick republished the
    daemon's own cache to ``market:prices`` with a BRAND-NEW ``updated_at`` and a
    fresh ``last_tick_ts``, which is worse than not polling at all:

    * every downstream staleness check (the 120s mark-age gate, ``load_price_snapshot``)
      read a minutes-or-hours-old mid as ~1s old, and
    * ``hyperliquid._cached_mids_age_seconds`` reads that very ``last_tick_ts``, so
      the loop kept RESETTING the age bound it is measured against — in a process
      that never saw a live fetch (``_LAST_LIVE_MIDS_TS is None``, e.g. a fresh API
      worker) ``_CACHED_MID_MAX_AGE_SECONDS`` could then never trip. The comment on
      that function already calls the daemon stamp "defeatable (circular)"; this is
      the loop that defeated it.

    So the fallback poll skips while the breaker is open and lets the published
    snapshot AGE honestly. Unknown/unreadable breaker state returns True — the
    poll then behaves exactly as before rather than going dark on our own bug.
    """
    try:
        from forven.sim.clock import is_sim_active

        if is_sim_active():
            # The sim clock serves its own deterministic mids; no breaker involved.
            return True
    except Exception:
        pass
    try:
        from forven.exchange.hyperliquid import hl_price_breaker

        # is_likely_available(), NOT can_execute(): the latter is a CONSUME
        # operation that spends a HALF_OPEN probe slot (half_open_max_calls=2 on
        # this breaker). Asking the question with it would burn the recovery
        # budget the real get_all_mids() call needs, so the breaker could never
        # close and the fallback poll would stay dark indefinitely.
        return bool(hl_price_breaker.is_likely_available())
    except Exception:
        return True


def _run_mark_watcher(prices: dict[str, float]) -> list[str] | None:
    """Thread-side mark-watcher pass. Lazy import: forven.mark_watcher pulls the
    scanner module (heavy) — pay that once on the first armed check, not at
    daemon startup."""
    from forven.mark_watcher import run_mark_check

    return run_mark_check(prices)


def _run_netting_shadow(prices: dict[str, float]) -> dict | None:
    """Thread-side netting shadow pass. Lazy import keeps daemon startup light."""
    from forven.netting_shadow import tick

    return tick(prices)


def _run_live_netting() -> dict | None:
    """Thread-side live netting upkeep. Lazy import keeps daemon startup light."""
    from forven import live_netting

    if not live_netting.enabled():
        # On by default: an install that has never chosen is switched over here.
        # Only where real orders are possible at all (exchange credentials set).
        creds_ok, _ = _exchange_credentials_status()
        if not creds_ok or not live_netting.auto_activate() == "activated":
            return None
    return live_netting.sweep()


async def _run_tick(state: dict, prices: dict[str, float], source: str, last_reconcile: list[float]) -> None:
    """One daemon tick: publish prices FIRST (fresh), then enforce risk, reconcile periodically."""
    now = time.time()

    # PRICE-FRESHNESS: publish the snapshot IMMEDIATELY, before the (possibly slow) risk cycle and
    # liquidation reads. publish_price_snapshot stamps updated_at at PUBLISH time, so doing it at
    # the END of a slow tick stamped a now-stale price as fresh — the consumers' 120s age gate is
    # blind to that (a ~6-min-old mark read as ~3s old, which filled a paper short ~$80 off the
    # candle). Publishing first keeps the value contemporaneous with its timestamp, and if a tick
    # DOES stall the timestamp simply ages (so the gate can finally see the staleness).
    snapshot = await _to_thread_with_timeout(
        "daemon.publish_price_snapshot",
        PRICE_SNAPSHOT_TIMEOUT_SECONDS,
        publish_price_snapshot,
        prices,
        source,
    )
    if not isinstance(snapshot, dict):
        snapshot = {"prices": prices}
    state["last_prices"] = dict(snapshot.get("prices") or prices)
    state["last_price_source"] = source
    state["last_tick_ts"] = now

    # Resting-order mark watcher: fill paper stop/TP the moment the level trades,
    # like a real exchange trigger order (the scanner's closed-bar monitors are the
    # catch-up backstop). Runs BEFORE the slow risk cycle so a touched level fills
    # within ~a tick of the touch, interval-gated to ~1s.
    if now - _LAST_MARK_WATCH[0] >= MARK_WATCH_MIN_INTERVAL_SECONDS:
        _LAST_MARK_WATCH[0] = now
        try:
            mark_actions = await _to_thread_with_timeout(
                "daemon.mark_watcher",
                MARK_WATCH_TIMEOUT_SECONDS,
                _run_mark_watcher,
                prices,
            )
            if mark_actions is not None:
                state["last_mark_check_at"] = _iso_now()
                state["mark_check_failures"] = 0
            else:
                state["mark_check_failures"] = int(state.get("mark_check_failures") or 0) + 1
            if mark_actions:
                log.info("Mark watcher: %s", "; ".join(mark_actions))
                state["last_mark_watch_actions"] = list(mark_actions)
                state["last_mark_watch_at"] = _iso_now()
        except Exception as e:
            state["mark_check_failures"] = int(state.get("mark_check_failures") or 0) + 1
            log.warning("Mark watcher tick failed: %s", e)

    if now - _LAST_NETTING_SHADOW[0] >= NETTING_SHADOW_INTERVAL_SECONDS:
        _LAST_NETTING_SHADOW[0] = now
        try:
            shadow = await _to_thread_with_timeout(
                "daemon.netting_shadow",
                NETTING_SHADOW_TIMEOUT_SECONDS,
                _run_netting_shadow,
                prices,
            )
            if isinstance(shadow, dict) and any(shadow.values()):
                log.info("Netting shadow: %s", shadow)
        except Exception as e:
            log.warning("Netting shadow tick failed: %s", e)

    if now - _LAST_LIVE_NETTING[0] >= LIVE_NETTING_INTERVAL_SECONDS:
        _LAST_LIVE_NETTING[0] = now
        try:
            netting = await _to_thread_with_timeout(
                "daemon.live_netting",
                LIVE_NETTING_TIMEOUT_SECONDS,
                _run_live_netting,
            )
            if isinstance(netting, dict) and (
                netting.get("mismatched") or netting.get("disaster_fired")
                or any(v in ("placed", "removed", "failed") for v in (netting.get("stops") or {}).values())
            ):
                log.info("Live netting: %s", netting)
        except Exception as e:
            log.warning("Live netting upkeep failed: %s", e)

    risk_snapshot = await _run_risk_cycle()

    # H7: per-position liquidation-distance monitoring. Interval-gated (NOT every
    # tick): _run_tick fires per price message with no min-interval, and each
    # check issues a get_positions REST read per book account. A position's
    # distance to liquidation does not change meaningfully sub-minute, and the
    # alert itself is cooldown-throttled, so a 60s cadence bounds REST load on
    # the shared account breaker while still catching a developing liquidation.
    if now - _LAST_LIQ_CHECK[0] >= LIQ_CHECK_INTERVAL_SECONDS:
        _LAST_LIQ_CHECK[0] = now
        try:
            positions_snapshot = await _to_thread_with_timeout(
                "daemon.liquidation_check",
                RISK_ACCOUNT_TIMEOUT_SECONDS,
                _check_liquidation_distances,
            )
            # Cache the exchange's reported mark / unrealized PnL per position so the
            # live session view shows the authoritative exchange P&L (refreshed on
            # this 60s cadence) without its own exchange round-trip.
            if isinstance(positions_snapshot, dict):
                state["exchange_positions"] = positions_snapshot
                state["exchange_positions_synced_at"] = _iso_now()
        except Exception:
            pass

    state["tick_count"] = int(state.get("tick_count", 0)) + 1
    # Backward compatibility with legacy UI that still reads scan_count.
    state["scan_count"] = state["tick_count"]
    state["last_scan"] = _iso_now()

    if isinstance(risk_snapshot, dict):
        # Never re-label a read with the network or time *after* other
        # asynchronous work. Keep a failed read visible as stale until recovery.
        account_snapshot = risk_snapshot.get("account")
        read_testnet = risk_snapshot.get("testnet")
        if (isinstance(account_snapshot, dict) and isinstance(read_testnet, bool)
                and read_testnet == _get_testnet()
                and (not account_snapshot.get("account_scope")
                     or account_snapshot["account_scope"] == account_scope(read_testnet))):
            _persist_exchange_account_snapshot(
                state,
                account_snapshot,
                testnet=read_testnet,
                synced_at=risk_snapshot["requested_at"],
            )
        elif isinstance(state.get("exchange_account"), dict):
            state["exchange_account"] = {**state["exchange_account"], "degraded": True, "network": None}
        risk_check = risk_snapshot.get("risk_check")
        if isinstance(risk_check, dict):
            if "persisted" in risk_check:
                state["risk_write_failures"] = (
                    0 if risk_check["persisted"] else int(state.get("risk_write_failures") or 0) + 1
                )
            state["risk"] = {
                "drawdown_pct": float(risk_check.get("drawdown_pct", 0.0) or 0.0),
                "daily_pnl_pct": float(risk_check.get("daily_pnl_pct", 0.0) or 0.0),
                "high_water_mark": float(risk_check.get("high_water_mark", 0.0) or 0.0),
                "kill_switch": bool(risk_check.get("kill_switch", False)),
                "daily_halt": bool(risk_check.get("daily_halt", False)),
            }

    if now - last_reconcile[0] > 600:
        # Publish the latest tick and take up any operator decision made
        # before this read. A skipped write leaves the check due next tick.
        if await asyncio.to_thread(_persist_daemon_state, state) is None:
            return
        # A candle refresh can observe a new operator decision while the
        # exchange read is underway. Keep the revision this read started with.
        owner = state
        state = dict(owner)
        state["last_reconcile_attempt"] = _iso_now()
        _begin_reconcile_read(state)
        try:
            mode = str(get_execution_mode() or "paper").strip().lower()
            creds_available, creds_error = _exchange_credentials_status()
            if (
                not creds_available and mode == "paper" and not _recovery_hold(state)
                and _unconfigured_paper_profile(state)
            ):
                state["last_reconcile"] = _iso_now()
                state["last_reconcile_status"] = "skipped_no_credentials"
                state["last_reconcile_error"] = None
                state["reconciliation_issues"] = 0
                _set_recovery_state(
                    state,
                    recovery_active=False,
                    recovery_status="skipped_no_credentials",
                    recovery_requires_operator=False,
                    recovery_summary=(
                        f"Periodic reconciliation skipped on Hyperliquid "
                        f"{_network_label(_get_testnet())}: credentials not configured."
                    ),
                    recovery_last_checked_at=state["last_reconcile"],
                )
            elif not creds_available:
                if creds_error == _UNCONFIRMED_LIVE_NETWORK:
                    state["recovery_network_unconfirmed"] = True
                recon = {"error": creds_error or "missing Hyperliquid credentials", "invalid": True}
                state["last_reconcile"] = _iso_now()
                state["last_reconcile_status"] = "error"
                state["last_reconcile_error"] = str(recon["error"])
                _update_recovery_state_from_reconcile(state, recon, source="periodic")
            else:
                checked_testnet = _get_testnet()
                checked_network = _network_label(checked_testnet)
                checked_scope = account_scope(checked_testnet)
                prior_network = state.get("recovery_network")
                if _recovery_network_changed(state, checked_network):
                    recon = {"error": f"Reconcile the outstanding {prior_network} hold before switching networks.", "invalid": True}
                elif not _recovery_wallet_matches(state, checked_testnet):
                    recon = {"error": _WRONG_RECOVERY_WALLET, "invalid": True}
                else:
                    state["recovery_network"] = checked_network
                    recon = await _to_thread_with_timeout(
                        "daemon.reconcile_all_books",
                        _reconcile_timeout_seconds(),
                        reconcile_all_books,
                        checked_testnet,
                    )
                    if checked_testnet != _get_testnet():
                        recon = {"error": "Network changed during reconciliation. Verify the original network.", "invalid": True}
                    elif (not _recovery_wallet_matches(state, checked_testnet)
                          or (checked_scope and checked_scope != account_scope(checked_testnet))):
                        recon = {"error": _WRONG_RECOVERY_WALLET, "invalid": True}
                recon = _checked_reconciliation(recon, checked_network)
                _update_recovery_state_from_reconcile(state, recon, source="periodic")
                _record_reconcile_wallet(state, checked_testnet, checked_scope, recon)

                if isinstance(recon, dict) and recon.get("discrepancies"):
                    state["last_reconcile"] = _iso_now()
                    state["last_reconcile_status"] = "issues"
                    state["last_reconcile_error"] = None
                    state["reconciliation_issues"] = len(recon["discrepancies"])
                    try:
                        from forven.bot import send_sync

                        await _to_thread_with_timeout(
                            "daemon.alert.reconciliation",
                            HEARTBEAT_SEND_TIMEOUT_SECONDS,
                            send_sync,
                            "alerts",
                            "RECONCILIATION WARNING\n"
                            + f"{len(recon['discrepancies'])} discrepancies found:\n"
                            + "\n".join(f"- {d['details']}" for d in recon["discrepancies"][:5]),
                        )
                    except Exception:
                        pass
                elif isinstance(recon, dict) and recon.get("error"):
                    state["last_reconcile"] = _iso_now()
                    state["last_reconcile_status"] = "error"
                    state["last_reconcile_error"] = str(recon.get("error"))
                    state["reconciliation_issues"] = int(
                        state.get("recovery_discrepancy_count", 0) or 0
                    )
                elif isinstance(recon, dict):
                    state["last_reconcile"] = _iso_now()
                    state["last_reconcile_status"] = "ok"
                    state["last_reconcile_error"] = None
                    state["reconciliation_issues"] = 0
        except Exception as e:
            state["last_reconcile"] = _iso_now()
            state["last_reconcile_status"] = "error"
            state["last_reconcile_error"] = str(e)
            _update_recovery_state_from_reconcile(state, {"error": str(e)}, source="periodic")
            log.debug("Reconciliation skipped: %s", e)
        # CR-2: after a transient (not-yet-escalated) reconcile error, schedule
        # the next attempt on the short retry cadence instead of the full 600s so
        # an isolated blip clears quickly rather than freezing the gate for 10min.
        if state.get("last_reconcile_status") == "error" and not state.get("recovery_active"):
            last_reconcile[0] = now - 600 + _RECONCILE_ERROR_RETRY_SECONDS
        else:
            last_reconcile[0] = now
        if owner.get("recovery_operator_revision") == state.get("recovery_operator_revision"):
            _replace_recovery(owner, state)
        state = owner

    await asyncio.to_thread(_persist_daemon_state, state)


async def _run_heartbeat_loop(state: dict, prices: dict, last_heartbeat: float) -> float:
    now = time.time()
    if now - last_heartbeat >= HEARTBEAT_INTERVAL:
        await _to_thread_with_timeout(
            "daemon.send_heartbeat",
            HEARTBEAT_SEND_TIMEOUT_SECONDS,
            send_heartbeat,
            state,
            prices,
        )
        state["last_heartbeat"] = now
        return now
    return last_heartbeat


_CANDLE_REFRESH_CONCURRENCY = 6
_BAR_CLOSE_REFRESH_DELAY_SECONDS = 1.5


async def _refresh_candle_cache(state: dict) -> None:
    """Refresh shared OHLCV cache for scanner/evaluation workers in parallel."""
    coins = list(_active_coins())
    if not coins:
        return
    sem = asyncio.Semaphore(_CANDLE_REFRESH_CONCURRENCY)
    updated_assets: dict[str, int] = {}

    async def _fetch_one(coin: str) -> None:
        async with sem:
            try:
                df = await _to_thread_with_timeout(
                    f"daemon.fetch_market_candles.{coin}",
                    CANDLE_FETCH_TIMEOUT_SECONDS,
                    fetch_market_candles,  # source-aware: Binance by default
                    coin,
                    bars=CANDLE_CACHE_BARS,
                    interval="1h",
                )
                if df is None:
                    return
                rows = dataframe_to_ohlcv_rows(df, max_rows=CANDLE_CACHE_BARS)
                publish_result = await _to_thread_with_timeout(
                    f"daemon.publish_candle_snapshot.{coin}",
                    CANDLE_FETCH_TIMEOUT_SECONDS,
                    publish_candle_snapshot,
                    coin,
                    rows,
                    "daemon",
                    interval="1h",
                    max_rows=CANDLE_CACHE_BARS,
                )
                if publish_result is None:
                    return
                updated_assets[coin] = len(rows)
            except Exception as exc:
                log.debug("Candle cache refresh failed for %s: %s", coin, exc)

    await asyncio.gather(*(_fetch_one(coin) for coin in coins), return_exceptions=True)

    if updated_assets:
        state["last_candle_sync"] = _iso_now()
        state["candle_cache_assets"] = sorted(updated_assets.keys())
        state["candle_cache_rows"] = updated_assets
        state["candle_cache_interval_seconds"] = _runtime_candle_refresh_interval()
        await asyncio.to_thread(_persist_daemon_state, state)


async def _trigger_bar_close_live_scan() -> None:
    """Run a fast live-only scan right after hourly/4h bar-close candles publish."""
    try:
        from forven import scanner as _scanner

        if not _scanner._scanner_execution_enabled():
            return
        res = await _to_thread_with_timeout(
            "daemon.bar_close_live_scan",
            90.0,
            _scanner.run_scan,
            execute_positions=True,
            live_only=True,
        )
        if isinstance(res, dict):
            log.info(
                "Bar-close live fast scan complete: actions=%d steps=%s",
                len(res.get("actions") or []),
                res.get("step_seconds"),
            )
    except Exception as exc:
        log.debug("Bar-close live fast scan skipped/failed: %s", exc)


async def _price_consumer(price_queue: asyncio.Queue, state: dict):
    """Consume market ticks and run data/risk tick processing."""
    last_reconcile = [0.0]
    last_heartbeat = 0.0

    while not shutdown.is_set():
        try:
            try:
                source, prices = await asyncio.wait_for(price_queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue

            clean_prices = normalize_prices(prices, allowed_assets=_active_coins())
            if not clean_prices:
                continue

            await _run_tick(state, clean_prices, source, last_reconcile)
            last_heartbeat = await _run_heartbeat_loop(state, clean_prices, last_heartbeat)
        except Exception as e:
            log.error("Unhandled exception in price consumer loop: %s", e, exc_info=True)
            await asyncio.sleep(1)


async def async_market_loop(state: dict):
    """Async event-driven daemon loop (data ingestion + risk only)."""
    # H-R2: register signal handlers on the running loop so POSIX SIGTERM/SIGINT
    # wake the loop immediately instead of only being noticed on the next
    # `await shutdown.is_set()` check. No-op on Windows (add_signal_handler is
    # not implemented there) — we rely on the signal.signal handler in run().
    try:
        loop = asyncio.get_running_loop()
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            try:
                loop.add_signal_handler(sig, shutdown.set)
            except (NotImplementedError, RuntimeError, ValueError):
                # Windows / non-main-thread: fall back to signal.signal from run()
                pass
    except Exception:
        log.debug("Could not install asyncio signal handlers", exc_info=True)

    # Liquidation forceOrder capture is forward-only (no historical API), so it
    # runs whenever the daemon is up — including manual trading pauses; it is
    # passive data collection. The module's own file lock arbitrates with a
    # standalone capture process and hands ownership over when one exits.
    liq_capture_task: asyncio.Task | None = None
    if os.environ.get("FORVEN_ENABLE_LIQUIDATIONS", "1") != "0":
        from forven.dataeng.liquidations_ws import run_capture_supervised

        liq_capture_task = spawn(
            run_capture_supervised(shutdown), name="daemon-liquidation-ws"
        )

    global _LOOP_STALL_WATCHDOG
    from forven.loop_stall_watchdog import LoopStallWatchdog

    _LOOP_STALL_WATCHDOG = LoopStallWatchdog("daemon")
    stall_watch_task = spawn(_LOOP_STALL_WATCHDOG.run(), name="daemon-loop-stall-watch")
    active_coins_task: asyncio.Task | None = None

    price_queue: asyncio.Queue = asyncio.Queue(maxsize=100)

    async def enqueue_price(source: str, prices: dict):
        if price_queue.full():
            try:
                price_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        # Defensive: the drain-then-put pattern above should make put()
        # non-blocking, but an unguarded await here would still cause the
        # feeder callback to hang indefinitely if the consumer task were
        # cancelled or stopped draining. Cap the wait so a stuck consumer
        # cannot freeze the WebSocket feed.
        try:
            await asyncio.wait_for(price_queue.put((source, prices)), timeout=5.0)
        except asyncio.TimeoutError:
            log.warning("enqueue_price timed out (source=%s); dropping tick", source)

    async def on_price(prices: dict):
        await enqueue_price("ws", prices)

    consumer: asyncio.Task | None = None
    feeder: asyncio.Task | None = None

    def _ensure_market_workers() -> None:
        nonlocal consumer, feeder
        # The outer daemon remains alive when a child exits. Keep the other
        # worker running, especially a consumer in the middle of a risk check.
        if consumer is None or consumer.done():
            if consumer is not None:
                log.warning("Restarting the stopped daemon price consumer")
            consumer = spawn(_price_consumer(price_queue, state), name="daemon-price-consumer")
        if feeder is None or feeder.done():
            if feeder is not None:
                log.warning("Restarting the stopped daemon price feed")
            if resolve_market_data_source() == "binance":
                feed = BinancePriceFeed(coins=_active_coins, on_price=on_price)
            else:
                feed = HyperLiquidFeed(coins=_active_coins, on_price=on_price)
            feeder = spawn(feed.start(), name="daemon-feed")

    async def _stop_market_workers() -> None:
        nonlocal consumer, feeder
        active = [task for task in (consumer, feeder) if task is not None]
        if not active:
            return
        for task in active:
            task.cancel()
        try:
            await asyncio.wait_for(
                asyncio.gather(*active, return_exceptions=True),
                timeout=SHUTDOWN_GRACE_SECONDS,
            )
        except asyncio.TimeoutError:
            log.warning(
                "Daemon market workers shutdown timed out after %.1fs",
                SHUTDOWN_GRACE_SECONDS,
            )
        consumer = None
        feeder = None

    last_fallback_poll = 0.0
    last_candle_refresh = 0.0
    last_bar_close_hour = int(time.time() // 3600)
    bar_close_scan_task: asyncio.Task | None = None
    stale_poll_warned = False  # STALE-REPUBLISH-1: one warning per price-API outage
    try:
        # A failed or cancelled first refresh must also stop the watchdog and
        # passive capture before the supervisor starts another daemon.
        await asyncio.to_thread(_refresh_active_coins)
        active_coins_task = spawn(_active_coins_refresher(), name="daemon-active-coins")
        while not shutdown.is_set():
            try:
                await asyncio.sleep(1)
                if shutdown.is_set():
                    break
                if not autonomous_runtime_allowed():
                    if consumer is not None or feeder is not None:
                        await _stop_market_workers()
                    state["market_loop_status"] = "paused_manual"
                    state["last_price_source"] = "manual_pause"
                    await asyncio.to_thread(_persist_daemon_state, state)
                    continue

                if consumer is None or feeder is None or consumer.done() or feeder.done():
                    _ensure_market_workers()
                    state["market_loop_status"] = "active"
                    await asyncio.to_thread(_persist_daemon_state, state)

                now = time.time()

                # Fallback polling when WS feed is quiet.
                last_tick_ts = float(state.get("last_tick_ts", 0) or 0)
                if (
                    now - last_tick_ts >= PRICE_FALLBACK_POLL_INTERVAL
                    and now - last_fallback_poll >= PRICE_FALLBACK_POLL_INTERVAL
                ):
                    try:
                        mids = None
                        if resolve_market_data_source() == "binance":
                            mids = await _to_thread_with_timeout(
                                "daemon.fetch_binance_prices.fallback",
                                FALLBACK_MIDS_TIMEOUT_SECONDS,
                                fetch_binance_prices,
                                _active_coins(),
                            )
                        elif _hl_price_api_is_reachable():
                            mids = await _to_thread_with_timeout(
                                "daemon.get_all_mids.fallback",
                                FALLBACK_MIDS_TIMEOUT_SECONDS,
                                get_all_mids,
                                _get_testnet(),
                            )
                        else:
                            # STALE-REPUBLISH-1: breaker open — get_all_mids would hand
                            # back OUR OWN cached mids, and publishing them would restamp
                            # them fresh (see _hl_price_api_is_reachable). Skip: the
                            # existing snapshot must be allowed to age so the downstream
                            # staleness gates can finally see it. Logged once per outage
                            # (the poll retries every 15s; a sustained outage must not
                            # bury the log).
                            if not stale_poll_warned:
                                stale_poll_warned = True
                                log.warning(
                                    "Fallback price poll skipped: HyperLiquid price breaker is "
                                    "open. NOT republishing cached mids — the market:prices "
                                    "snapshot will age until a live fetch succeeds."
                                )
                        if isinstance(mids, dict) and mids:
                            # _price_consumer drops an empty map anyway; checking here
                            # keeps a doomed tick out of the queue and re-arms the warning.
                            stale_poll_warned = False
                            await enqueue_price("poll", mids)
                    except Exception as e:
                        log.debug("Fallback price poll failed: %s", e)
                    last_fallback_poll = now

                refresh_interval = _runtime_candle_refresh_interval()
                state["candle_cache_interval_seconds"] = refresh_interval
                now_hour = int(now // 3600)
                bar_close_due = (
                    now_hour > last_bar_close_hour
                    and (now % 3600.0) >= _BAR_CLOSE_REFRESH_DELAY_SECONDS
                )
                if bar_close_due:
                    last_bar_close_hour = now_hour
                    # Fire bar-close live scan immediately (live kernel fetches its own
                    # deep-history frames directly and pre-warms them in parallel), while
                    # refreshing the shared 1h SQLite cache concurrently.
                    if bar_close_scan_task is None or bar_close_scan_task.done():
                        bar_close_scan_task = spawn(
                            _trigger_bar_close_live_scan(),
                            name="daemon-bar-close-live-scan",
                        )
                    await _refresh_candle_cache(state)
                    last_candle_refresh = now
                elif now - last_candle_refresh >= refresh_interval:
                    await _refresh_candle_cache(state)
                    last_candle_refresh = now

                if now - float(state.get("last_heartbeat", 0) or 0) > HEARTBEAT_INTERVAL * 3:
                    try:
                        state["heartbeat_gap"] = int(now)
                        await asyncio.to_thread(_persist_daemon_state, state)
                    except Exception:
                        pass
            except Exception as e:
                log.error("Unhandled exception in async_market_loop: %s", e, exc_info=True)
                await asyncio.sleep(1)
    finally:
        _LOOP_STALL_WATCHDOG.stop()
        auxiliary = [task for task in (stall_watch_task, active_coins_task, liq_capture_task) if task is not None]
        for task in auxiliary:
            task.cancel()
        await _stop_market_workers()
        try:
            await asyncio.wait_for(
                asyncio.gather(*auxiliary, return_exceptions=True),
                timeout=SHUTDOWN_GRACE_SECONDS,
            )
        except asyncio.TimeoutError:
            log.warning("Daemon helper shutdown timed out")


def _begin_owner_recovery(state: dict) -> bool:
    """Install the new daemon generation and its hold in the same transaction."""
    from forven.db import kv_write_scope

    with kv_write_scope(timeout_seconds=2.0):
        prior = kv_get("daemon_state", {})
        if not isinstance(prior, dict):
            raise RuntimeError("Cannot verify prior recovery. Check database health before starting the daemon.")
        held = _recovery_hold(prior)
        if (
            prior.get("recovery_active") or prior.get("recovery_status") == "checking"
            or _recovery_route_in_use(prior)
        ):
            _replace_recovery(state, prior)
        elif "recovery_operator_revision" in prior:
            state["recovery_operator_revision"] = prior["recovery_operator_revision"]
        _set_recovery_state(
            state,
            recovery_active=True,
            recovery_status="checking",
            recovery_requires_operator=held,
            recovery_summary="Startup exchange recovery check in progress; new entries blocked until reconciled.",
        )
        store_daemon_state(state)
    return held


def _daemon_startup_bookkeeping(install_signal_handlers: bool) -> dict | None:
    """Shared prelude for both the sync `run()` entry point and the async
    in-process variant used by `forven.api`. Returns the initial state dict
    or None if the lock couldn't be acquired."""
    if not _acquire_daemon_lock():
        log.warning("Another daemon instance is already running; skipping duplicate start.")
        try:
            log_activity("info", "daemon", "Skipped daemon start (lock already held)")
        except Exception:
            pass
        return None

    try:
        return _start_locked_daemon(install_signal_handlers)
    except BaseException:
        _release_daemon_lock()
        raise


def _start_locked_daemon(install_signal_handlers: bool) -> dict:
    swept = _sweep_orphan_multiprocessing_workers()
    if swept:
        log.warning("Reaped %d orphan multiprocessing worker(s) from prior runs", swept)
        try:
            log_activity("warning", "daemon", f"Reaped {swept} orphan multiprocessing worker(s) from prior runs")
        except Exception:
            pass

    init_runtime_db(worker=True)
    shutdown.clear()

    # MAINNET-GUARD-2 caller side: the exchange guard PERMITS an unarmed mainnet
    # reduce-only exit and logs it CRITICAL — real money moving on an instance that
    # was never armed for it. Bridge that record to an operator notification here,
    # where the DB is already initialised and no order is in flight. Fail-soft: a
    # daemon must not refuse to start because alert wiring failed.
    try:
        from forven.notifications import install_exchange_alert_bridge

        install_exchange_alert_bridge()
    except Exception:
        log.warning("Could not install the exchange alert bridge", exc_info=True)

    if install_signal_handlers:
        # H-R2: on POSIX, loop.add_signal_handler lets the event loop wake up
        # immediately on signal delivery. On Windows, signal.signal only handles
        # SIGINT (Ctrl+C) and runs on the main thread.
        def _handle_shutdown_signal(signum, frame):
            try:
                shutdown.set()
            except Exception:
                pass

        try:
            signal.signal(signal.SIGINT, _handle_shutdown_signal)
        except (ValueError, OSError):
            # ValueError raised if called from non-main thread (e.g. when the
            # API hosts us as a task alongside uvicorn's own signal handlers).
            pass
        if hasattr(signal, "SIGTERM"):
            try:
                signal.signal(signal.SIGTERM, _handle_shutdown_signal)
            except (ValueError, OSError):
                pass

    log.info("=" * 50)
    log.info("Forven daemon starting the data and risk loop")
    log.info("=" * 50)

    state = {
        "started_at": _iso_now(),
        "start_ts": time.time(),
        "pid": os.getpid(),
        "tick_count": 0,
        "scan_count": 0,  # legacy compatibility
        "running": True,
        "scanner_mode": "external_scheduler",
        "candle_cache_interval_seconds": _runtime_candle_refresh_interval(),
    }
    runtime_code = compute_runtime_code_fingerprint()
    state["runtime_code_fingerprint"] = runtime_code.get("fingerprint")
    state["runtime_code_files"] = list(runtime_code.get("files") or [])
    state["runtime_code_captured_at"] = runtime_code.get("generated_at")
    state.update(_default_recovery_state())
    # CR-1: do NOT persist recovery_active=False before the preflight runs.
    # The scanner runs on a separate thread and reads this exact KV; clearing the
    # gate to idle here opens it for the multi-second reconcile window — precisely
    # when a prior crash may have left a genuine orphaned position that should
    # keep entries blocked. Carry a prior persisted block forward and fail CLOSED
    # ('checking') until the preflight confirms the exchange is aligned.
    startup_prior_genuine_block = _begin_owner_recovery(state)

    # KS-1: if a prior run left the kill-switch tripped, re-flatten on boot before
    # resuming. The in-loop flatten is one-shot and may have been interrupted by
    # the crash/restart, leaving live positions open and unmanaged.
    try:
        if bool(get_risk_status().get("kill_switch_active")):
            log.critical("KILL SWITCH active at startup — flattening residual positions before resume")
            _res = close_all_positions()
            _ok = len([r for r in _res if not (isinstance(r, dict) and r.get("error"))]) if isinstance(_res, list) else 0
            log_activity("critical", "daemon", f"Startup kill-switch re-flatten: closed {_ok} residual position(s)")
    except Exception as exc:
        log.warning("Startup kill-switch re-flatten failed: %s", exc)

    try:
        recovery = run_startup_recovery_preflight(state)
        state["last_reconcile"] = _iso_now()
        state["last_reconcile_status"] = str(recovery.get("recovery_status") or "unknown")
        state["last_reconcile_error"] = None if state["last_reconcile_status"] not in {"error"} else str(
            recovery.get("recovery_summary") or "startup recovery failed"
        )
        state["reconciliation_issues"] = int(recovery.get("recovery_discrepancy_count", 0) or 0)
        _persist_daemon_state(state)
    except Exception as exc:
        log.warning("Daemon startup recovery preflight failed: %s", exc)
        # CR-1: a preflight that throws must leave the gate CLOSED, not the
        # pre-cleared idle state — an unverified exchange is treated as unsafe.
        # EXCEPTION: a transient connectivity error is self-healing — it stays a
        # soft 'exchange_unreachable' state (opens still fail-closed per-call by
        # can_open Rule 0c) instead of a latched operator-required halt. But a
        # carried-forward genuine block (Finding A) is preserved as a hard halt.
        if _is_connectivity_error_text(exc) and not startup_prior_genuine_block:
            state["recovery_first_unreachable_at"] = _iso_now()
            _set_recovery_state(
                state,
                recovery_active=False,
                recovery_status="exchange_unreachable",
                recovery_requires_operator=False,
                recovery_summary=(
                    f"Startup exchange recovery cannot reach Hyperliquid "
                    f"(transient, auto-retrying — no action needed): {exc}"
                ),
            )
        else:
            _set_recovery_state(
                state,
                recovery_active=True,
                recovery_status="error",
                recovery_requires_operator=True,
                recovery_summary=f"Startup exchange recovery check errored: {exc}",
            )
        state["last_reconcile"] = _iso_now()
        state["last_reconcile_status"] = "error"
        state["last_reconcile_error"] = str(exc)
        _persist_daemon_state(state)

    log_activity("info", "daemon", "Daemon started (data/risk mode)")

    try:
        from forven.notifications import emit_notification

        emit_notification(
            "system_recovered",
            source="daemon",
            title="Forven daemon online",
            summary="Mode: data+risk only (scanner runs via scheduler worker)",
            body="Daemon startup complete. Heartbeats remain visible in /ops and logs.",
            metadata={"component": "daemon"},
            dedupe_key="daemon-online",
        )
    except Exception:
        pass

    return state


def _daemon_shutdown_bookkeeping(state: dict | None) -> None:
    if state is not None:
        from forven.db import kv_write_scope

        try:
            # HTTP workers can still accept requests during handoff. Preserve
            # a newer operator hold from a concurrent reconciliation, and
            # commit the entry gate and stopped flag together before unlock.
            # Leave most of the host's 15s grace for the remaining workers.
            with kv_write_scope(timeout_seconds=2.0):
                stored = kv_get("daemon_state", {})
                if not isinstance(stored, dict):
                    raise RuntimeError("Invalid recovery state during daemon shutdown")
                if _recovery_hold(stored) or (
                    stored.get("recovery_operator_revision") != state.get("recovery_operator_revision")
                ):
                    _replace_recovery(state, stored)
                state["running"] = False
                state["stopped_at"] = _iso_now()
                _hold_until_reconciled(state)
                store_daemon_state(state)
        except Exception:
            log.exception(
                "Could not persist daemon shutdown. Check database access and confirm a fresh "
                "exchange recovery before resuming entries. Retained the previous recovery record."
            )
        log.info("Daemon shutdown complete.")
    try:
        _release_daemon_lock()
    except Exception:
        pass


class DaemonLoopDeclined:
    """Sentinel returned by :func:`run_in_loop` when the singleton daemon lock
    is already held by another instance (e.g. a standalone ``forven daemon
    start`` process running alongside the API).

    The ``stop_supervision`` flag tells the API's ``_supervise_background_loop``
    that this is a *stable, expected* terminal condition -- the external daemon
    already owns the data/risk loop -- so the in-process loop must NOT be
    restarted. Without it, the supervisor treated this clean early-return as an
    unexpected exit and hot-restarted every ~5s forever, spamming
    "Skipped daemon start (lock already held)" into activity_log (observed:
    tens of thousands of rows) and re-attempting the file lock each cycle.
    """

    stop_supervision = True

    def __init__(self, reason: str = "daemon lock held by another instance") -> None:
        self.reason = reason

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.reason


async def run_in_loop() -> "DaemonLoopDeclined | None":
    """Async daemon entry for hosts that already own an event loop.

    Used by the API process (uvicorn) so a single Tauri-launched backend can
    serve HTTP AND drive the data/risk loop without requiring a separate
    `forven daemon start` process. The file lock still prevents duplicate
    daemons if an external one happens to be running.

    Returns a :class:`DaemonLoopDeclined` sentinel (truthy ``stop_supervision``)
    when the lock is already held, so the supervisor stops instead of
    hot-restarting; returns ``None`` if the data/risk loop itself exits.
    """
    state = _daemon_startup_bookkeeping(install_signal_handlers=False)
    if state is None:
        # Another instance owns the singleton lock -- a stable, expected no-op,
        # not a crash. Signal the supervisor to stand down rather than respawn
        # us every few seconds.
        return DaemonLoopDeclined()
    try:
        await async_market_loop(state)
    finally:
        _daemon_shutdown_bookkeeping(state)
    return None


def run():
    """Main daemon entry point (standalone process)."""
    state = _daemon_startup_bookkeeping(install_signal_handlers=True)
    if state is None:
        return
    # Arm fail-closed spend enforcement in this standalone process too.
    try:
        from forven.model_selection import ensure_enforcement_armed

        ensure_enforcement_armed()
        asyncio.run(async_market_loop(state))
    finally:
        _daemon_shutdown_bookkeeping(state)


if __name__ == "__main__":
    run()
