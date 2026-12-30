"""HyperLiquid exchange connector — order execution via official Python SDK."""

import hashlib
import json
import logging
import math
import os
from pathlib import Path
import inspect
import asyncio
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from typing import Any, Protocol
import urllib.error
import urllib.request

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7
from eth_account import Account
from hyperliquid.exchange import Exchange
from hyperliquid.info import Info
from hyperliquid.utils import constants
from hyperliquid.utils.types import Cloid

from forven.config import get_execution_mode, load_config
from forven.circuit_breaker import hl_price_breaker, hl_trade_breaker, hl_account_breaker
from forven.db import get_db_best_effort, kv_get
from forven.exchange.entry_guard import EntryBound, NettingAdjustment, require_incumbent_signer
from forven.portfolio import maker_close

log = logging.getLogger("forven.exchange.hl")

# Tick sizes per asset
TICK_SIZES = {"BTC": 1.0, "ETH": 0.1, "SOL": 0.001}
_HL_CRED_KEYS = ("HL_API_SECRET", "HL_API_KEY", "HL_WALLET_ADDRESS", "USE_TESTNET")
_AGENT_AUTH_CACHE_TTL_SECONDS = 60.0
_AGENT_AUTH_CACHE: dict[tuple[str, str, str], tuple[float, bool]] = {}
_INFO_CLIENT_CACHE: dict[str, "HyperliquidInfoClient"] = {}
_DIRECT_INFO_CLIENT_CACHE: dict[str, "_HyperliquidDirectInfoClient"] = {}
_DIRECT_INFO_FALLBACK_URLS: set[str] = set()
_SANITIZED_EXCHANGE_FALLBACK_URLS: set[str] = set()
_EXCHANGE_BOOTSTRAP_CACHE: dict[str, dict[str, Any]] = {}
_FALLBACK_WARNING_KEYS: set[str] = set()
_LIMIT_ORDER_STALE_WARN_PCT = 0.02
_LIMIT_ORDER_STALE_REJECT_PCT = 0.05
# M8: hard ceiling on emergency-close slippage so escalation can never exceed a
# price the exchange would reject for oracle-deviation (kept under HL's band).
_MAX_EMERGENCY_SLIPPAGE_FRAC = 0.10  # 1000 bps
# LOE-1: a resting stop/TP trigger order is a trigger-MARKET, but Hyperliquid
# still wants a limit_px as the post-trigger fill cap. Setting limit_px ==
# triggerPx degrades the protective stop into a stop-LIMIT-at-trigger that can
# fail to fill in the exact fast move it exists to protect against. Widen the
# cap aggressively PAST the trigger (sell-stop caps below, buy-stop caps above)
# so the post-trigger market fill is guaranteed; triggerPx stays at the true stop.
_PROTECTIVE_STOP_SLIP_FRAC = 0.05  # 500 bps fill cap past the trigger price

# M5: serialize all SIGNED order submissions process-wide and hand out strictly
# increasing nonces. Forven signs everything with ONE master key (vault-routed
# orders included), so a single process-wide nonce counter is correct; the SDK
# reads nonce = get_timestamp_ms() at submit time, so two submissions in the same
# millisecond would otherwise collide. The lock is held only across the signed
# HTTP POST (bounded by the 15s client timeout), so it bounds — not blocks —
# throughput, and read-only calls (mids/positions/orders/fills) stay concurrent.
_HL_SUBMIT_LOCK = threading.Lock()
_HL_NONCE_LOCK = threading.Lock()
_HL_LAST_NONCE = 0
_HL_NONCE_INSTALLED = False
# Bounded 429 (rate-limit) retry, distinct from outages: a 429 must NOT trip the
# trade breaker the way a real connectivity failure does.
_HL_RATELIMIT_MAX_ATTEMPTS = 3
_HL_RATELIMIT_BASE_BACKOFF_SECONDS = 0.5
_HL_RATELIMIT_MAX_BACKOFF_SECONDS = 4.0


def _next_nonce() -> int:
    """Strictly-increasing millisecond nonce, safe across same-ms / clock-back jumps."""
    global _HL_LAST_NONCE
    with _HL_NONCE_LOCK:
        ts = int(time.time() * 1000)
        n = ts if ts > _HL_LAST_NONCE else _HL_LAST_NONCE + 1
        _HL_LAST_NONCE = n
        return n


def _install_monotonic_nonce() -> None:
    """Point the SDK's exchange module at our monotonic nonce (idempotent).

    bulk_orders / order / cancel / update_leverage all call the module-global
    get_timestamp_ms() in hyperliquid.exchange; rebinding it once covers every
    signed path uniformly.
    """
    global _HL_NONCE_INSTALLED
    if _HL_NONCE_INSTALLED:
        return
    try:
        import hyperliquid.exchange as _hl_exchange
        if hasattr(_hl_exchange, "get_timestamp_ms"):
            _hl_exchange.get_timestamp_ms = _next_nonce
            _HL_NONCE_INSTALLED = True
    except Exception as exc:  # pragma: no cover - defensive
        log.debug("Could not install monotonic nonce: %s", exc)


def _is_rate_limited(exc: Exception) -> bool:
    """Only a confirmed HTTP rejection permits retrying a signed POST."""
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return type(status) is int and status == 429 and not isinstance(exc, TimeoutError)


def _is_transient_upstream(exc: Exception) -> bool:
    """True for a TRANSIENT upstream/gateway/connection failure on a READ.

    Hyperliquid testnet emits frequent bursty 504 'Gateway Timeout' (and 502/503,
    REST/connection timeouts) that are NOT real outages — but, unlike a 429, they
    were counting as hard breaker failures, so a 4-in-a-row burst tripped the
    shared hl_account breaker and froze reconciliation/trading. Treating these as
    transient (bounded retry, no breaker trip) on the READ path keeps the account
    breaker closed through ordinary gateway flakiness; a genuinely-sustained
    outage still re-raises after the bounded retries (so can_open Rule 0c and the
    reconcile soft-state still see a failure and fail-closed).

    Deliberately NOT applied to the signed-submit path (_submit): a 504 mid-submit
    on a non-idempotent open is ambiguous and a blind retry risks a duplicate order.
    """
    status = getattr(exc, "status_code", None)
    if status in (502, 503, 504):
        return True
    if isinstance(exc, TimeoutError):
        return True
    text = str(exc).lower()
    markers = (
        "502", "503", "504",
        "gateway timeout", "bad gateway", "service unavailable",
        "temporarily unavailable", "timed out", "timeout",
        "connection reset", "connection aborted", "connection refused",
        "remote end closed", "max retries", "read timed out",
    )
    return any(marker in text for marker in markers)


class _PayloadVeto(ValueError):
    """Raised only by local validation before an SDK attempt."""


@contextmanager
def _submission_turn(
    expires_at: float | None,
    refresh: Callable[[], None] | None,
) -> Iterator[None]:
    """Do not spend queued entry authority after a halt or account change.

    Wait at most until expiry for a busy signer. Recheck *outside* the
    signing lock so an exit never queues behind entry database or network
    checks. If another writer takes the next turn, decline this entry.
    """
    if expires_at is None and refresh is None:
        with _HL_SUBMIT_LOCK:
            yield
        return
    if not _HL_SUBMIT_LOCK.acquire(blocking=False):
        if refresh is None:
            raise _PayloadVeto("signer_wait_expired")
        if expires_at is None:
            # A maker close has no entry deadline. After waiting, revalidate
            # its account and durable order claim outside the signer lock.
            _HL_SUBMIT_LOCK.acquire()
        else:
            remaining = expires_at - time.monotonic()
            if not math.isfinite(remaining) or remaining <= 0 or not _HL_SUBMIT_LOCK.acquire(timeout=remaining):
                raise _PayloadVeto("signer_wait_expired")
        _HL_SUBMIT_LOCK.release()
        try:
            refresh()
        except Exception as exc:
            raise _PayloadVeto("queued_authorization_changed") from exc
        if not _HL_SUBMIT_LOCK.acquire(blocking=False):
            raise _PayloadVeto("signer_busy")
    try:
        yield
    finally:
        _HL_SUBMIT_LOCK.release()


def _submit(
    name: str, breaker: Any, fn: Callable[..., Any], *args: Any,
    _entry_check: Callable[[], None] | None = None, _retry_check: Callable[[], None] | None = None,
    _entry_expiry: float | None = None, **kwargs: Any,
) -> Any:
    """Serialize a SIGNED submission + bounded 429 backoff that doesn't trip the breaker.

    Holds the process-wide submit lock ONLY across each signed POST (not across
    the 429 backoff sleeps), so nonces stay ordered and a routine order stuck in
    rate-limit backoff cannot block the emergency-close path. A 429 is a
    rate-limit, NOT an outage: it is retried with bounded backoff and must NOT
    record a breaker failure (the inlined breaker logic exempts it) — otherwise a
    rate-limit burst would trip hl_trade_breaker and block the kill-switch
    flatten. All other errors keep the existing breaker semantics (real outages
    still open the breaker). Nonce monotonicity is preserved by _next_nonce even
    while the lock is released during backoff.
    """
    require_incumbent_signer()
    _install_monotonic_nonce()
    # Direct reduce-only orders use a mutable SDK order-type dictionary.
    # Preserve the signed time-in-force and client ID across 429 retries.
    close_leg = name in ("close_position", "close_position_maker") and len(args) == 5
    if close_leg:
        from copy import deepcopy

        sealed_close = (deepcopy(args[4]), str(kwargs.get("cloid")))
    last_exc: Exception | None = None
    for attempt in range(1, _HL_RATELIMIT_MAX_ATTEMPTS + 1):
        if _retry_check is not None:
            try:
                _retry_check()
            except Exception as exc:
                raise _PayloadVeto("retry_authorization_changed") from exc
        with _submission_turn(_entry_expiry, _retry_check):
            if close_leg and (args[4], str(kwargs.get("cloid"))) != sealed_close:
                raise _PayloadVeto("close_payload_changed")
            if _entry_check is not None:
                try:
                    _entry_check()  # No network, DB or waiting under the signing lock.
                except ValueError as exc:
                    raise _PayloadVeto(str(exc)) from exc
            if not breaker.can_execute():
                if _entry_check is not None or _retry_check is not None:
                    raise _PayloadVeto("signer_circuit_open")
                raise RuntimeError(f"circuit breaker '{name}' is open")
            # Recheck after waiting, payload construction and each retry.
            require_incumbent_signer()
            try:
                result = fn(*args, **kwargs)
                breaker.record_success()
                return result
            except Exception as exc:
                if not _is_rate_limited(exc):
                    log.warning("HyperLiquid %s call failed: %s", name, exc)
                    breaker.record_failure()
                    raise
                last_exc = exc  # rate-limited: do NOT record a breaker failure
        if attempt >= _HL_RATELIMIT_MAX_ATTEMPTS:
            break
        backoff = min(
            _HL_RATELIMIT_BASE_BACKOFF_SECONDS * (2 ** (attempt - 1)),
            _HL_RATELIMIT_MAX_BACKOFF_SECONDS,
        )
        log.warning("HyperLiquid rate-limited (429) on %s; backoff %.2fs (attempt %d)", name, backoff, attempt)
        time.sleep(backoff)
    # Every attempt received an explicit refusal. An owner holding a durable
    # claim can release its own request without waiting for a nonexistent fill.
    if last_exc is not None and _retry_check is not None:
        raise _PayloadVeto("HTTP 429 on all attempts") from last_exc
    raise last_exc if last_exc is not None else RuntimeError(f"{name}: rate-limited")


class HyperliquidInfoClient(Protocol):
    """Subset of HyperLiquid info methods used by Forven."""

    def all_mids(self, dex: str = "") -> Any:
        ...

    def extra_agents(self, user: str) -> Any:
        ...

    def open_orders(self, address: str, dex: str = "") -> Any:
        ...

    def frontend_open_orders(self, address: str, dex: str = "") -> Any:
        ...

    def spot_meta(self) -> Any:
        ...

    def spot_user_state(self, address: str) -> Any:
        ...

    def user_state(self, address: str, dex: str = "") -> Any:
        ...

    def query_order_by_oid(self, address: str, oid: int) -> Any:
        ...

    def query_order_by_cloid(self, address: str, cloid: Cloid) -> Any:
        ...

    def user_fills(self, address: str) -> Any:
        ...

    def user_fills_by_time(self, address: str, start_time: int, end_time: int | None = None) -> Any:
        ...


class _HyperliquidDirectInfoClient:
    """Direct `/info` client used when the SDK bootstrap fails on malformed metadata."""

    def __init__(self, url: str, *, timeout: int = 15):
        self.base_url = str(url).rstrip("/")
        self.timeout = max(int(timeout), 1)
        self._spot_meta_cache: Any = None

    def _post(self, payload: dict) -> Any:
        request = urllib.request.Request(
            f"{self.base_url}/info",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.loads(response.read())

    def all_mids(self, dex: str = "") -> Any:
        return self._post({"type": "allMids", "dex": dex})

    def extra_agents(self, user: str) -> Any:
        return self._post({"type": "extraAgents", "user": user})

    def open_orders(self, address: str, dex: str = "") -> Any:
        return self._post({"type": "openOrders", "user": address, "dex": dex})

    def spot_meta(self) -> Any:
        if self._spot_meta_cache is None:
            self._spot_meta_cache = self._post({"type": "spotMeta"})
        return self._spot_meta_cache

    def spot_user_state(self, address: str) -> Any:
        return self._post({"type": "spotClearinghouseState", "user": address})

    def user_state(self, address: str, dex: str = "") -> Any:
        return self._post({"type": "clearinghouseState", "user": address, "dex": dex})

    def query_order_by_oid(self, address: str, oid: int) -> Any:
        return self._post({"type": "orderStatus", "user": address, "oid": oid})

    def query_order_by_cloid(self, address: str, cloid: Cloid) -> Any:
        return self._post({"type": "orderStatus", "user": address, "oid": cloid.to_raw()})

    # HL-FILLS-1: the fill ledger was MISSING from this client, so every
    # get_user_fills() call on the direct-/info fallback path (the DOCUMENTED
    # normal path on testnet, whose spot-meta quirk breaks the SDK bootstrap)
    # raised AttributeError and returned [] — silently disabling exit-price
    # recovery, which stamps ghost-recovered closes at the reconcile-time mid
    # instead of the true fill.
    def user_fills(self, address: str) -> Any:
        return self._post({"type": "userFills", "user": address})

    def user_fills_by_time(self, address: str, start_time: int, end_time: int | None = None) -> Any:
        payload: dict[str, Any] = {
            "type": "userFillsByTime",
            "user": address,
            "startTime": int(start_time),
        }
        if end_time is not None:
            payload["endTime"] = int(end_time)
        return self._post(payload)


def _warn_once(key: str, message: str, *args: object) -> None:
    if key in _FALLBACK_WARNING_KEYS:
        return
    _FALLBACK_WARNING_KEYS.add(key)
    # These are EXPECTED fallback notices (e.g. the testnet spot-meta
    # "list index out of range" quirk that is transparently handled by the
    # direct /info client + sanitized-meta retry). Logging them at WARNING made
    # operators think the exchange was broken when it is fully functional, so we
    # emit at INFO. Genuine connectivity failures still surface elsewhere.
    log.info(message, *args)


def _get_direct_info_client(url: str) -> _HyperliquidDirectInfoClient:
    normalized_url = str(url).rstrip("/")
    client = _DIRECT_INFO_CLIENT_CACHE.get(normalized_url)
    if client is None:
        client = _HyperliquidDirectInfoClient(normalized_url)
        _DIRECT_INFO_CLIENT_CACHE[normalized_url] = client
    return client


def _sanitize_spot_meta(spot_meta: Any) -> Any:
    """Drop malformed spot pairs whose token indexes point past the token table."""
    if not isinstance(spot_meta, dict):
        return spot_meta

    tokens = spot_meta.get("tokens")
    universe = spot_meta.get("universe")
    if not isinstance(tokens, list) or not isinstance(universe, list):
        return spot_meta

    token_count = len(tokens)
    sanitized_universe = []
    dropped = 0
    for row in universe:
        if not isinstance(row, dict):
            dropped += 1
            continue
        pair = row.get("tokens")
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            dropped += 1
            continue
        try:
            base = int(pair[0])
            quote = int(pair[1])
        except (TypeError, ValueError) as exc:
            log.warning(
                "Dropping malformed HyperLiquid spot pair token indexes %r: %s",
                pair,
                exc,
            )
            dropped += 1
            continue
        if base < 0 or quote < 0 or base >= token_count or quote >= token_count:
            dropped += 1
            continue
        sanitized_universe.append(row)

    if not dropped:
        return spot_meta

    sanitized = dict(spot_meta)
    sanitized["universe"] = sanitized_universe
    return sanitized


_EXCHANGE_BOOTSTRAP_TTL_SECONDS = 300.0
_EXCHANGE_BOOTSTRAP_LOCK = threading.Lock()
_EXCHANGE_BOOTSTRAP_WARMING: set[str] = set()


def _get_cached_exchange_bootstrap(url: str) -> dict[str, Any] | None:
    """Return cached (meta, spot_meta) for url if fresh within TTL, else None."""
    normalized_url = str(url).rstrip("/")
    with _EXCHANGE_BOOTSTRAP_LOCK:
        entry = _EXCHANGE_BOOTSTRAP_CACHE.get(normalized_url)
        if not isinstance(entry, dict):
            return None
        cached_at = entry.get("_cached_at")
        if cached_at is not None and (time.monotonic() - float(cached_at)) > _EXCHANGE_BOOTSTRAP_TTL_SECONDS:
            _EXCHANGE_BOOTSTRAP_CACHE.pop(normalized_url, None)
            return None
        meta = entry.get("meta")
        spot_meta = entry.get("spot_meta")
        if meta is None or spot_meta is None:
            return None
        return {"meta": meta, "spot_meta": spot_meta}


def _build_exchange_sdk_bootstrap(url: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch and cache sanitized metadata for SDK Exchange bootstrap (5-minute TTL)."""
    normalized_url = str(url).rstrip("/")
    if not force_refresh:
        cached = _get_cached_exchange_bootstrap(normalized_url)
        if cached is not None:
            return cached
    client = _get_direct_info_client(normalized_url)
    meta = client._post({"type": "meta"})
    spot_meta = _sanitize_spot_meta(client.spot_meta())
    bootstrap = {"meta": meta, "spot_meta": spot_meta}
    with _EXCHANGE_BOOTSTRAP_LOCK:
        _EXCHANGE_BOOTSTRAP_CACHE[normalized_url] = {
            **bootstrap,
            "_cached_at": time.monotonic(),
        }
    return dict(bootstrap)


def _warm_exchange_bootstrap_async(url: str) -> None:
    """Populate the 5-minute meta/spot_meta cache in the background after cold SDK init."""
    normalized_url = str(url).rstrip("/")
    if _get_cached_exchange_bootstrap(normalized_url) is not None:
        return
    with _EXCHANGE_BOOTSTRAP_LOCK:
        if normalized_url in _EXCHANGE_BOOTSTRAP_WARMING:
            return
        _EXCHANGE_BOOTSTRAP_WARMING.add(normalized_url)

    def _worker() -> None:
        try:
            _build_exchange_sdk_bootstrap(normalized_url)
        except Exception as exc:
            log.debug("Background HyperLiquid SDK bootstrap warm skipped for %s: %s", normalized_url, exc)
        finally:
            with _EXCHANGE_BOOTSTRAP_LOCK:
                _EXCHANGE_BOOTSTRAP_WARMING.discard(normalized_url)

    threading.Thread(target=_worker, name="hl-bootstrap-warm", daemon=True).start()


def _normalize_address(value) -> str:
    return str(value or "").strip().lower()


def _addresses_equal(left, right) -> bool:
    normalized_left = _normalize_address(left)
    normalized_right = _normalize_address(right)
    return bool(normalized_left and normalized_right and normalized_left == normalized_right)


def _is_agent_trading_on_behalf(main_wallet: str, agent_wallet: str) -> bool:
    normalized_main = _normalize_address(main_wallet)
    normalized_agent = _normalize_address(agent_wallet)
    return bool(normalized_main and normalized_agent and normalized_main != normalized_agent)


def _cache_agent_auth(main_wallet: str, agent_wallet: str, url: str, authorized: bool) -> None:
    cache_key = (_normalize_address(main_wallet), _normalize_address(agent_wallet), str(url))
    _AGENT_AUTH_CACHE[cache_key] = (time.time(), bool(authorized))


def _cached_agent_auth(main_wallet: str, agent_wallet: str, url: str) -> bool | None:
    cache_key = (_normalize_address(main_wallet), _normalize_address(agent_wallet), str(url))
    cached = _AGENT_AUTH_CACHE.get(cache_key)
    if not cached:
        return None
    checked_at, authorized = cached
    if (time.time() - checked_at) > _AGENT_AUTH_CACHE_TTL_SECONDS:
        _AGENT_AUTH_CACHE.pop(cache_key, None)
        return None
    return bool(authorized)


def _is_agent_authorized(info: HyperliquidInfoClient, main_wallet: str, agent_wallet: str, url: str) -> bool:
    """Check whether `agent_wallet` is approved to trade on behalf of `main_wallet`."""
    if not _is_agent_trading_on_behalf(main_wallet, agent_wallet):
        return True

    cached = _cached_agent_auth(main_wallet, agent_wallet, url)
    if cached is not None:
        return cached

    if not hasattr(info, "extra_agents"):
        # Older SDK versions may not expose extra_agents; fail open and let exchange respond.
        return True

    try:
        payload = info.extra_agents(main_wallet)
    except (OSError, TimeoutError, TypeError, ValueError, RuntimeError, urllib.error.URLError) as exc:
        log.warning(
            "Could not verify HyperLiquid agent authorization for %s -> %s: %s",
            main_wallet,
            agent_wallet,
            exc,
        )
        return True

    authorized = False
    if isinstance(payload, list):
        for row in payload:
            if not isinstance(row, dict):
                continue
            if _addresses_equal(row.get("address"), agent_wallet):
                authorized = True
                break

    _cache_agent_auth(main_wallet, agent_wallet, url, authorized)
    return authorized


def _ensure_agent_authorized_for_trading(
    exchange: Exchange,
    info: HyperliquidInfoClient,
    main_wallet: str,
    url: str,
) -> None:
    """Fail fast with a clear remediation message when delegated trading is not linked."""
    agent_wallet = str(getattr(getattr(exchange, "wallet", None), "address", "") or "").strip()
    if not _is_agent_trading_on_behalf(main_wallet, agent_wallet):
        return
    if _is_agent_authorized(info, main_wallet, agent_wallet, url):
        return
    raise RuntimeError(
        "HyperLiquid API wallet is not approved for the configured main wallet. "
        f"Main wallet: {main_wallet}; API wallet: {agent_wallet}. "
        "Run a one-time agent approval transaction from the main wallet, then retry."
    )


def _is_truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}


_MAINNET_ARMING_WARNED = False


def mainnet_arming_state() -> dict:
    """Whether REAL-MONEY order placement is armed, and what that permits.

    OPS-4: ``FORVEN_ALLOW_MAINNET`` is the single switch between "every order is
    refused unless it resolves to testnet" and "orders can spend real funds", but
    it was read exactly once, deep inside ``_assert_execution_allowed`` — never
    logged, never surfaced. A live-armed instance was indistinguishable from a
    testnet-only one. This is the read-only export for the health surface;
    ``_assert_execution_allowed`` additionally logs a WARNING the first time it
    observes the flag armed on a real mainnet order.
    """
    armed = _is_truthy(os.environ.get("FORVEN_ALLOW_MAINNET"))
    master_key_override = _is_truthy(os.environ.get("FORVEN_HL_ALLOW_MASTER_KEY"))
    state = {
        "flag": "FORVEN_ALLOW_MAINNET",
        "armed": armed,
        "permits": (
            "REAL-MONEY orders on the Hyperliquid MAINNET endpoint"
            if armed
            else "testnet orders only — any mainnet-resolving order is refused"
        ),
        "master_key_override_flag": "FORVEN_HL_ALLOW_MASTER_KEY",
        "master_key_override_armed": master_key_override,
    }
    state.update(_mainnet_arming_age())
    return state


# OPS-4 (second half). Visibility alone does not answer "should this STILL be
# armed?". FORVEN_ALLOW_MAINNET is a user-level env var, so an arming done for one
# deliberate session outlives every restart afterwards, and the failure mode is
# forgetting rather than deciding.
#
# A hard `armed_until` expiry was the audit's suggestion, and it is NOT the default
# here. This system runs UNATTENDED: an expiry that lapses at 03:00 stops live
# ENTRIES with nobody present to re-arm, converting a disclosure problem into a
# silent trading outage. (Exits are unaffected either way — the arming refusal is
# an entry guard only; see _assert_execution_allowed's exit_only contract.) So the
# expiry is available and opt-in, while the thing that is ALWAYS on is the age:
# how long this instance has been armed, surfaced in /api/health so a months-old
# arming is visible rather than inferred.
_ARMED_SINCE_KEY = "forven:mainnet:armed_since"


def _mainnet_arming_age() -> dict:
    """First-observation timestamp + age for the arming flag. Never raises."""
    from datetime import datetime, timezone

    if not _is_truthy(os.environ.get("FORVEN_ALLOW_MAINNET")):
        return {"armed_since": None, "armed_age_hours": None, "armed_expires_at": None}
    try:
        from forven.db import kv_get, kv_set_best_effort

        now = datetime.now(timezone.utc)
        since_raw = kv_get(_ARMED_SINCE_KEY)
        if not since_raw:
            # First time this instance has seen the flag armed. Record it rather
            # than the env var's mtime, which does not exist on Windows.
            since_raw = now.isoformat()
            kv_set_best_effort(_ARMED_SINCE_KEY, since_raw)
        since = datetime.fromisoformat(str(since_raw))
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        age_hours = round((now - since).total_seconds() / 3600.0, 1)

        expires_at = None
        try:
            from forven.config import get_settings

            window = float((get_settings() or {}).get("mainnet_arming_expiry_hours") or 0)
        except Exception:  # noqa: BLE001 — an unreadable setting means "no expiry"
            window = 0.0
        if window > 0:
            from datetime import timedelta

            expires_at = (since + timedelta(hours=window)).isoformat()
        return {
            "armed_since": since.isoformat(),
            "armed_age_hours": age_hours,
            "armed_expires_at": expires_at,
        }
    except Exception:  # noqa: BLE001 — diagnostics must never break the order path
        return {"armed_since": None, "armed_age_hours": None, "armed_expires_at": None}


def _assert_execution_allowed(testnet: bool, *, exit_only: bool = False) -> None:
    """Single chokepoint guarding every order-placing/cancelling call.

    Paper AND live modes both trade on Hyperliquid TESTNET (paper *is* testnet
    trading), so the only thing this blocks is an accidental MAINNET order: when a
    caller resolves ``testnet=False`` it must be backed by an explicit
    ``FORVEN_ALLOW_MAINNET=1`` opt-in, otherwise we refuse. This collapses the
    previous multi-caller "everyone remembers to pass testnet=True" convention into
    one auditable, unbypassable guard. Read-only functions (positions/account/mids)
    deliberately do NOT call this — they may legitimately read mainnet state.

    MAINNET-GUARD-1: callers MUST pass the CREDENTIAL-RESOLVED network
    (``_effective_testnet``), never their own requested flag — see that helper for
    the near-miss this closes.

    ``exit_only`` (MAINNET-GUARD-2): the arming REFUSAL is an entry guard, never an
    exit guard. Resolving the real network correctly widened this guard onto
    ``close_position`` — the reduce-only flatten the kill-switch calls WITHOUT a
    testnet kwarg (``risk.close_all_positions``), which previously sailed past on
    the ``testnet=True`` default. On a mainnet deployment that turned every
    emergency flatten into ``RuntimeError`` unless the operator had armed the flag,
    i.e. a system that cannot get OUT of a real position. Being unable to exit is
    strictly more dangerous than entering unarmed, so a reduce-only exit is always
    permitted; it is logged CRITICAL instead of raised. ``close_position`` and the
    reduce-only protective triggers (``place_protective_stop``,
    ``place_take_profit``) may pass this, as may ``cancel_order`` with
    ``protective_cleanup=True`` — never market/limit/leverage or a general cancel.

    STOP-GUARD-1: the protective triggers are always ``reduce_only=True``, so they
    can only shrink an existing position. Refusing them on an unarmed or lapsed
    arming left stop repairs, trailing ratchets and orphan emergency stops failing
    while the position stayed open, which is the same "cannot get out" hazard.
    """
    require_incumbent_signer()
    if testnet:
        return
    # Opt-in arming expiry (default OFF — see _mainnet_arming_age for why an
    # unattended system does not get a hard cutoff by default). When configured
    # and lapsed, the flag stops authorizing ENTRIES and this falls through to the
    # same refusal an unarmed instance gets. Exits are unaffected: the exit_only
    # carve-out below is evaluated after this, so a reduce-only flatten is still
    # permitted on an expired arming. An expiry that could strand real capital
    # would be worse than the staleness it guards against.
    _expired = False
    if _is_truthy(os.environ.get("FORVEN_ALLOW_MAINNET")):
        try:
            from datetime import datetime, timezone

            _exp = _mainnet_arming_age().get("armed_expires_at")
            if _exp:
                _deadline = datetime.fromisoformat(str(_exp))
                if _deadline.tzinfo is None:
                    _deadline = _deadline.replace(tzinfo=timezone.utc)
                _expired = datetime.now(timezone.utc) > _deadline
        except Exception:  # noqa: BLE001 — an unreadable expiry must not disarm a live instance
            _expired = False
        if _expired and not exit_only:
            raise RuntimeError(
                "Refusing to place a MAINNET order: FORVEN_ALLOW_MAINNET is set but the "
                "configured arming window (mainnet_arming_expiry_hours) has LAPSED. "
                "Re-arm deliberately by clearing the 'forven:mainnet:armed_since' key, or "
                "set mainnet_arming_expiry_hours to 0 to disable the expiry. Exits are "
                "still permitted."
            )
    if _is_truthy(os.environ.get("FORVEN_ALLOW_MAINNET")) and not _expired:
        # OPS-4: make the arming visible at least once per process, at the moment
        # it actually authorizes real money, rather than only in a config file.
        global _MAINNET_ARMING_WARNED
        if not _MAINNET_ARMING_WARNED:
            _MAINNET_ARMING_WARNED = True
            log.warning(
                "REAL-MONEY TRADING ARMED: a MAINNET order just passed the execution guard "
                "because FORVEN_ALLOW_MAINNET is set. Orders from this process can spend real "
                "funds. Unset the env var (and restart) to return to testnet-only."
            )
        return
    if exit_only:
        log.critical(
            "UNARMED MAINNET EXIT PERMITTED: a reduce-only exit resolved to the MAINNET "
            "endpoint while FORVEN_ALLOW_MAINNET is NOT set. Refusing it would strand real "
            "capital, so the exit proceeds. Real MAINNET funds are at risk on this instance — "
            "flatten and reconcile, then either arm the flag deliberately or repoint the "
            "credentials at testnet."
        )
        return
    raise RuntimeError(
        "Refusing to place a MAINNET order: resolved testnet=False but "
        "FORVEN_ALLOW_MAINNET is not set. This is the stable-release safety guard — "
        "set FORVEN_ALLOW_MAINNET=1 only when you intentionally trade real funds."
    )


def _assert_withdrawal_safe_wallet_for_mainnet(
    testnet: bool, main_wallet: str, agent_wallet: str
) -> None:
    """Live MAINNET trading must use a Hyperliquid API/agent wallet, not a master key.

    An API/agent wallet (created via ``approveAgent``) is protocol-barred from
    withdrawals and transfers, so even a full host compromise that exfiltrates the
    configured signing key is limited to *trading* — it cannot move funds off the
    exchange. A master-account private key, by contrast, can sign ``withdraw3`` /
    ``usdSend`` and drain the account. We therefore refuse to place REAL-money
    orders with a master key unless the operator explicitly accepts that exposure
    via ``FORVEN_HL_ALLOW_MASTER_KEY=1``. Paper/testnet is unaffected — no real
    funds, no withdrawal risk. ``main_wallet`` != ``agent_wallet`` (a distinct,
    on-chain-approved agent; approval itself is verified by
    ``_ensure_agent_authorized_for_trading``) is the agent-wallet signature.
    """
    if testnet:
        return
    if _is_agent_trading_on_behalf(main_wallet, agent_wallet):
        return  # distinct approved agent wallet — withdrawal-incapable by protocol
    if _is_truthy(os.environ.get("FORVEN_HL_ALLOW_MASTER_KEY")):
        log.warning(
            "HyperLiquid live trading with a MASTER-account key (withdrawal-capable): "
            "FORVEN_HL_ALLOW_MASTER_KEY override is set. A host compromise could move "
            "funds off the exchange with this key — prefer a separate API/agent wallet."
        )
        return
    raise RuntimeError(
        "Refusing live mainnet trading with a master-account private key. Hyperliquid "
        "API/agent wallets cannot withdraw or transfer, so the safe setup is a separate "
        "API wallet (approveAgent) plus your main wallet address in Settings. To trade "
        "with a withdrawal-capable master key anyway, set FORVEN_HL_ALLOW_MASTER_KEY=1."
    )


def _hl_encryption_disabled() -> bool:
    env_value = os.environ.get("FORVEN_HL_DISABLE_ENCRYPTION")
    if env_value is not None and str(env_value).strip():
        return _is_truthy(env_value)
    try:
        cfg = load_config()
        return _is_truthy(cfg.get("hl_disable_encryption"))
    except Exception:
        return False


def _looks_encrypted(value) -> bool:
    if not isinstance(value, str):
        return False
    parts = value.split(":")
    if len(parts) < 2:
        return False
    iv = parts[0]
    if len(iv) != 32:
        return False
    try:
        int(iv, 16)
    except ValueError:
        return False
    return True


def _read_settings_plain(raw: dict) -> dict:
    settings = {}
    for key in _HL_CRED_KEYS:
        if key in raw:
            settings[key] = str(raw[key]).strip() if key != "USE_TESTNET" else str(raw[key])
    return settings


def _load_creds_from_forven_settings() -> dict:
    try:
        settings = kv_get("forven:settings", {}) or {}
        secrets = kv_get("forven:settings:secrets", {}) or {}
    except Exception:
        return {}
    if not isinstance(settings, dict) or not isinstance(secrets, dict):
        return {}

    from forven.secret_storage import decrypt_secret
    raw_secret = str(secrets.get("hyperliquid_private_key", "") or "").strip()
    secret = decrypt_secret(raw_secret) if raw_secret else ""
    wallet = str(settings.get("hyperliquid_wallet", "") or "").strip()
    api_address = str(settings.get("hyperliquid_api_address", "") or "").strip()
    use_testnet = settings.get("hyperliquid_testnet")
    payload = {}
    if secret:
        payload["HL_API_SECRET"] = secret
    if api_address:
        payload["HL_API_KEY"] = api_address
    if wallet:
        payload["HL_WALLET_ADDRESS"] = wallet
    if use_testnet is not None:
        payload["USE_TESTNET"] = "true" if _is_truthy(use_testnet) else "false"
    return payload if payload else {}


def _load_creds_from_env() -> dict:
    def _read(name: str) -> str:
        return str(os.environ.get(name, "") or "").strip()

    env_map = {
        "HL_API_SECRET": _read("FORVEN_HL_API_SECRET") or _read("HL_API_SECRET"),
        "HL_API_KEY": _read("FORVEN_HL_API_KEY") or _read("HL_API_KEY"),
        "HL_WALLET_ADDRESS": _read("FORVEN_HL_WALLET_ADDRESS") or _read("HL_WALLET_ADDRESS"),
        "USE_TESTNET": _read("FORVEN_HL_USE_TESTNET") or _read("USE_TESTNET"),
    }
    has_secret = bool(env_map["HL_API_SECRET"])
    has_wallet = bool(env_map["HL_WALLET_ADDRESS"])
    if not has_secret and not has_wallet:
        return {}
    return {k: v for k, v in env_map.items() if v}


def _get_creds_path() -> str:
    """Get path to encrypted credentials directory from env/config or default."""
    path = os.environ.get("FORVEN_HL_CREDS_PATH")
    if not path:
        cfg = load_config()
        path = cfg.get("hl_creds_path")
    if not path:
        path = os.path.expanduser("~/.openclaw/workspace/trading/data")
    return path


def _decrypt_aes256cbc(ciphertext: str, key_hex: str) -> str:
    """Decrypt an AES-256-CBC encrypted value (iv:ciphertext hex format)."""
    parts = ciphertext.split(":")
    if len(parts) < 2 or len(parts[0]) != 32:
        return ciphertext  # not encrypted, return as-is

    iv = bytes.fromhex(parts[0])
    encrypted = bytes.fromhex(":".join(parts[1:]))
    key = bytes.fromhex(key_hex)

    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    padded = decryptor.update(encrypted) + decryptor.finalize()

    unpadder = PKCS7(128).unpadder()
    data = unpadder.update(padded) + unpadder.finalize()
    return data.decode("utf-8")


def _get_creds() -> dict:
    """Decrypt HyperLiquid credentials using native Python AES-256-CBC."""
    settings_creds = _load_creds_from_forven_settings()
    if settings_creds:
        return settings_creds

    env_creds = _load_creds_from_env()
    if env_creds:
        return env_creds

    creds_path = _get_creds_path()
    key_file = Path(creds_path) / ".key"
    settings_file = Path(creds_path) / "settings.json"

    if not settings_file.exists():
        raise FileNotFoundError(
            "HyperLiquid credentials are not configured. "
            "Set wallet/private key in Settings > HyperLiquid, "
            "or set FORVEN_HL_WALLET_ADDRESS/FORVEN_HL_API_SECRET env vars, "
            f"or provide legacy settings at {settings_file}"
        )
    raw = json.loads(settings_file.read_text())
    plain_settings = _read_settings_plain(raw)

    if _hl_encryption_disabled():
        return plain_settings

    if not key_file.exists():
        # Graceful compatibility path for plaintext settings.json.
        if plain_settings and not any(
            _looks_encrypted(plain_settings.get(k))
            for k in ("HL_API_SECRET", "HL_API_KEY", "HL_WALLET_ADDRESS")
            if plain_settings.get(k)
        ):
            log.warning(
                "HyperLiquid creds key missing; using plaintext settings.json at %s",
                settings_file,
            )
            return plain_settings
        raise FileNotFoundError(
            f"Encryption key not found: {key_file} "
            "(set FORVEN_HL_DISABLE_ENCRYPTION=1 for plaintext settings)"
        )

    key_hex = key_file.read_text().strip()
    settings = {}
    for k in _HL_CRED_KEYS:
        if k in raw:
            settings[k] = _decrypt_aes256cbc(str(raw[k]), key_hex)
    return settings


def _with_breaker(name: str, breaker, fn, *args, **kwargs):
    """Execute an API function through a circuit-breaker wrapper.

    Adds a bounded retry for TRANSIENT upstream/gateway failures (504/502/503,
    REST/connection timeouts) that does NOT trip the breaker — so a bursty testnet
    gateway blip no longer opens the shared hl_account breaker (which was the root
    cause of the overnight reconciliation/trading halt). After the bounded retries
    the error is re-raised WITHOUT recording a breaker failure, so a genuinely
    sustained outage still surfaces to the caller (reconcile soft-state + can_open
    Rule 0c fail-closed). Non-transient errors keep the original semantics: record
    a breaker failure and raise immediately.

    The PRICE breaker is exempt from the transient retry: get_all_mids relies on
    the breaker OPENING to switch to the cached last-known mids (its fast path for
    the emergency close), and inline retries would only add latency there.
    """
    retry_transient = getattr(breaker, "name", "") != "hl_price"
    last_exc: Exception | None = None
    for attempt in range(1, _HL_RATELIMIT_MAX_ATTEMPTS + 1):
        if not breaker.can_execute():
            raise RuntimeError(f"circuit breaker '{name}' is open")
        try:
            result = fn(*args, **kwargs)
            breaker.record_success()
            return result
        except Exception as exc:
            if retry_transient and _is_transient_upstream(exc):
                last_exc = exc
                if attempt < _HL_RATELIMIT_MAX_ATTEMPTS:
                    backoff = min(
                        _HL_RATELIMIT_BASE_BACKOFF_SECONDS * (2 ** (attempt - 1)),
                        _HL_RATELIMIT_MAX_BACKOFF_SECONDS,
                    )
                    log.info(
                        "HyperLiquid %s transient upstream error (attempt %d/%d): %s; retrying in %.2fs",
                        name, attempt, _HL_RATELIMIT_MAX_ATTEMPTS, exc, backoff,
                    )
                    time.sleep(backoff)
                    continue
                # Exhausted retries: re-raise WITHOUT tripping the breaker.
                log.warning(
                    "HyperLiquid %s call failed after %d transient retries: %s",
                    name, _HL_RATELIMIT_MAX_ATTEMPTS, exc,
                )
                raise
            log.warning("HyperLiquid %s call failed: %s", name, exc)
            breaker.record_failure()
            raise
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"{name}: transient upstream failure")


def _resolve_price_payload(payload):
    """Normalize various HyperLiquid all-mids payload formats."""
    prices = {}
    if not payload:
        return prices

    if isinstance(payload, dict):
        data_field = payload.get("data")
        if isinstance(data_field, dict):
            # Common websocket shapes:
            # {"channel":"allMids","data":{"BTC":"...","ETH":"..."}}
            # {"channel":"allMids","data":{"mids":{"BTC":"..."},"ts":...}}
            nested = data_field.get("mids") if isinstance(data_field.get("mids"), dict) else data_field
            nested_prices = _resolve_price_payload(nested)
            if nested_prices:
                return nested_prices
        if isinstance(data_field, list):
            payload = data_field
        else:
            payload = [payload]

    if isinstance(payload, list):
        for item in payload:
            if not isinstance(item, dict):
                continue
            coin = item.get("coin") or item.get("symbol") or item.get("asset")
            if coin and "price" in item:
                try:
                    prices[str(coin).upper()] = float(item["price"])
                except (TypeError, ValueError):
                    continue
                continue
            for k, v in item.items():
                if isinstance(k, str) and len(k) <= 5 and isinstance(v, (int, float, str)):
                    try:
                        prices[k.upper()] = float(v)
                    except (TypeError, ValueError):
                        continue

    elif isinstance(payload, dict):
        for k, v in payload.items():
            if not isinstance(k, str) or not v:
                continue
            if len(k) > 12:
                continue
            try:
                prices[k.upper()] = float(v)
            except (TypeError, ValueError):
                continue

    return prices


def _resolve_testnet_flag(default_testnet: bool, creds: dict | None = None) -> bool:
    if isinstance(creds, dict):
        raw = creds.get("USE_TESTNET")
        if raw is not None and str(raw).strip():
            return _is_truthy(raw)
    return bool(default_testnet)


def resolve_configured_testnet(default_testnet: bool | None = None) -> bool:
    """Resolve the active Hyperliquid network from execution mode + configured credentials."""
    if default_testnet is None:
        mode = str(get_execution_mode() or "paper").strip().lower()
        default_testnet = mode not in {"live", "mainnet"}
    try:
        creds = _get_creds()
    except Exception:
        creds = None
    return _resolve_testnet_flag(bool(default_testnet), creds)


def _effective_testnet(requested_testnet: bool) -> bool:
    """The network an order will ACTUALLY hit — resolved exactly like get_exchange.

    MAINNET-GUARD-1: the mainnet guard used to gate on the REQUESTED flag while
    ``get_exchange`` picks the endpoint from the CREDENTIAL-resolved flag
    (``_resolve_testnet_flag`` — a configured ``USE_TESTNET`` overrides the
    caller's argument). A caller passing ``testnet=True`` against
    mainnet-resolving credentials therefore sailed straight past
    ``_assert_execution_allowed`` and placed REAL MAINNET orders, with every log
    line and payload saying "testnet". Every execution path now resolves the
    network ONCE through here and gates (and prices, and routes) on THAT value,
    so the guard and the endpoint can never disagree again.

    A credential-load failure resolves to the requested flag, which is safe:
    ``get_exchange`` raises on the same failure, so no order is placed.
    """
    require_incumbent_signer()
    return resolve_configured_testnet(bool(requested_testnet))


# Hard timeout on every Hyperliquid HTTP call. The SDK defaults to NO timeout,
# so a stalled exchange POST would block the scanner/daemon thread for the whole
# session; this caps it so the breaker/retry logic can react.
_HL_HTTP_TIMEOUT_SECONDS = 15.0


def _build_info_client(url: str) -> HyperliquidInfoClient:
    normalized_url = str(url).rstrip("/")
    cached = _INFO_CLIENT_CACHE.get(normalized_url)
    if cached is not None:
        return cached

    if normalized_url in _DIRECT_INFO_FALLBACK_URLS:
        client = _get_direct_info_client(normalized_url)
        _INFO_CLIENT_CACHE[normalized_url] = client
        return client

    try:
        client = Info(normalized_url, skip_ws=True, timeout=_HL_HTTP_TIMEOUT_SECONDS)
    except IndexError as exc:
        _DIRECT_INFO_FALLBACK_URLS.add(normalized_url)
        _warn_once(
            f"info-bootstrap:{normalized_url}",
            "HyperLiquid SDK Info bootstrap failed for %s: %s; using direct /info fallback client",
            normalized_url,
            exc,
        )
        client = _get_direct_info_client(normalized_url)
    _INFO_CLIENT_CACHE[normalized_url] = client
    return client


def _get_account_info_client(testnet: bool = True) -> tuple[HyperliquidInfoClient, str]:
    """Resolve a read-only account info client and wallet address."""
    creds = _get_creds()
    wallet = str(creds.get("HL_WALLET_ADDRESS", "") or "").strip()
    secret = str(creds.get("HL_API_SECRET", "") or "").strip()
    if not wallet and secret:
        wallet = Account.from_key(secret).address
    if not wallet:
        raise RuntimeError(
            "HyperLiquid wallet address is not configured. "
            "Set Settings > HyperLiquid wallet address or FORVEN_HL_WALLET_ADDRESS."
        )
    use_testnet = _resolve_testnet_flag(testnet, creds)
    return _get_public_info_client(use_testnet), wallet


def _safe_float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _spot_token_lookup(info: HyperliquidInfoClient) -> dict[int, str]:
    lookup: dict[int, str] = {}
    if not hasattr(info, "spot_meta"):
        return lookup
    try:
        meta = info.spot_meta()
    except Exception:
        return lookup
    if not isinstance(meta, dict):
        return lookup
    tokens = meta.get("tokens")
    if not isinstance(tokens, list):
        return lookup
    for idx, token in enumerate(tokens):
        if not isinstance(token, dict):
            continue
        symbol = str(
            token.get("name")
            or token.get("coin")
            or token.get("symbol")
            or token.get("szDecimals")
            or ""
        ).strip()
        if not symbol:
            continue
        key = token.get("index")
        if isinstance(key, int):
            lookup[key] = symbol.upper()
            continue
        lookup[idx] = symbol.upper()
    return lookup


def _extract_spot_usdc_balance(info: HyperliquidInfoClient, wallet: str) -> tuple[float, float]:
    """Return (total_usdc, free_usdc) from spot wallet state.

    EQ-ATOMIC-1: a transport failure or malformed payload RAISES instead of
    reading as zero. Spot is a LEG of the spot+perp equity sum — a silent zero
    here served a perp-only "equity" ($8.13 for a $490 book) during the
    2026-07-28 429 storm, poisoned the book equity cache, and latched a false
    −48% daily halt. A client without the spot endpoint is feature absence,
    not a failed read — that still reads as zero.
    """
    if not hasattr(info, "spot_user_state"):
        return 0.0, 0.0
    payload = info.spot_user_state(wallet)
    if not isinstance(payload, dict):
        raise ValueError(f"spot state for {wallet} returned {type(payload).__name__}, not a dict")

    balances = payload.get("balances")
    if not isinstance(balances, list):
        raise ValueError(f"spot state for {wallet} carries no balances list")

    token_lookup = _spot_token_lookup(info)
    accepted_symbols = {"USDC", "USDT", "USD"}
    total_usd = 0.0
    free_usd = 0.0
    for row in balances:
        if not isinstance(row, dict):
            continue

        symbol = str(
            row.get("coin")
            or row.get("symbol")
            or row.get("asset")
            or row.get("name")
            or ""
        ).strip()
        if not symbol:
            token_id = row.get("token")
            token_idx = None
            if isinstance(token_id, int):
                token_idx = token_id
            elif isinstance(token_id, str):
                try:
                    token_idx = int(token_id)
                except (TypeError, ValueError):
                    token_idx = None
            if token_idx is not None:
                symbol = token_lookup.get(token_idx, "")
        symbol_up = symbol.upper()
        if symbol_up not in accepted_symbols:
            continue

        total = None
        for key in ("total", "balance", "amount", "free"):
            total = _safe_float(row.get(key))
            if total is not None:
                break
        if total is None:
            continue

        hold = _safe_float(row.get("hold"))
        locked = _safe_float(row.get("locked"))
        reserved = _safe_float(row.get("reserved"))
        unavailable = hold if hold is not None else locked if locked is not None else reserved
        free = total - unavailable if unavailable is not None else total
        if free < 0:
            free = 0.0

        total_usd += total
        free_usd += free

    return float(total_usd), float(free_usd)


def get_exchange(
    testnet: bool = True,
    *,
    vault_address: str | None = None,
) -> tuple[Exchange, HyperliquidInfoClient, str]:
    """Initialize HyperLiquid exchange and info clients.

    vault_address routes orders to a sub-account (Approach C direction books):
    the master private key still SIGNS, but orders execute on behalf of the
    sub-account, and the returned info address points at the sub-account so
    reads (positions, balance, open orders) target it too. None preserves the
    legacy single-wallet behavior exactly.
    """
    # This factory returns a signing SDK object even to callers doing reads.
    # The pool must use its own independent, non-signing inventory feed.
    require_incumbent_signer()
    creds = _get_creds()
    pk = str(creds.get("HL_API_SECRET", "") or "").strip()
    if not pk:
        raise RuntimeError(
            "HyperLiquid private key is required for trading operations. "
            "Set Settings > HyperLiquid private key or FORVEN_HL_API_SECRET."
        )
    main_wallet = str(creds.get("HL_WALLET_ADDRESS", "") or "").strip()
    configured_api_wallet = str(creds.get("HL_API_KEY", "") or "").strip()
    # Sanitize private key: strip whitespace, quotes, and ensure 0x prefix
    pk = pk.strip().strip("'\"")
    if not pk.startswith("0x"):
        pk = "0x" + pk
    try:
        account = Account.from_key(pk)
    except ValueError as exc:
        # Show which characters are invalid (without revealing the full key)
        hex_chars = set("0123456789abcdefABCDEF")
        bad_chars = sorted(set(c for c in pk[2:] if c not in hex_chars))
        raise RuntimeError(
            f"HyperLiquid private key contains invalid characters: {bad_chars}. "
            f"Key length (without 0x): {len(pk) - 2} (expected 64). "
            "Re-enter your private key in Settings > API Keys."
        ) from exc
    derived_api_wallet = str(account.address or "").strip()
    if configured_api_wallet and not _addresses_equal(configured_api_wallet, derived_api_wallet):
        raise RuntimeError(
            "HyperLiquid API address does not match the configured private key. "
            f"Configured API address: {configured_api_wallet}; "
            f"derived from private key: {derived_api_wallet}."
        )

    use_testnet = _resolve_testnet_flag(testnet, creds)
    url = constants.TESTNET_API_URL if use_testnet else constants.MAINNET_API_URL
    routed_vault = str(vault_address or "").strip()
    exchange_kwargs = {"account_address": main_wallet} if main_wallet else {}
    info_address = main_wallet if main_wallet else derived_api_wallet
    if routed_vault:
        # Route orders to the sub-account (master key signs), and target reads at
        # the sub-account address.
        exchange_kwargs["vault_address"] = routed_vault
        info_address = routed_vault
    exchange_kwargs["timeout"] = _HL_HTTP_TIMEOUT_SECONDS
    info_client = _build_info_client(url)

    cached_bootstrap = _get_cached_exchange_bootstrap(url)
    if cached_bootstrap is not None or url in _SANITIZED_EXCHANGE_FALLBACK_URLS:
        bootstrap = cached_bootstrap if cached_bootstrap is not None else _build_exchange_sdk_bootstrap(url)
        exchange = Exchange(
            account,
            url,
            meta=bootstrap.get("meta"),
            spot_meta=bootstrap.get("spot_meta"),
            **exchange_kwargs,
        )
        return exchange, info_client, info_address

    try:
        exchange = Exchange(account, url, **exchange_kwargs)
        # Warm the 5-minute (meta, spot_meta) cache in the background for the real SDK
        # so subsequent set_leverage / market_order / stop calls skip redundant /info fetches.
        if str(getattr(Exchange, "__module__", "")).startswith("hyperliquid."):
            _warm_exchange_bootstrap_async(url)
    except IndexError as exc:
        _SANITIZED_EXCHANGE_FALLBACK_URLS.add(url)
        _warn_once(
            f"exchange-bootstrap:{url}",
            "HyperLiquid SDK Exchange bootstrap failed for %s: %s; retrying with sanitized spot meta",
            url,
            exc,
        )
        bootstrap = _build_exchange_sdk_bootstrap(url, force_refresh=True)
        exchange = Exchange(
            account,
            url,
            meta=bootstrap.get("meta"),
            spot_meta=bootstrap.get("spot_meta"),
            **exchange_kwargs,
        )
    return exchange, info_client, info_address


def _configured_main_wallet() -> str:
    """The master wallet address (agent authorization always lives here, even
    when orders are routed to a sub-account)."""
    creds = _get_creds()
    wallet = str(creds.get("HL_WALLET_ADDRESS", "") or "").strip()
    if not wallet:
        secret = str(creds.get("HL_API_SECRET", "") or "").strip()
        if secret:
            try:
                wallet = Account.from_key(secret if secret.startswith("0x") else "0x" + secret).address
            except Exception:
                wallet = ""
    return wallet


def _exchange_for_trading(
    testnet: bool,
    *,
    vault_address: str | None = None,
) -> tuple[Exchange, HyperliquidInfoClient, str]:
    """get_exchange + agent-authorization, with sub-account routing.

    When routing to a sub-account (vault_address set), the returned address is
    the sub-account (so order/read calls target it), but the agent-authorization
    check is performed against the MASTER wallet — sub-accounts are controlled by
    the master, and `extra_agents` approval lives on the master.
    """
    # Pass vault_address only when routing, so the non-routed path calls
    # get_exchange with its exact legacy signature (byte-identical behavior).
    if vault_address:
        exchange, info, address = get_exchange(testnet, vault_address=vault_address)
        auth_wallet = _configured_main_wallet()
    else:
        exchange, info, address = get_exchange(testnet)
        auth_wallet = address
    _ensure_agent_authorized_for_trading(
        exchange, info, auth_wallet, str(getattr(exchange, "base_url", ""))
    )
    _agent_wallet = str(getattr(getattr(exchange, "wallet", None), "address", "") or "").strip()
    _assert_withdrawal_safe_wallet_for_mainnet(testnet, auth_wallet, _agent_wallet)
    return exchange, info, address


def _get_public_info_client(testnet: bool = True) -> HyperliquidInfoClient:
    """Public info client for read-only market data (no credentials required)."""
    url = constants.TESTNET_API_URL if testnet else constants.MAINNET_API_URL
    return _build_info_client(url)


def quantize_price(price: float, asset: str, url: str) -> float:
    """Round a price to a HyperLiquid-valid perp tick (M6).

    HL accepts a perp price with <= 5 significant figures AND <= (6 - szDecimals)
    decimal places. Precision is derived from exchange meta (reusing B1's
    szDecimals table/cache) instead of a hardcoded 3-asset tick table, so a
    sub-$1 or high-priced alt rounds correctly rather than being snapped to a
    wrong fixed 0.01 tick. Fails sensible for unknown assets (assume szDecimals 0
    so only the 5-sig-fig rule governs) — an over-precise price is rejected
    cleanly by the exchange; under-precision is impossible with this rule.
    """
    from forven.portfolio.sizing import perp_price_tick

    try:
        p = float(price)
    except (TypeError, ValueError):
        return price
    if p <= 0:
        return p

    asset_u = str(asset).strip().upper()
    table = _get_sz_decimals(url)
    szd = table.get(asset_u)
    if szd is None:
        szd = _SZ_DECIMALS_FALLBACK.get(asset_u)
    if szd is None:
        szd = 0  # most permissive perp precision; 5-sig-fig rule still applies

    q = float(perp_price_tick(p, int(szd)))
    # Never emit a 0/negative price for a positive input (a sub-tick price would
    # otherwise round to 0.0, which the exchange rejects). Fall back to the raw
    # positive price rather than an invalid 0.
    if q <= 0:
        return p
    return q


def round_to_tick(price: float, asset: str, url: str | None = None) -> float:
    """Round price to a valid exchange tick.

    With ``url`` (the live order path) the tick is derived from exchange meta via
    quantize_price (M6). Without a url (legacy/no-exchange callers) it falls back
    to the static TICK_SIZES table, byte-identical to the pre-M6 behavior.
    """
    if url:
        return quantize_price(price, asset, url)
    if asset not in TICK_SIZES:
        log.warning(
            "round_to_tick: no tick size for %s and no exchange url; using fallback "
            "0.01. Pass the exchange url to derive precision from meta.",
            asset,
        )
    tick = TICK_SIZES.get(asset, 0.01)
    return round(round(price / tick) * tick, 10)


# Per-asset order-size precision (szDecimals) from exchange meta. Hyperliquid
# rejects an order whose size doesn't match the asset's szDecimals ("Order has
# invalid size"), so every order size MUST be quantized to this before submit.
_SZ_DECIMALS_CACHE: dict[str, dict[str, int]] = {}
_SZ_DECIMALS_AT: dict[str, float] = {}
_SZ_DECIMALS_MAX_AGE_SECONDS = 300
# Conservative static fallback, used only if meta() is unreachable.
_SZ_DECIMALS_FALLBACK = {"BTC": 5, "ETH": 4, "SOL": 2}


def _get_sz_decimals(url: str) -> dict[str, int]:
    key = str(url or "").rstrip("/")
    cached = _SZ_DECIMALS_CACHE.get(key)
    if cached is not None and 0 <= time.monotonic() - _SZ_DECIMALS_AT.get(key, float("-inf")) < _SZ_DECIMALS_MAX_AGE_SECONDS:
        return cached
    table: dict[str, int] = {}
    try:
        meta = _get_direct_info_client(key)._post({"type": "meta"})
        universe = meta.get("universe", []) if isinstance(meta, dict) else []
        for a in universe:
            if not isinstance(a, dict):
                continue
            name = str(a.get("name") or "").strip().upper()
            szd = a.get("szDecimals")
            if name and type(szd) is int and 0 <= szd <= 8:
                table[name] = szd
    except Exception as exc:
        log.warning("Could not fetch szDecimals from exchange meta (%s): %s", key, exc)
    # Only memoize a POPULATED table. HL meta always returns a non-empty
    # universe, so an empty table means the fetch failed — caching it would
    # permanently fail-close every non-fallback asset for the whole process on a
    # single transient blip. Leave it uncached so the next order retries.
    if table:
        _SZ_DECIMALS_CACHE[key] = table
        _SZ_DECIMALS_AT[key] = time.monotonic()
    return table


def quantize_size(asset: str, size: float, url: str) -> float:
    """Round an order size DOWN to the asset's szDecimals. Returns 0.0 if the
    size rounds away to nothing or the asset's precision is unknown — the caller
    MUST refuse the order in that case (fail closed rather than send a size the
    exchange will reject)."""
    from decimal import Decimal, ROUND_DOWN

    asset_u = str(asset).strip().upper()
    table = _get_sz_decimals(url)
    szd = table.get(asset_u)
    if szd is None:
        szd = _SZ_DECIMALS_FALLBACK.get(asset_u)
    if szd is None:
        log.warning("quantize_size: no szDecimals for %s; refusing order (fail closed)", asset_u)
        return 0.0
    try:
        q = Decimal(str(size)).quantize(Decimal(1).scaleb(-int(szd)), rounding=ROUND_DOWN)
        return float(q)
    except Exception:
        return 0.0


def _resolve_exchange_url(exchange) -> str:
    url = str(getattr(exchange, "base_url", "") or "").rstrip("/")
    return url or constants.MAINNET_API_URL


def _extract_fill_price(result: dict, status_index: int = 0) -> float | None:
    """Extract the actual fill price (avgPx) from a HyperLiquid order response."""
    try:
        response = result.get("response", {})
        data = response.get("data", {}) if isinstance(response, dict) else {}
        statuses = data.get("statuses", []) if isinstance(data, dict) else []
        if statuses and len(statuses) > status_index and isinstance(statuses[status_index], dict):
            filled = statuses[status_index].get("filled", {})
            if isinstance(filled, dict) and not isinstance(filled.get("avgPx"), bool):
                price = float(filled["avgPx"])
                return price if math.isfinite(price) and price > 0 else None
    except (ValueError, TypeError, KeyError, IndexError, OverflowError):
        pass
    return None


def _extract_fill_size(result: dict, status_index: int = 0) -> float | None:
    """Extract the actual filled size (totalSz) from a HyperLiquid order response.

    An IOC entry can partial-fill, so the filled size may be less than the
    requested size. Callers must persist this so stops/closes act on the real
    position, not the requested one.
    """
    try:
        response = result.get("response", {})
        data = response.get("data", {}) if isinstance(response, dict) else {}
        statuses = data.get("statuses", []) if isinstance(data, dict) else []
        if statuses and len(statuses) > status_index and isinstance(statuses[status_index], dict):
            filled = statuses[status_index].get("filled", {})
            if isinstance(filled, dict) and not isinstance(filled.get("totalSz"), bool):
                size = float(filled["totalSz"])
                return size if math.isfinite(size) and size > 0 else None
    except (ValueError, TypeError, KeyError, IndexError, OverflowError):
        pass
    return None


def _extract_bulk_order_ids(result: dict, order_labels: list[str]) -> dict[str, str]:
    if not isinstance(result, dict):
        return {}

    response = result.get("response")
    data = response.get("data") if isinstance(response, dict) else None
    statuses = data.get("statuses") if isinstance(data, dict) else None
    if not isinstance(statuses, list):
        return {}

    extracted: dict[str, str] = {}
    for label, status in zip(order_labels, statuses):
        if not isinstance(status, dict):
            continue
        raw_order_id = status.get("oid") or status.get("orderId") or status.get("order_id")
        if raw_order_id is None:
            for container_key in ("resting", "filled"):
                container = status.get(container_key)
                if not isinstance(container, dict):
                    continue
                raw_order_id = container.get("oid") or container.get("orderId") or container.get("order_id")
                if raw_order_id is not None:
                    break
        if raw_order_id is not None:
            extracted[str(label)] = str(raw_order_id)
    return extracted


def _first_status_error(result: dict) -> str | None:
    """The exchange's rejection reason from an order response, if any.

    HyperLiquid reports a rejected leg as a per-status ``{"error": ...}`` inside
    ``response.data.statuses`` (with a top-level ``status:"ok"``), or as a
    top-level ``{"status":"err","response":"..."}``. Returns the first such error
    so a single-order placer can fail CLOSED instead of returning a success-shaped
    payload that carries no order id.
    """
    if not isinstance(result, dict):
        return None
    top = str(result.get("error") or "").strip()
    if top:
        return top
    try:
        response = result.get("response")
        data = response.get("data") if isinstance(response, dict) else None
        statuses = data.get("statuses") if isinstance(data, dict) else None
        if isinstance(statuses, list):
            for st in statuses:
                if isinstance(st, dict) and str(st.get("error") or "").strip():
                    return str(st["error"]).strip()
        if str(result.get("status") or "").strip().lower() in ("err", "error"):
            resp = response if isinstance(response, str) else result.get("response")
            if isinstance(resp, str) and resp.strip():
                return resp.strip()
    except Exception:
        pass
    return None


def _confirmed_entry_rejection(result: object) -> str | None:
    """Only the entry leg or an unambiguous batch rejection can release risk."""
    if not isinstance(result, dict):
        return None
    response = result.get("response")
    data = response.get("data") if isinstance(response, dict) else None
    statuses = data.get("statuses") if isinstance(data, dict) else None
    if any(key in result for key in ("filled", "entry_price", "filled_size", "order_id", "entry_order_id")):
        return None
    if statuses is not None:
        first = statuses[0] if isinstance(statuses, list) and statuses else None
        if isinstance(first, dict) and set(first) == {"error"} and isinstance(first["error"], str):
            return first["error"].strip() or None
        return None
    if result.get("status") in ("err", "error") and (response is None or isinstance(response, str)):
        reason = result.get("error") or response
        if isinstance(reason, str):
            return reason.strip() or None
    return None


def _entry_acknowledged(result: object, client_id: str | None) -> bool:
    if not isinstance(result, dict) or result.get("status") != "ok" or result.get("error"):
        return False
    response = result.get("response")
    data = response.get("data") if isinstance(response, dict) else None
    statuses = data.get("statuses") if isinstance(data, dict) else None
    first = statuses[0] if isinstance(statuses, list) and statuses else None
    if not isinstance(first, dict) or "error" in first or ("filled" in first and "resting" in first):
        return False
    if any(
        isinstance(v, dict) and "cloid" in v and v["cloid"] != client_id
        for v in (first, first.get("filled"), first.get("resting"))
    ):
        return False
    identities = [
        value[k]
        for value in (first, first.get("filled"), first.get("resting"))
        if isinstance(value, dict)
        for k in ("oid", "orderId", "order_id")
        if k in value
    ]
    return bool(
        identities
        and all(type(v) in (int, str) and str(v).strip() not in ("", "0") for v in identities)
        and len({str(v) for v in identities}) == 1
    )


def _build_order_cloids(idempotency_key: str | None, order_labels: list[str]) -> dict[str, Cloid]:
    clo_ids: dict[str, Cloid] = {}
    base_key = str(idempotency_key or "").strip()
    if not base_key:
        return clo_ids

    for label in order_labels:
        seed = f"{base_key}:{str(label).strip().lower()}"
        digest = hashlib.md5(seed.encode("utf-8")).hexdigest()
        clo_ids[str(label)] = Cloid.from_str(f"0x{digest}")
    return clo_ids


def _attach_order_cloids(
    orders: list[dict[str, Any]],
    order_labels: list[str],
    idempotency_key: str | None,
) -> dict[str, str]:
    clo_ids = _build_order_cloids(idempotency_key, order_labels)
    if not clo_ids:
        return {}

    for label, order in zip(order_labels, orders):
        cloid = clo_ids.get(str(label))
        if cloid is None:
            continue
        order["cloid"] = cloid
    return {label: str(cloid) for label, cloid in clo_ids.items()}


def _require_bulk_order_ids(
    result: dict,
    *,
    order_labels: list[str],
    order_ids: dict[str, str],
    client_order_ids: dict[str, str] | None = None,
) -> None:
    missing_labels = [label for label in order_labels if str(label) not in order_ids]
    if not missing_labels:
        return

    error = str((result or {}).get("error") or "").strip()
    if error:
        return

    log.error(
        "HyperLiquid bulk order response missing IDs for %s. client_order_ids=%s response=%s",
        missing_labels,
        client_order_ids or {},
        result,
    )
    rejection = _first_status_error(result)
    if rejection:
        # The exchange answered but refused the order: say why, so the
        # operator sees e.g. "Order must have minimum value of $10" instead
        # of a generic missing-ID message.
        raise RuntimeError(f"HyperLiquid refused the order: {rejection}")
    raise RuntimeError(
        "Missing HyperLiquid order IDs for "
        + ", ".join(missing_labels)
        + ". Refusing to continue without exchange correlation IDs."
    )


def entry_prices(
    asset: str,
    reference: float,
    *,
    buy: bool,
    url: str,
    stop: float | None = None,
) -> tuple[float, float]:
    """Use identical tick rounding for sizing, the final IOC and its valuation ceiling.

    In shared-capital pool mode with a stop price, uses the unified slippage collar
    ``min(2.0%, max(0.10%, 0.10 * stop_dist))``; otherwise preserves the 2% IOC collar.
    """
    if not math.isfinite(reference) or reference <= 0:
        raise ValueError("invalid_reference")
    collar = 0.02
    if stop is not None and math.isfinite(stop) and stop > 0:
        from forven import shared_pool
        from forven.portfolio.pool_risk import price_grid
        from forven.portfolio.sizing import ONE, positive

        if shared_pool.pool_active():
            ref = positive(reference)
            delta = shared_pool.slippage_collar(abs(ref - positive(stop)) / ref)
            places = _get_sz_decimals(url).get(asset.upper())
            if places is None:
                raise ValueError("precision_unknown")
            # Inward rounding for the executable bound. Keep a conservative
            # upward valuation for both margin and the notional ceiling.
            limit = price_grid(ref * (ONE + delta if buy else ONE - delta), places, up=not buy)
            upper_value = price_grid(ref * (ONE + delta), places, up=True)
            if (buy and limit < ref) or (not buy and limit > ref):
                raise ValueError("nonmarketable_limit")
            return float(limit), float(upper_value)
    upper = round_to_tick(reference * (1.0 + collar), asset, url)
    worst = upper if buy else round_to_tick(reference * (1.0 - collar), asset, url)
    return worst, max(upper, reference)


def strict_bound(
    *,
    trade_id: str,
    strategy_id: str,
    asset: str,
    direction: str,
    units: float,
    reference: float,
    stop: float,
    testnet: bool,
    vault: str | None,
    netted: bool,
    manual: bool = False,
    take_profit: float | None = None,
    manual_request: str | None = None,
    pool_revision: str | None = None,
) -> EntryBound:
    """Freeze the adapter's price collar using the decision reference, never the next quote."""
    from decimal import Decimal
    from uuid import uuid4

    from forven.exchange.entry_guard import account_tag
    from forven.portfolio.sizing import positive

    if direction not in ("long", "short"):
        raise ValueError("invalid_direction")
    url = constants.TESTNET_API_URL if testnet else constants.MAINNET_API_URL
    coin = asset.upper()
    decimals = _get_sz_decimals(url).get(coin)
    if type(decimals) is not int or not 0 <= decimals <= 8:
        raise ValueError("precision_unknown")
    wallet = account_tag(vault or _configured_main_wallet())
    if not wallet:
        raise ValueError("account_unknown")
    buy = direction == "long"
    ref = positive(reference)
    rounded_stop = positive(round_to_tick(float(positive(stop)), coin, url))
    if (buy and rounded_stop >= ref) or (not buy and rounded_stop <= ref):
        raise ValueError("invalid_stop")
    worst_px, upper_px = entry_prices(coin, float(ref), buy=buy, url=url, stop=float(rounded_stop))
    worst, upper = positive(worst_px), positive(upper_px)
    target = (
        positive(round_to_tick(float(positive(take_profit)), coin, url)) if take_profit is not None else None
    )
    if target is not None and (target <= ref if buy else target >= ref):
        raise ValueError("invalid_target")
    quantity = positive(units)
    if quantity % Decimal(1).scaleb(-decimals):
        raise ValueError("invalid_lot")
    if quantity * min(worst, ref) < 10:
        raise ValueError("below_minimum")
    return EntryBound(
        trade_id=trade_id,
        strategy_id=strategy_id,
        asset=coin,
        buy=buy,
        units=quantity,
        reference=ref,
        worst_price=worst,
        upper_price=max(upper, ref),
        stop=rounded_stop,
        decimals=decimals,
        testnet=testnet,
        expires_at=time.monotonic() + _HL_HTTP_TIMEOUT_SECONDS,
        netted=netted,
        account_tag=wallet,
        exact_size=manual,
        pool_revision=pool_revision,
        take_profit=target,
        attempt=uuid4().hex,
        request_key=f"manual-open:{manual_request}" if manual_request else f"{trade_id}:open",
    )


def market_order(
    asset: str, side: str, size: float,
    stop_loss_price: float | None = None,
    take_profit_price: float | None = None,
    idempotency_key: str | None = None,
    testnet: bool = True,
    vault_address: str | None = None,
    *,
    entry_bound: EntryBound | None = None,
    maintenance: NettingAdjustment | None = None,
    testnet_sizing_check: Callable[[], None] | None = None,
    close_lot: tuple[str, float] | None = None,
    crossing_book: str | None = None,
    repair_check: Callable[[str, bool], None] | None = None,
) -> dict:
    """Place a market order (aggressive limit with 2% slippage).

    vault_address routes the order to a sub-account (Approach C direction book).
    """
    from forven.sim.clock import is_sim_active
    if is_sim_active():
        from forven.sim.mock_exchange import sim_market_order
        return sim_market_order(asset, side, size, stop_loss_price, take_profit_price)

    # MAINNET-GUARD-1: resolve the network ONCE, then guard/route/price off it.
    testnet = _effective_testnet(testnet)
    _assert_execution_allowed(testnet)
    exchange, info, address = _exchange_for_trading(testnet, vault_address=vault_address)
    is_buy = side.upper() in ("B", "BUY", "LONG")
    asset = asset.upper()

    # Market orders include verified netting closes through zero and carry.
    # Never infer this exception from a client-supplied idempotency key.
    def refused(reason: str) -> dict:
        return {"status": "err", "error": f"Entry refused before submission: {reason}"}

    if maintenance is not None:
        if (entry_bound is not None or vault_address or stop_loss_price is not None or take_profit_price is not None
                or not isinstance(maintenance, NettingAdjustment)
                or not maintenance.matches(asset, side, size, testnet, idempotency_key, address)):
            return refused("invalid_netting_adjustment")
    elif not testnet and not isinstance(entry_bound, EntryBound):
        return refused("entry_bound_missing")
    elif entry_bound is not None and side.upper() not in {"B", "BUY", "LONG", "S", "SELL", "SHORT"}:
        return refused("invalid_direction")
    crossing_close = maintenance is not None and maintenance.purpose == "close"
    if crossing_close != (close_lot is not None) or crossing_close != bool(crossing_book):
        return refused("invalid_netting_close_lot")
    if repair_check is not None and (maintenance is None or maintenance.purpose not in {"operator_repair", "carry"}):
        return refused("invalid_netting_repair")
    if maintenance is not None and maintenance.purpose != "close" and repair_check is None:
        return refused("netting_claim_missing")
    if testnet_sizing_check is not None and (not testnet or maintenance is not None or entry_bound is not None):
        return refused("invalid_sizing_scope")

    # Quantize to the asset's lot size BEFORE building the order (entry + stop +
    # TP all use this size). Fail closed if it rounds to nothing.
    size = quantize_size(asset, size, _resolve_exchange_url(exchange))
    if size <= 0:
        return {"error": f"order size for {asset} rounds below the exchange lot size (szDecimals)"}

    # Use the breaker-guarded, cache-backed price fetch (not the raw info call)
    # so a degraded price API can't hang the order path and an emergency close
    # can still price off the last cached mid.
    mid = float(get_all_mids(testnet).get(asset, 0) or 0)
    if not math.isfinite(mid) or mid <= 0:
        return refused("market_price_unknown")

    # LIQ-1 applies to non-reduce-only orders. This includes a netting
    # adjustment that can cross zero and increase the venue's opposite leg.
    # A conventional reduce-only exit uses close_position independently.
    from forven.exchange.liquidity import check_order_liquidity
    from forven.portfolio.execution import arrival, price_hold, receipt, require_arrival

    with arrival() as observed_book:
        liq_ok, liq_reason = check_order_liquidity(asset, is_buy, size, mid)
    if not liq_ok:
        log.warning("%s %s open blocked by liquidity guard: %s", asset, side, liq_reason)
        return {"error": liq_reason, "liquidity_blocked": True}

    _bound_stop = float(entry_bound.stop) if entry_bound is not None else stop_loss_price
    price, _ = entry_prices(asset, mid, buy=is_buy, url=_resolve_exchange_url(exchange), stop=_bound_stop)
    if entry_bound is not None:
        from forven import shared_pool

        if shared_pool.pool_active():
            _worst_limit = float(entry_bound.worst_price)
            if is_buy and mid > _worst_limit:
                return refused("slippage_collar_exceeded")
            if (not is_buy) and mid < _worst_limit:
                return refused("slippage_collar_exceeded")
            price = min(price, _worst_limit) if is_buy else max(price, _worst_limit)

    orders = [{
        "coin": asset,
        "is_buy": is_buy,
        "sz": size,
        "limit_px": price,
        "order_type": {"limit": {"tif": "Ioc"}},
        "reduce_only": False,
    }]
    order_labels = ["entry"]

    if stop_loss_price:
        # SIZE-1: refuse a wrong-side stop. A protective stop MUST sit on the
        # loss side of entry — below for a long, above for a short. An inverted
        # stop (e.g. a stop/TP swap from a buggy strategy) would arm a reduce-only
        # 'sl' trigger that protects the wrong direction, leaving the downside
        # naked. Block the whole open rather than place an inverted leg.
        if (is_buy and stop_loss_price >= mid) or ((not is_buy) and stop_loss_price <= mid):
            return {
                "error": (
                    f"refusing inverted stop-loss for {asset}: sl={stop_loss_price} is not on "
                    f"the loss side of entry ~{mid} (is_buy={is_buy})"
                )
            }
        sl_px = round_to_tick(stop_loss_price, asset, _resolve_exchange_url(exchange))
        # LOE-1: widen the post-trigger fill cap aggressively past the trigger so
        # the protective market fill is guaranteed (sell-stop caps below, buy-stop
        # caps above); triggerPx stays at the true stop price.
        sl_is_buy = not is_buy
        cap_px = round_to_tick(
            sl_px * (1 + _PROTECTIVE_STOP_SLIP_FRAC) if sl_is_buy else sl_px * (1 - _PROTECTIVE_STOP_SLIP_FRAC),
            asset, _resolve_exchange_url(exchange),
        )
        orders.append({
            "coin": asset,
            "is_buy": sl_is_buy,
            "sz": size,
            "limit_px": cap_px,
            "order_type": {"trigger": {"triggerPx": sl_px, "isMarket": True, "tpsl": "sl"}},
            "reduce_only": True,
        })
        order_labels.append("stop")

    if take_profit_price:
        tp_px = round_to_tick(take_profit_price, asset, _resolve_exchange_url(exchange))
        orders.append({
            "coin": asset,
            "is_buy": not is_buy,
            "sz": size,
            "limit_px": tp_px,
            "order_type": {"trigger": {"triggerPx": tp_px, "isMarket": False, "tpsl": "tp"}},
            "reduce_only": True,
        })
        order_labels.append("take_profit")

    client_order_ids = _attach_order_cloids(orders, order_labels, idempotency_key)
    submitted_ms, started_ns = time.time_ns() // 1_000_000, time.monotonic_ns()
    attempts = 0
    # The SDK receives mutable dictionaries. A confirmed 429 can only
    # authorize another attempt with exactly the original wire terms.
    from copy import deepcopy

    def wire_terms() -> list[tuple[dict, str]]:
        return [({k: v for k, v in item.items() if k != "cloid"}, str(item.get("cloid"))) for item in orders]

    sealed = deepcopy(wire_terms())

    def check_wire_terms() -> None:
        if sealed != wire_terms():
            raise ValueError("payload_changed")

    def recheck_maintenance() -> None:
        from forven.exchange.risk import is_trading_allowed

        if (not maintenance.matches(asset, side, size, testnet, idempotency_key, _configured_main_wallet())
                or resolve_configured_testnet(testnet) is not testnet):
            raise ValueError("maintenance_route_changed")
        _assert_execution_allowed(testnet)
        if repair_check is not None:
            repair_check(address, testnet)
        if not is_trading_allowed()[0]:
            raise ValueError("exposure_increase_halted")

    if entry_bound is not None:
        from forven.exchange.entry_guard import account_tag
        from forven.exchange.risk import SubmissionPending, confirm_entry_refusal, recheck_entry as recheck

        # Revalidate the exact serialized order, including its protective trigger.
        # A local veto is definitive only while no SDK call has been attempted.
        try:
            precision = _get_sz_decimals(_resolve_exchange_url(exchange)).get(asset)
            resolved_tag = account_tag(address)
            from forven.portfolio.sizing import positive

            submission = (client_order_ids.get("entry"), size, price)

            def validate_payload(*, refresh: bool = False) -> None:
                nonlocal attempts, submitted_ms, started_ns
                if not refresh:
                    attempts += 1
                    if attempts == 1:
                        submitted_ms, started_ns = time.time_ns() // 1_000_000, time.monotonic_ns()
                check_wire_terms()
                trigger = orders[1]["order_type"]["trigger"]["triggerPx"] if stop_loss_price else None
                target = orders[-1]["order_type"]["trigger"]["triggerPx"] if take_profit_price else None
                entry_bound.validate(
                    order=orders[0], mid=mid, stop=trigger, testnet=testnet, decimals=precision,
                    now=time.monotonic(), account_tag=resolved_tag, take_profit=target,
                )
                if testnet:
                    return  # the public mainnet benchmark cannot validate a testnet price
                try:
                    book = require_arrival(observed_book, asset, time.time_ns() // 1_000_000)
                except ValueError as exc:
                    if not refresh or str(exc) != "arrival_quote_unavailable":
                        raise
                    # Fetch before the authorization check, never while holding
                    # the signer lock or after the last sizing decision.
                    with arrival() as refreshed_book:
                        liq_ok_retry, _ = check_order_liquidity(asset, is_buy, size, mid)
                    if not liq_ok_retry:
                        raise
                    observed_book.clear()
                    observed_book.update(refreshed_book)
                    book = require_arrival(observed_book, asset, time.time_ns() // 1_000_000)
                ioc = positive(orders[0]["limit_px"])
                if reason := price_hold(
                    book, buy=is_buy, limit=ioc, stop=entry_bound.stop,
                    upper=entry_bound.upper_price, target=entry_bound.take_profit,
                ):
                    raise ValueError(reason)

            validate_payload(refresh=True)
            recheck(entry_bound, idempotency_key, submission=submission)
        except SubmissionPending:
            return {"error": "Submission already claimed. Reconcile this order before another attempt."}
        except ValueError as exc:
            return refused(str(exc))
        except Exception:
            return refused("entry_evidence_unavailable")

        def refresh_authorization() -> None:
            validate_payload(refresh=True)
            recheck(entry_bound, idempotency_key, submission=submission, retry=True)

        try:
            result = _submit("place_order", hl_trade_breaker, exchange.bulk_orders, orders,
                             _entry_check=validate_payload, _entry_expiry=entry_bound.expires_at,
                             _retry_check=refresh_authorization)
        except _PayloadVeto as exc:
            # This invocation owns the submission. No SDK call succeeded and
            # any prior attempt was an explicit HTTP 429.
            confirm_entry_refusal(entry_bound, venue_rejected=True)
            return refused(str(exc))
        if rejection := _confirmed_entry_rejection(result):
            confirm_entry_refusal(entry_bound, venue_rejected=True)
            raise RuntimeError(f"HyperLiquid refused the order: {rejection}")
        if not _entry_acknowledged(result, client_order_ids.get("entry")):
            raise RuntimeError("Entry acknowledgement missing or contradictory. Reconcile before retrying.")
    elif crossing_close:
        # This netting IOC is a close of a verified local leg, even though
        # the wallet order is not reduce-only. A second submission could
        # increase exposure on the other side of zero.
        from forven.daemon import account_scope
        from forven.db import get_db_immediate

        trade_id, lot = close_lot
        pending = _unconfirmed_close(asset)
        try:
            with get_db_immediate() as conn:
                claim = maker_close.reserve(
                    conn, trade_id, account=maintenance.wallet_tag, asset=asset, buy=is_buy,
                    units=size, requested=lot, client_id=client_order_ids["entry"], phase="ioc", reduce_only=False,
                    netting_account=maker_close.netting_account_tag(address, testnet),
                    limit_price=price, testnet=testnet, scope_lookup=account_scope,
                )
                claim = maker_close.update(conn, trade_id, claim, crossing_book=crossing_book)
        except Exception:
            return pending
        try:
            result = _submit(
                "close_position", hl_trade_breaker, exchange.bulk_orders, orders,
                _entry_check=check_wire_terms,
                _retry_check=lambda: _check_close_claim(trade_id, claim),
            )
        except _PayloadVeto:
            if _release_unfilled_close(trade_id, claim):
                return refused("netting_close_withheld")
            return pending
        except Exception:
            return pending
        status = maker_close.single_status(result, claim)
        if maker_close.rejected(status):
            if _release_unfilled_close(trade_id, claim):
                return {"status": "err", "error": status["error"]}
            return pending
        fill = maker_close.acknowledged_fill(status, claim)
        if fill is None or not maker_close.verified_ioc(
            result, asset=asset, buy=is_buy, units=size, reduce_only=False,
            client_id=claim["client_id"], limit=price, address=address,
        ):
            return pending
        return {
            "status": "ok", "mid": mid, "entry_price": fill.price, "filled_size": fill.amount,
            "requested_size": size, "entry_order_id": fill.legs[0]["oid"], "client_order_ids": client_order_ids,
            "maker_close_client_id": claim["client_id"], "close_account": claim["account"],
            "close_testnet": testnet, **fill.metadata(),
            "portfolio_execution": receipt(
                observed_book, submitted_ms, started_ns, price, size, mid, fill.price, fill.amount,
            ),
        }
    elif testnet_sizing_check is not None:
        try:
            result = _submit(
                "place_order", hl_trade_breaker, exchange.bulk_orders, orders,
                _entry_check=check_wire_terms, _retry_check=testnet_sizing_check,
            )
        except _PayloadVeto:
            return refused("pool_sizing_changed")
    elif maintenance is not None:
        try:
            result = _submit(
                "place_order", hl_trade_breaker, exchange.bulk_orders, orders,
                _entry_check=check_wire_terms, _retry_check=recheck_maintenance,
            )
        except _PayloadVeto:
            return refused("netting_authorization_changed")
    else:
        result = _submit("place_order", hl_trade_breaker, exchange.bulk_orders, orders)
    if maintenance is not None:
        status = maker_close.single_status(result)
        if maker_close.rejected(status):
            return {"status": "err", "error": status["error"]}
        if not maker_close.verified_ioc(
            result, asset=asset, buy=is_buy, units=size, reduce_only=False,
            client_id=client_order_ids["entry"], limit=price, address=address,
        ):
            return _unconfirmed_close(asset)
    order_ids = _extract_bulk_order_ids(result, order_labels)
    # HL-1: the ENTRY leg is the only HARD requirement. If the entry filled but a
    # protective leg (stop/tp) was rejected per-status (e.g. "would immediately
    # trigger" in a fast adverse move, or a tick/precision rejection on the cap leg),
    # do NOT raise and discard the real fill — that strands an UNPROTECTED orphan
    # position the caller never records. Require only "entry"; surface which
    # protective legs failed so the caller arms them with a follow-up reduce-only
    # order (and the periodic reconcile re-arms a missing stop as a backstop).
    _require_bulk_order_ids(
        result,
        order_labels=["entry"],
        order_ids=order_ids,
        client_order_ids=client_order_ids,
    )
    protective_leg_failed = [
        lbl for lbl in order_labels
        if lbl in ("stop", "take_profit") and lbl not in order_ids
    ]
    # Use actual fill price if available, otherwise fall back to limit price
    actual_fill = _extract_fill_price(result, status_index=0)
    actual_size = _extract_fill_size(result, status_index=0)
    payload = {
        **result,
        "mid": mid,
        "entry_price": actual_fill if actual_fill is not None else price,
        "requested_size": size,
        "filled_size": actual_size,
        "stop_loss": stop_loss_price,
        "take_profit": take_profit_price,
        "order_ids": order_ids,
        "client_order_ids": client_order_ids,
    }
    if entry_bound is not None or maintenance is not None:
        payload["portfolio_execution"] = receipt(
            observed_book if not testnet else {}, submitted_ms, started_ns, price, size, mid,
            actual_fill, actual_size, attempts=max(1, attempts),
        )
    if "entry" in order_ids:
        payload["entry_order_id"] = order_ids["entry"]
        payload.setdefault("order_id", order_ids["entry"])
    if "stop" in order_ids:
        payload["stop_order_id"] = order_ids["stop"]
    if "take_profit" in order_ids:
        payload["take_profit_order_id"] = order_ids["take_profit"]
    if protective_leg_failed:
        payload["protective_leg_failed"] = protective_leg_failed
        payload["protective_leg_error"] = _first_status_error(result)
        log.error(
            "%s %s entry filled but protective leg(s) %s were rejected (%s) — caller must arm them",
            asset, side, protective_leg_failed, payload["protective_leg_error"],
        )
    # LIVE-6: signal when the entry price is the FALLBACK aggressive limit (no avgPx
    # in the response) so the caller doesn't record a non-real fill — either an IOC
    # that didn't fill, or a filled response that omitted avgPx. entry_price stays as
    # the limit for display, but flagged unconfirmed.
    if actual_fill is None:
        payload["fill_price_unknown"] = True
    if entry_bound is not None and not testnet:
        # Keep the exact IOC report independently of the later scanner/manual
        # write. Failure here must never discard a real fill or send a retry.
        try:
            from forven.db import get_db_immediate
            from forven.portfolio.confirmation import acknowledge

            evidence = payload.get("portfolio_execution") or {}
            with get_db_immediate(timeout_seconds=0.25) as conn:
                acknowledge(
                    conn, trade_id=entry_bound.trade_id, attempt=entry_bound.attempt,
                    client_id=client_order_ids["entry"], venue_id=order_ids["entry"],
                    stop_id=order_ids.get("stop"), target_id=order_ids.get("take_profit"),
                    evidence=evidence, received_ms=time.time_ns()//1_000_000,
                )
        except Exception:
            log.error("Could not record the IOC acknowledgement for %s. Verify the order.", entry_bound.trade_id,
                      exc_info=True)
    return payload


def limit_order(
    asset: str, side: str, size: float, price: float,
    stop_loss_price: float | None = None,
    take_profit_price: float | None = None,
    tif: str = "Gtc",
    idempotency_key: str | None = None,
    testnet: bool = True,
    vault_address: str | None = None,
) -> dict:
    """Place a limit order with optional stop-loss.

    vault_address routes the order to a sub-account (Approach C direction book).
    """
    from forven.sim.clock import is_sim_active
    if is_sim_active():
        from forven.sim.mock_exchange import sim_market_order
        return sim_market_order(asset, side, size, stop_loss_price, take_profit_price)

    # MAINNET-GUARD-1: resolve the network ONCE, then guard/route/price off it.
    testnet = _effective_testnet(testnet)
    _assert_execution_allowed(testnet)
    if not testnet:
        # No reviewed owner exists for a resting, exposure-increasing limit order.
        return {"status": "err", "error": "Unreserved mainnet limit entries are unsupported"}
    exchange, info, address = _exchange_for_trading(testnet, vault_address=vault_address)
    is_buy = side.upper() in ("B", "BUY", "LONG")
    asset = asset.upper()
    size = quantize_size(asset, size, _resolve_exchange_url(exchange))
    if size <= 0:
        return {"error": f"order size for {asset} rounds below the exchange lot size (szDecimals)"}
    price = round_to_tick(float(price), asset, _resolve_exchange_url(exchange))

    # Use the breaker-guarded, cache-backed price fetch (not the raw info call)
    # so a degraded price API can't hang the order path and an emergency close
    # can still price off the last cached mid.
    mid = float(get_all_mids(testnet).get(asset, 0) or 0)
    if mid == 0:
        return {"error": f"Could not get mid price for {asset}"}

    price_deviation_pct = abs(price - mid) / mid if mid > 0 else 0.0
    if price_deviation_pct > _LIMIT_ORDER_STALE_REJECT_PCT:
        return {
            "error": (
                f"Refusing stale limit order for {asset}: price {price} is "
                f"{price_deviation_pct:.1%} away from mid {mid:.4f}"
            )
        }
    if price_deviation_pct > _LIMIT_ORDER_STALE_WARN_PCT:
        log.warning(
            "Limit order for %s is %.1f%% away from mid %.4f (price=%.4f)",
            asset,
            price_deviation_pct * 100.0,
            mid,
            price,
        )

    orders = [{
        "coin": asset,
        "is_buy": is_buy,
        "sz": size,
        "limit_px": price,
        "order_type": {"limit": {"tif": tif}},
        "reduce_only": False,
    }]
    order_labels = ["entry"]

    if stop_loss_price:
        # SIZE-1: refuse a wrong-side stop. A protective stop MUST sit on the
        # loss side of entry — below for a long, above for a short. An inverted
        # stop (e.g. a stop/TP swap from a buggy strategy) would arm a reduce-only
        # 'sl' trigger that protects the wrong direction, leaving the downside
        # naked. Block the whole open rather than place an inverted leg.
        if (is_buy and stop_loss_price >= mid) or ((not is_buy) and stop_loss_price <= mid):
            return {
                "error": (
                    f"refusing inverted stop-loss for {asset}: sl={stop_loss_price} is not on "
                    f"the loss side of entry ~{mid} (is_buy={is_buy})"
                )
            }
        sl_px = round_to_tick(stop_loss_price, asset, _resolve_exchange_url(exchange))
        # LOE-1: widen the post-trigger fill cap aggressively past the trigger so
        # the protective market fill is guaranteed (sell-stop caps below, buy-stop
        # caps above); triggerPx stays at the true stop price.
        sl_is_buy = not is_buy
        cap_px = round_to_tick(
            sl_px * (1 + _PROTECTIVE_STOP_SLIP_FRAC) if sl_is_buy else sl_px * (1 - _PROTECTIVE_STOP_SLIP_FRAC),
            asset, _resolve_exchange_url(exchange),
        )
        orders.append({
            "coin": asset,
            "is_buy": sl_is_buy,
            "sz": size,
            "limit_px": cap_px,
            "order_type": {"trigger": {"triggerPx": sl_px, "isMarket": True, "tpsl": "sl"}},
            "reduce_only": True,
        })
        order_labels.append("stop")

    if take_profit_price:
        tp_px = round_to_tick(take_profit_price, asset, _resolve_exchange_url(exchange))
        orders.append({
            "coin": asset,
            "is_buy": not is_buy,
            "sz": size,
            "limit_px": tp_px,
            "order_type": {"trigger": {"triggerPx": tp_px, "isMarket": False, "tpsl": "tp"}},
            "reduce_only": True,
        })
        order_labels.append("take_profit")

    client_order_ids = _attach_order_cloids(orders, order_labels, idempotency_key)
    result = _submit("place_order", hl_trade_breaker, exchange.bulk_orders, orders)
    order_ids = _extract_bulk_order_ids(result, order_labels)
    _require_bulk_order_ids(
        result,
        order_labels=order_labels,
        order_ids=order_ids,
        client_order_ids=client_order_ids,
    )
    payload = {
        **result,
        "mid": mid,
        "stop_loss": stop_loss_price,
        "take_profit": take_profit_price,
        "order_ids": order_ids,
        "client_order_ids": client_order_ids,
        "price_deviation_pct": round(price_deviation_pct, 6),
    }
    if "entry" in order_ids:
        payload["entry_order_id"] = order_ids["entry"]
        payload.setdefault("order_id", order_ids["entry"])
    if "stop" in order_ids:
        payload["stop_order_id"] = order_ids["stop"]
    if "take_profit" in order_ids:
        payload["take_profit_order_id"] = order_ids["take_profit"]
    return payload


def _require_exit_wallet(
    expected: tuple[bool, str], testnet: bool, address: str, vault_address: str | None,
) -> None:
    """Bind an exit to both the acquired client and the currently selected route."""
    from forven.exchange.entry_guard import account_tag

    if (not expected[1] or expected[0] is not testnet or resolve_configured_testnet(testnet) is not testnet
            or account_tag(address) != expected[1]
            or account_tag(vault_address or _configured_main_wallet()) != expected[1]):
        raise ValueError("exit_wallet_changed")


def cancel_order(
    asset: str,
    oid: int,
    testnet: bool = True,
    vault_address: str | None = None,
    *,
    protective_cleanup: bool = False,
    expected_wallet: tuple[bool, str] | None = None,
) -> dict:
    """Cancel an order (optionally on a routed sub-account).

    ``protective_cleanup`` (STOP-GUARD-1): set ONLY when ``oid`` is a reduce-only
    protective order the caller has confirmed is superseded (a replaced trailing
    stop) or orphaned by a close. Such a cancel passes the mainnet guard as an
    exit, so a lapsed arming cannot leave stale, untracked stops on the book.
    """
    from forven.sim.clock import is_sim_active
    if is_sim_active():
        return {"status": "ok", "cancelled": True, "oid": oid}

    # MAINNET-GUARD-1: resolve the network ONCE, then guard/route off it.
    testnet = _effective_testnet(testnet)
    _assert_execution_allowed(testnet, exit_only=protective_cleanup)
    exchange, info, address = _exchange_for_trading(testnet, vault_address=vault_address)
    check = partial(_require_exit_wallet, expected_wallet, testnet, address, vault_address) if expected_wallet else None
    result = _submit(
        "order_cancel", hl_trade_breaker, exchange.cancel, asset.upper(), oid,
        **({"_retry_check": check} if check else {}),
    )
    nested_error = _first_status_error(result) if isinstance(result, dict) else None
    if nested_error and not result.get("error"):
        return {**result, "error": nested_error}
    return result


def place_protective_stop(
    asset: str,
    position_direction: str,
    size: float,
    stop_loss_price: float,
    *,
    testnet: bool = True,
    vault_address: str | None = None,
    expected_wallet: tuple[bool, str] | None = None,
) -> dict:
    """Place a reduce-only stop-loss order for an existing position.

    vault_address must match the sub-account holding the position so the stop is
    reduce-only against the correct book's net position.
    """
    from forven.sim.clock import is_sim_active
    if is_sim_active():
        return {
            "status": "ok",
            "stop_loss": float(stop_loss_price),
            "stop_order_id": f"sim-stop-{int(time.time() * 1000)}",
            "source": "sim",
        }

    try:
        normalized_size = abs(float(size or 0))
    except (TypeError, ValueError):
        normalized_size = 0.0
    try:
        normalized_stop = float(stop_loss_price or 0)
    except (TypeError, ValueError):
        normalized_stop = 0.0
    if not math.isfinite(normalized_size) or normalized_size <= 0:
        return {"error": "Protective stop requires a positive size"}
    if not math.isfinite(normalized_stop) or normalized_stop <= 0:
        return {"error": "Protective stop requires a positive stop price"}

    # MAINNET-GUARD-1: resolve the network ONCE, then guard/route off it.
    testnet = _effective_testnet(testnet)
    # STOP-GUARD-1: a reduce-only protective trigger is an exit, not an entry.
    _assert_execution_allowed(testnet, exit_only=True)
    exchange, info, address = _exchange_for_trading(testnet, vault_address=vault_address)
    asset = asset.upper()
    _raw_stop_size = normalized_size
    normalized_size = quantize_size(asset, normalized_size, _resolve_exchange_url(exchange))
    if normalized_size <= 0:
        # A protective stop is reduce-only — attempt with the raw size rather
        # than refuse, so an unknown-precision asset isn't left unprotected.
        if _raw_stop_size and _raw_stop_size > 0:
            log.warning("protective stop %s: szDecimals unknown; attempting raw size %s", asset, _raw_stop_size)
            normalized_size = _raw_stop_size
        else:
            return {"error": f"protective-stop size for {asset} is non-positive"}
    direction = str(position_direction or "").strip().lower()
    is_buy = direction == "short"
    stop_px = round_to_tick(normalized_stop, asset, _resolve_exchange_url(exchange))
    # LOE-1: widen the post-trigger fill cap past the trigger (buy-stop caps
    # above, sell-stop caps below) so the protective market fill is guaranteed in
    # a fast move; the trigger itself stays at the true stop price.
    cap_px = round_to_tick(
        stop_px * (1 + _PROTECTIVE_STOP_SLIP_FRAC) if is_buy else stop_px * (1 - _PROTECTIVE_STOP_SLIP_FRAC),
        asset, _resolve_exchange_url(exchange),
    )

    result = _submit(
        "place_order",
        hl_trade_breaker,
        exchange.order,
        asset,
        is_buy,
        normalized_size,
        cap_px,
        {"trigger": {"triggerPx": stop_px, "isMarket": True, "tpsl": "sl"}},
        reduce_only=True,
        **({"_retry_check": partial(_require_exit_wallet, expected_wallet, testnet, address, vault_address)}
           if expected_wallet else {}),
    )
    order_ids = _extract_bulk_order_ids(result, ["stop"])
    payload = {
        **result,
        "stop_loss": stop_px,
        "order_ids": order_ids,
    }
    if "stop" in order_ids:
        payload["stop_order_id"] = order_ids["stop"]
        payload.setdefault("order_id", order_ids["stop"])
        return payload
    # HL-3 / MANUAL-3: no order id came back — the trigger was rejected (per-status
    # or top-level). This placer previously returned a success-shaped payload with no
    # id, so a caller checking only result.get("error") reported a stop as PLACED
    # when it was not, leaving the position unprotected with a false confirmation.
    # Fail CLOSED so every caller surfaces the rejection.
    if "error" not in payload:
        payload["error"] = _first_status_error(result) or "protective stop rejected by exchange (no order id returned)"
    log.error("place_protective_stop %s: no order id returned — %s", asset, payload["error"])
    return payload


def place_take_profit(
    asset: str,
    position_direction: str,
    size: float,
    take_profit_price: float,
    *,
    testnet: bool = True,
    vault_address: str | None = None,
) -> dict:
    """Place a reduce-only take-profit trigger for an existing position.

    Mirror of ``place_protective_stop`` with ``tpsl="tp"``. Both a long's stop and
    its TP are reduce-only SELL triggers (is_buy False); a short's are BUY triggers.
    The post-trigger fill cap is widened past the trigger (LOE-1) so the market
    leg fills in a fast move; the trigger itself stays at the true TP price.
    """
    from forven.sim.clock import is_sim_active
    if is_sim_active():
        return {
            "status": "ok",
            "take_profit": float(take_profit_price),
            "take_profit_order_id": f"sim-tp-{int(time.time() * 1000)}",
            "source": "sim",
        }

    try:
        normalized_size = abs(float(size or 0))
    except (TypeError, ValueError):
        normalized_size = 0.0
    try:
        normalized_tp = float(take_profit_price or 0)
    except (TypeError, ValueError):
        normalized_tp = 0.0
    if normalized_size <= 0:
        return {"error": "Take-profit requires a positive size"}
    if normalized_tp <= 0:
        return {"error": "Take-profit requires a positive price"}

    # MAINNET-GUARD-1: resolve the network ONCE, then guard/route off it.
    testnet = _effective_testnet(testnet)
    # STOP-GUARD-1: a reduce-only protective trigger is an exit, not an entry.
    _assert_execution_allowed(testnet, exit_only=True)
    exchange, info, address = _exchange_for_trading(testnet, vault_address=vault_address)
    asset = asset.upper()
    _raw_tp_size = normalized_size
    normalized_size = quantize_size(asset, normalized_size, _resolve_exchange_url(exchange))
    if normalized_size <= 0:
        if _raw_tp_size and _raw_tp_size > 0:
            log.warning("take-profit %s: szDecimals unknown; attempting raw size %s", asset, _raw_tp_size)
            normalized_size = _raw_tp_size
        else:
            return {"error": f"take-profit size for {asset} is non-positive"}
    direction = str(position_direction or "").strip().lower()
    is_buy = direction == "short"
    tp_px = round_to_tick(normalized_tp, asset, _resolve_exchange_url(exchange))

    result = _submit(
        "place_order",
        hl_trade_breaker,
        exchange.order,
        asset,
        is_buy,
        normalized_size,
        tp_px,
        {"trigger": {"triggerPx": tp_px, "isMarket": False, "tpsl": "tp"}},
        reduce_only=True,
    )
    order_ids = _extract_bulk_order_ids(result, ["take_profit"])
    payload = {
        **result,
        "take_profit": tp_px,
        "order_ids": order_ids,
    }
    if "take_profit" in order_ids:
        payload["take_profit_order_id"] = order_ids["take_profit"]
        payload.setdefault("order_id", order_ids["take_profit"])
        return payload
    # HL-3 / MANUAL-3: fail CLOSED when no order id is returned (per-status or
    # top-level rejection), so a caller never records a take-profit that was not
    # actually placed.
    if "error" not in payload:
        payload["error"] = _first_status_error(result) or "take-profit rejected by exchange (no order id returned)"
    log.error("place_take_profit %s: no order id returned — %s", asset, payload["error"])
    return payload


def configured_margin_is_cross() -> bool:
    """Margin mode for live orders. Default ISOLATED (False) so each position's
    loss is bounded to its own margin and can't drain the rest of the book.
    Operator-configurable via the `hyperliquid_use_cross_margin` toggle."""
    try:
        s = kv_get("forven:settings", {}) or {}
        return bool(s.get("hyperliquid_use_cross_margin", False))
    except Exception:
        return False


# RISK-BOUND-1: hard ceiling on the leverage any real-capital position may be
# opened at. Strategies default to 3x; the operator setting `live_max_leverage`
# can only lower it. Testnet is unbounded (no real capital at risk).
MAINNET_MAX_LEVERAGE = 3


def mainnet_leverage_cap() -> int:
    """The effective mainnet leverage cap: MAINNET_MAX_LEVERAGE, or the operator's
    lower `live_max_leverage` setting."""
    cap = MAINNET_MAX_LEVERAGE
    try:
        raw = (kv_get("forven:settings", {}) or {}).get("live_max_leverage")
        if raw is not None:
            configured = float(raw)
            if math.isfinite(configured) and configured >= 1:
                cap = min(cap, int(configured))
    except Exception:
        pass
    return cap


def set_leverage(
    asset: str,
    leverage: float,
    *,
    testnet: bool = True,
    vault_address: str | None = None,
    is_cross: bool | None = None,
    entry_bound: EntryBound | None = None,
) -> dict:
    """Set per-asset leverage + margin mode on the (routed) account.

    Returns the exchange response (a dict with status='ok') or {"error": ...}.
    Callers MUST treat an error as fail-closed (do not open) — leaving leverage
    unset means the venue default (often 20-40x) applies, which silently breaks
    every downstream stop-distance / liquidation calc.
    """
    from forven.sim.clock import is_sim_active
    if is_sim_active():
        return {"status": "ok", "sim": True}

    # MAINNET-GUARD-1: resolve the network ONCE, then guard/route off it.
    requested = testnet
    testnet = _effective_testnet(testnet)
    _assert_execution_allowed(testnet)
    if requested is not testnet:
        return {"error": "network changed before leverage"}
    if not testnet:
        if (type(leverage) not in (float, int) or leverage < 1 or
                (isinstance(leverage, float) and not leverage.is_integer()) or
                (is_cross is not None and type(is_cross) is not bool)):
            return {"error": "invalid leverage or margin mode"}
    cross = configured_margin_is_cross() if is_cross is None else bool(is_cross)
    try:
        lev = max(1, int(round(float(leverage or 1))))
    except Exception:
        lev = 1
    if not testnet:
        cap = mainnet_leverage_cap()
        if lev > cap:
            # Refuse rather than clamp: callers size margin off the leverage they
            # asked for, so silently setting a lower one would break that math.
            log.warning("set_leverage %s: %dx refused, mainnet cap is %dx", asset, lev, cap)
            return {"error": f"leverage {lev}x exceeds the mainnet cap of {cap}x"}
        if entry_bound is None:
            return {"error": "mainnet leverage requires a registered entry"}
    exchange, _, address = _exchange_for_trading(testnet, vault_address=vault_address)
    if entry_bound is not None:
        from forven.exchange.entry_guard import account_tag

        if (entry_bound.asset != asset.upper() or entry_bound.testnet is not testnet
                or entry_bound.account_tag != account_tag(address) or time.monotonic() >= entry_bound.expires_at):
            return {"error": "entry authorization changed before leverage"}
    guarded = {}
    if entry_bound is not None:
        from forven.exchange.risk import SubmissionPending, confirm_entry_leverage, recheck_entry as recheck

        def check_time() -> None:
            if time.monotonic() >= entry_bound.expires_at:
                raise ValueError("decision_expired")

        def check_leverage(retry: bool = False) -> None:
            recheck(entry_bound, entry_bound.request_key, leverage_change=(lev, cross), retry=retry)

        try:
            check_leverage()
        except SubmissionPending:
            raise
        except ValueError as exc:
            return {"error": str(exc)}
        except Exception:
            return {"error": "leverage authorization unavailable"}
        guarded = {
            "_entry_check": check_time, "_retry_check": lambda: check_leverage(retry=True),
            "_entry_expiry": entry_bound.expires_at,
        }
    try:
        result = _submit(
            "update_leverage", hl_trade_breaker, exchange.update_leverage, lev, asset.upper(), cross, **guarded
        )
    except Exception as exc:
        return {"error": str(exc)}
    if isinstance(result, dict) and (result.get("error") or str(result.get("status", "ok")).lower() in ("err", "error")):
        return {"error": str(result.get("error") or result)}
    if entry_bound is not None:
        if not isinstance(result, dict) or result.get("status") != "ok":
            return {"error": "venue did not confirm leverage"}
        confirm_entry_leverage(entry_bound)
    return result if isinstance(result, dict) else {"status": "ok", "result": result}


def asset_leverage_on_exchange(asset: str, *, testnet: bool = True, account_address: str | None = None) -> float | None:
    """Read the leverage currently applied to an open position on `asset`, or None
    if there's no position (leverage settings aren't reported without one)."""
    try:
        data = get_positions(testnet=testnet, account_address=account_address)
        for p in (data.get("positions", []) if isinstance(data, dict) else []):
            pos = p.get("position", p) if isinstance(p, dict) else {}
            if str(pos.get("coin") or "").strip().upper() != asset.upper():
                continue
            lev = pos.get("leverage")
            if isinstance(lev, dict):
                lev = lev.get("value")
            return float(lev) if lev is not None else None
    except Exception:
        return None
    return None


def cancel_all_orders(asset: str | None = None, testnet: bool = True, vault_address: str | None = None) -> list[dict]:
    """Cancel all open orders, optionally filtered by asset and routed sub-account."""
    from forven.sim.clock import is_sim_active
    if is_sim_active():
        return []

    # MAINNET-GUARD-1: resolve the network ONCE, then guard/route off it.
    testnet = _effective_testnet(testnet)
    _assert_execution_allowed(testnet)
    exchange, info, address = _exchange_for_trading(testnet, vault_address=vault_address)
    # HL-5: read open orders through the breaker/retry wrapper (like every other account
    # read) so a transient 502/timeout is retried instead of aborting the whole flatten /
    # cancel sweep on the first blip. On a hard failure, surface an error marker rather
    # than raising uncaught.
    try:
        orders = _with_breaker("account", hl_account_breaker, info.open_orders, address)
    except Exception as exc:
        log.error("cancel_all_orders %s: open-orders read failed (%s); aborting cancel sweep (will retry).",
                  asset or "ALL", exc)
        return [{"error": f"open_orders read failed: {exc}"}]
    results = []
    for order in orders:
        coin = order.get("coin", "")
        if asset and coin != asset.upper():
            continue
        oid = order.get("oid")
        if oid is not None:
            try:
                r = _submit("order_cancel", hl_trade_breaker, exchange.cancel, coin, oid)
                results.append({"coin": coin, "oid": oid, "result": r})
            except Exception as e:
                results.append({"coin": coin, "oid": oid, "error": str(e)})
    return results


def _unconfirmed_close(asset: str) -> dict:
    return {"execution_mode": "maker_unconfirmed",
            "error": f"Unconfirmed close for {asset}. Reconcile the original order before retrying."}


def _release_unfilled_close(trade_id: str, claim: dict) -> bool:
    """Release a definite no-fill only while this request still owns the trade."""
    from forven.db import get_db_immediate

    try:
        with get_db_immediate() as conn:
            maker_close.release(conn, trade_id, claim, fill=maker_close.Confirmation())
    except Exception:
        log.warning("Could not release the original close for %s. Reconciliation required.", trade_id)
        return False
    return True


def _check_close_claim(trade_id: str, claim: dict) -> None:
    """Recheck an existing close before an additional effect, outside the signing lock."""
    from forven.daemon import account_scope
    from forven.exchange.entry_guard import account_tag
    from forven.exchange.risk import _trade_routed_address, _UNRESOLVABLE_ROUTE

    require_incumbent_signer()
    testnet = claim["network"] == "testnet"
    crossing = claim.get("reduce_only") is False
    if crossing:
        from forven import live_netting

        _assert_execution_allowed(testnet)
        held = live_netting.exchange_positions(
            testnet, expected_wallet=(testnet, claim["account"]),
        ).get(claim["asset"], 0.0)
    with get_db_best_effort() as conn:
        conn.execute("BEGIN")
        maker_close.update(conn, trade_id, claim, scope_lookup=account_scope)
        if crossing and live_netting.shared_close_inventory(
            conn, claim["asset"], trade_id, claim["units"], held, testnet, side=-1 if claim["buy"] else 1, claim=claim,
        ) != claim.get("crossing_book"):
            raise ValueError("shared_inventory_changed")
        row = conn.execute("SELECT book FROM trades WHERE id=?", (trade_id,)).fetchone()
    vault = _trade_routed_address(dict(row))
    if (resolve_configured_testnet(testnet) is not testnet or vault == _UNRESOLVABLE_ROUTE
            or account_tag(vault or _configured_main_wallet()) != claim["account"]):
        raise ValueError("close_route_changed")
    if crossing:
        from forven.exchange.risk import is_trading_allowed

        if not is_trading_allowed()[0]:
            raise ValueError("exposure_increase_halted")


def _order_status_fill(
    info: Any, address: str, claim: dict,
) -> maker_close.Confirmation | None:
    """Read only the originally submitted order from its routed account."""
    from forven.exchange.entry_guard import account_tag

    if not address or account_tag(address) != claim["account"]:
        return None
    try:
        if claim.get("oid") is not None:
            response = info.query_order_by_oid(address, claim["oid"])
        else:
            response = info.query_order_by_cloid(address, Cloid.from_str(claim["client_id"]))
        return maker_close.terminal_fill(response, claim, fills=lambda: info.user_fills(address))
    except Exception:
        return None


def pending_close_fill(
    claim: dict, *, testnet: bool, vault_address: str | None,
) -> maker_close.Confirmation | None:
    """Read a durable claim after an interrupted close. No cancellation or order I/O."""
    if (claim.get("network") != ("testnet" if testnet else "mainnet")
            or (testnet and not (claim.get("sweep_binding") or claim.get("lot_identity")))
            or resolve_configured_testnet(testnet) is not testnet):
        return None
    address = vault_address or _configured_main_wallet()
    current = _order_status_fill(_get_public_info_client(testnet), address, claim)
    if current is None:
        return None
    return maker_close.combine(claim, current)


def _try_maker_close(
    exchange: Any,
    info: Any,
    asset: str,
    is_buy: bool,
    size: float,
    testnet: bool,
    address: str,
    *,
    trade_id: str,
    claim: dict,
    timeout_seconds: float = 2.0,
    poll_interval: float = 0.25,
) -> tuple[maker_close.Confirmation | None, dict | None]:
    """Attempt a reduce-only ALO. Only a proven terminal result permits an IOC."""
    from forven.db import get_db_immediate

    try:
        from forven.exchange.liquidity import fetch_l2_book

        bids, asks = fetch_l2_book(asset) or ([], [])
        bbo_raw = float((bids if is_buy else asks)[0]["px"])
        if not math.isfinite(bbo_raw) or bbo_raw <= 0:
            return maker_close.Confirmation(), None
        bbo_px = round_to_tick(bbo_raw, asset, _resolve_exchange_url(exchange))
    except Exception:
        # No signed attempt yet. Preserve the ordinary immediate exit.
        return maker_close.Confirmation(), None

    try:
        with get_db_immediate() as conn:
            priced = maker_close.update(conn, trade_id, claim, limit_price=bbo_px)
        claim.update(priced)
        res = _submit(
            "close_position_maker", hl_trade_breaker, exchange.order, asset, is_buy,
            size, bbo_px, {"limit": {"tif": "Alo"}}, reduce_only=True,
            cloid=Cloid.from_str(claim["client_id"]),
            _retry_check=lambda: _check_close_claim(trade_id, claim),
        )
        status = maker_close.single_status(res, claim)
        if maker_close.rejected(status):
            return maker_close.Confirmation(), None
        if status and "filled" in status:
            immediate = maker_close.acknowledged_fill(status, claim)
            if immediate and immediate.amount == size:
                return immediate, res
            return None, None
        resting = (status or {}).get("resting")
        oid = resting.get("oid") if isinstance(resting, dict) else None
        if type(oid) is not int or oid <= 0 or not maker_close.matches_request(resting, claim):
            return None, None
        with get_db_immediate() as conn:
            updated = maker_close.update(conn, trade_id, claim, oid=oid)
        claim.update(updated)
        deadline = time.monotonic() + max(0.25, float(timeout_seconds))
        while time.monotonic() < deadline:
            time.sleep(min(poll_interval, max(0.05, deadline - time.monotonic())))
            outcome = _order_status_fill(info, address, claim)
            if outcome is not None:
                return outcome, res
        try:
            _submit(
                "cancel_maker_close", hl_trade_breaker, exchange.cancel, asset, oid,
                _retry_check=lambda: _check_close_claim(trade_id, claim),
            )
        except Exception:
            # A cancellation reply never proves the final filled quantity.
            pass
        for _ in range(3):
            outcome = _order_status_fill(info, address, claim)
            if outcome is not None:
                return outcome, res
            time.sleep(0.15)
    except _PayloadVeto:
        # Local refusal before the first SDK post, or after explicit HTTP
        # rate-limit rejections only. There is no live order to look up.
        if not _release_unfilled_close(trade_id, claim):
            return None, None
        raise
    except Exception:
        log.warning("Maker close for %s could not be confirmed. Reconciliation required.", asset)
    return None, None


def close_position(
    asset: str, size: float, side: str = "sell", testnet: bool = True,
    vault_address: str | None = None, *, slippage_bps: float | None = None,
    idempotency_key: str | None = None, maker_first: bool = False, maker_trade_id: str | None = None,
    close_lot: tuple[str, float] | None = None,
    repair_check: Callable[[str, bool], None] | None = None,
    expected_wallet: tuple[bool, str] | None = None,
    sweep_check: Callable[..., None] | None = None,
) -> dict:
    """Close a position with a reduce-only IOC market order (optionally routed).

    ``slippage_bps`` (M8): widen the aggressive limit beyond the default 300 bps
    so the kill-switch flatten can escalate across retries in a fast market.
    None preserves the historical 3% offset; values are clamped to
    ``_MAX_EMERGENCY_SLIPPAGE_FRAC`` to stay inside the exchange price band.

    ``close_lot`` identifies a direct IOC's local trade and its full size
    before reduction. The account-level emergency flatten has no such lot.
    """
    from forven.sim.clock import is_sim_active
    if is_sim_active():
        from forven.sim.mock_exchange import sim_close_position
        return sim_close_position(asset, size, side)

    # MAINNET-GUARD-1: resolve the network ONCE, then guard/route/price off it.
    # MAINNET-GUARD-2: exit_only — a reduce-only flatten is NEVER refused for want
    # of the arming flag (see _assert_execution_allowed). The resolved flag is still
    # what routes and prices the order, so the guard and the endpoint stay in sync.
    requested_testnet = testnet
    testnet = _effective_testnet(testnet)
    if sweep_check is not None and (not expected_wallet or not idempotency_key
                                    or maker_first or close_lot or maker_trade_id or repair_check):
        return {"status": "err", "error": "Pending close retry has no unique wallet and order binding."}
    if (close_lot or maker_trade_id or repair_check or sweep_check) and testnet is not requested_testnet:
        return {"status": "err", "error": "Close route changed. Verify the original network."}
    _assert_execution_allowed(testnet, exit_only=True)
    exchange, info, address = _exchange_for_trading(testnet, vault_address=vault_address)
    if expected_wallet is not None:
        try:
            _require_exit_wallet(expected_wallet, testnet, address, vault_address)
        except ValueError:
            return {**_unconfirmed_close(asset), "close_pending": True}
    asset = asset.upper()
    is_buy = side.lower() in ("b", "buy")
    _raw_size = size
    size = quantize_size(asset, size, _resolve_exchange_url(exchange))
    if size <= 0:
        # Closing is reduce-only — far safer to ATTEMPT than to refuse (a refusal
        # can strand an open position). If precision is unknown, send the raw
        # size; the exchange clamps/rejects, no worse than refusing.
        if _raw_size and _raw_size > 0:
            log.warning("close %s: szDecimals unknown; attempting raw size %s", asset, _raw_size)
            size = _raw_size
        else:
            return {"error": f"close size for {asset} is non-positive"}

    # Use the breaker-guarded, cache-backed price fetch (not the raw info call)
    # so a degraded price API can't hang the order path and an emergency close
    # can still price off the last cached mid.
    mid = float(get_all_mids(testnet).get(asset, 0) or 0)
    if mid == 0 and not hl_price_breaker.can_execute():
        # PRICE-STALE-1's EXIT carve-out. The staleness bound must never be the
        # thing that strands an open position: this close is a marketable IOC
        # whose limit is protective (a floor on a sell, a ceiling on a buy), so a
        # stale mid can only make it fail to fill — which now surfaces as an error
        # below — never fill worse. Refusing to price it, by contrast, guarantees
        # the position stays open. Entries and marks keep failing closed.
        mid = float(_cached_mids_snapshot(allow_stale=True).get(asset, 0) or 0)
    if mid == 0:
        return {"error": f"Could not get mid price for {asset}"}

    # Aggressive slippage for emergency closes. Default 300 bps; the kill-switch
    # escalates via slippage_bps so a violent move still fills (M8).
    if slippage_bps is None:
        frac = 0.03
    else:
        frac = min(max(0.0, float(slippage_bps)) / 10000.0, _MAX_EMERGENCY_SLIPPAGE_FRAC)
    slippage = 1.0 + frac if is_buy else 1.0 - frac
    price = round_to_tick(mid * slippage, asset, _resolve_exchange_url(exchange))

    from forven.portfolio.execution import latest_quote, receipt

    client = _build_order_cloids(idempotency_key, ["exit"]).get("exit")
    # Use only an already observed book. Quote collection cannot delay an exit.
    book = {}
    if not testnet:
        try:
            book["arrival_quote"] = latest_quote("mainnet", asset, time.time_ns() // 1_000_000)
        except Exception:
            log.debug("Exit quote unavailable", exc_info=True)
    submitted_ms, started_ns = time.time_ns() // 1_000_000, time.monotonic_ns()
    maker_filled = 0.0
    maker_px: float | None = None
    maker_raw: dict | None = None
    execution_mode = "ioc"
    claim = None
    if testnet and maker_first:
        # Testnet uses a direct IOC. Its lost response needs the very same
        # durable ownership and no-retry rule as any other signed reduction.
        maker_first = False
        if maker_trade_id and not close_lot:
            close_lot = (maker_trade_id, _raw_size)
    if maker_first or close_lot is not None:
        from uuid import uuid4

        from forven.daemon import account_scope
        from forven.db import get_db_immediate
        from forven.exchange.entry_guard import account_tag

        pending = _unconfirmed_close(asset)
        expected_lot = _raw_size
        if not maker_first:
            maker_trade_id, expected_lot = close_lot
        if not maker_trade_id or not address or (vault_address and account_tag(address) != account_tag(vault_address)):
            return {"error": f"Cannot bind close for {asset} to a live trade and account"}
        ids = _build_order_cloids(uuid4().hex, ["maker", "exit"])
        client = ids["maker" if maker_first else "exit"]
        try:
            with get_db_immediate() as conn:
                claim = maker_close.reserve(
                    conn, maker_trade_id, account=account_tag(address), asset=asset, buy=is_buy,
                    units=size, requested=expected_lot, client_id=str(client), phase="maker" if maker_first else "ioc",
                    netting_account=maker_close.netting_account_tag(address, testnet),
                    limit_price=None if maker_first else price, testnet=testnet, scope_lookup=account_scope,
                )
        except Exception:
            return pending
    if claim is not None and maker_first:
        try:
            maker_receipt, maker_raw = _try_maker_close(
                exchange, info, asset, is_buy, size, testnet, address, trade_id=maker_trade_id, claim=claim,
            )
        except _PayloadVeto:
            return {"error": "Close withheld before submission. Verify the original wallet and trade."}
        if maker_receipt is None:
            return pending
        maker_filled, maker_px = maker_receipt.amount, maker_receipt.price
        if maker_filled == size:
            execution_mode = "maker"
            log.info("close_position %s %s size=%s filled via ALO maker @ %s", asset, side, maker_filled, maker_px)
            return {
                **(maker_raw if isinstance(maker_raw, dict) else {"status": "ok"}),
                **({"client_order_ids": {"exit": str(client)}} if client is not None else {}),
                "mid": mid,
                "portfolio_execution": receipt(book, submitted_ms, started_ns, maker_px or price, size, mid, maker_px, maker_filled),
                "close_price": maker_px or price,
                "exit_price": maker_px,
                "requested_size": float(_raw_size),
                "filled_size": float(maker_filled),
                "slippage_bps": 0.0,
                "execution_mode": execution_mode,
                "maker_close_client_id": claim["client_id"],
                "close_account": claim["account"],
                **maker_receipt.metadata(),
            }

    ioc_size = size
    if maker_filled > 0:
        from forven.portfolio.sizing import decimal

        remaining = float(decimal(size) - decimal(maker_filled))
        ioc_size = quantize_size(asset, remaining, _resolve_exchange_url(exchange))
        if not 0 <= ioc_size <= remaining:
            return pending
    if maker_filled > 0 and ioc_size <= 0:
        return {
            **(maker_raw if isinstance(maker_raw, dict) else {"status": "ok"}),
            **({"client_order_ids": {"exit": str(client)}} if client is not None else {}),
            "mid": mid,
            "portfolio_execution": receipt(book, submitted_ms, started_ns, maker_px or price, size, mid, maker_px, maker_filled),
            "close_price": maker_px or price,
            "exit_price": maker_px,
            "requested_size": float(_raw_size),
            "filled_size": float(maker_filled),
            "slippage_bps": 0.0,
            "execution_mode": "maker",
            "maker_close_client_id": claim["client_id"],
            "close_account": claim["account"],
            **maker_receipt.metadata(),
        }
    if maker_filled > 0:
        execution_mode = "maker_then_ioc"

    if claim is not None and maker_first:
        # Commit the exact residual order identity BEFORE its first signed POST.
        # A restarted process must query that IOC, never retry the maker leg.
        client = ids["exit"]
        try:
            _check_close_claim(maker_trade_id, claim)
            with get_db_immediate() as conn:
                claim = maker_close.update(
                    conn, maker_trade_id, claim, phase="ioc", oid=None, client_id=str(client),
                    units=ioc_size, prior_filled=maker_filled, prior_price=maker_px, limit_price=price,
                    prior_legs=list(maker_receipt.legs),
                )
        except Exception:
            return pending
    ioc_withheld = False
    before_submit = None
    if claim is not None:
        before_submit = partial(_check_close_claim, maker_trade_id, claim)
    elif sweep_check is not None:
        before_submit = partial(sweep_check, address, testnet, limit=price, units=ioc_size)
    elif repair_check is not None:
        before_submit = partial(repair_check, address, testnet)
    if expected_wallet is not None:
        check_order = before_submit

        def check_bound_exit() -> None:
            _require_exit_wallet(expected_wallet, testnet, address, vault_address)
            if check_order is not None:
                check_order()
                _require_exit_wallet(expected_wallet, testnet, address, vault_address)

        before_submit = check_bound_exit
    try:
        result = _submit(
            "close_position", hl_trade_breaker, exchange.order,
            asset, is_buy, ioc_size, price,
            {"limit": {"tif": "Ioc"}},
            reduce_only=True, **({"cloid": client} if client is not None else {}),
            **({"_retry_check": before_submit} if before_submit is not None else {}),
        )
    except _PayloadVeto:
        if claim is None:
            if expected_wallet is not None:
                return {"status": "err", "error": "Exit withheld before submission.", "withheld": True}
            if repair_check is not None:
                return {"status": "err", "error": "Netting reduction withheld before submission."}
            raise
        if not maker_filled:
            if not _release_unfilled_close(maker_trade_id, claim):
                return pending
            return {"error": "Close withheld before submission. Verify the original wallet and trade."}
        # Only the maker traded. There is no IOC to poll, so settle the
        # known slice and leave the rest protected.
        ioc_withheld = True
        result = {"ioc_withheld": True}
    except Exception:
        if claim is not None:
            return pending
        raise
    if claim is not None:
        status = maker_close.single_status(result, claim)
        if ioc_withheld or maker_close.rejected(status):
            current = maker_close.Confirmation()
            if not maker_filled and not _release_unfilled_close(maker_trade_id, claim):
                return pending
        else:
            current = maker_close.acknowledged_fill(status, claim)
            if current is None:
                return pending
        try:
            confirmed = maker_close.combine(claim, current)
        except ValueError:
            return pending

    # Extract actual fill price AND filled size — an IOC close can partial-fill,
    # leaving a residual position that must stay protected (H3).
    if claim is not None:
        fill_price = confirmed.price
        filled_size = confirmed.amount
    else:
        fill_price = _extract_fill_price(result)
        filled_size = _extract_fill_size(result)
        bound_reduction = bool(repair_check or sweep_check or close_lot or maker_trade_id or slippage_bps is not None)
        if (repair_check or sweep_check) and maker_close.rejected(status := maker_close.single_status(result)):
            return {"status": "err", "error": status["error"]}
        if bound_reduction and not maker_close.rejected(
            maker_close.single_status(result)
        ) and not maker_close.verified_ioc(
            result, asset=asset, buy=is_buy, units=ioc_size, reduce_only=True,
            client_id=str(client) if client is not None else None, limit=price, address=address,
        ):
            return {**_unconfirmed_close(asset), "close_pending": True}
    payload = {
        **result,
        **({"client_order_ids": {"exit": str(client)}} if client is not None else {}),
        "mid": mid,
        "portfolio_execution": receipt(book, submitted_ms, started_ns, price, size, mid, fill_price, filled_size),
        "close_price": price,
        "exit_price": fill_price,
        "requested_size": float(_raw_size if claim is not None else size),
        "filled_size": filled_size,
        "slippage_bps": round(frac * 10000.0, 2),
        "execution_mode": execution_mode,
    }
    # HL-CLOSE-1: NOTHING filled. HyperLiquid reports a rejected reduce-only IOC as
    # a per-status {"error": ...} under a top-level status:"ok", which this returned
    # verbatim inside a success-shaped payload — so a caller checking only
    # result.get("error") marked a STILL-OPEN position CLOSED and booked
    # close_price, the 3%-through-mid aggressive limit that never traded. Fail
    # CLOSED, exactly like place_protective_stop, so every caller sees the
    # rejection. Any evidence of a fill (avgPx or a positive totalSz) keeps the
    # success shape untouched — a real partial fill must never read as an error.
    if fill_price is None and not (filled_size and filled_size > 0) and not payload.get("error"):
        if slippage_bps is not None and maker_close.rejected(maker_close.single_status(result)):
            payload["ioc_rejected"] = True
        payload["error"] = (
            _first_status_error(result)
            or "close order returned no fill (rejected by exchange)"
        )
        log.error(
            "close_position %s %s size=%s: no fill returned — %s",
            asset, side, size, payload["error"],
        )
    if claim is not None and filled_size:
        payload["maker_close_client_id"] = claim["client_id"]
        payload["close_account"] = claim["account"]
        payload["close_testnet"] = testnet
        payload.update(confirmed.metadata())
    elif claim is None and bound_reduction:
        from forven.exchange.entry_guard import account_tag

        payload.update(close_account=account_tag(address), close_testnet=testnet)
    return payload


def get_positions(
    testnet: bool = True, *, account_address: str | None = None,
    expected_wallet: tuple[bool, str] | None = None,
) -> dict:
    """Get all open positions and margin summary (optionally for a sub-account)."""
    from forven.sim.clock import is_sim_active
    if is_sim_active():
        from forven.sim.mock_exchange import sim_get_positions
        return sim_get_positions()

    from forven.exchange.pool_live import account_info

    if account_info.local_network():
        state = account_info.idle_inventory(
            testnet, account_address, orders=False, connect=get_db_best_effort,
        )
    else:
        if account_address:
            _, info, address = get_exchange(testnet, vault_address=account_address)
        else:
            _, info, address = get_exchange(testnet)
        if expected_wallet is not None:
            _require_exit_wallet(expected_wallet, _effective_testnet(testnet), address, account_address)
        state = _with_breaker("account", hl_account_breaker, info.user_state, address)
    # Only an explicit list can establish an empty account. Treating a
    # missing response as [] can close real positions and strip their stops.
    if (
        not isinstance(state, dict) or state.get("error") or state.get("degraded")
        or state.get("status") in ("err", "error", "failed") or not isinstance(state.get("assetPositions"), list)
    ):
        raise ValueError("Incomplete Hyperliquid position response. Verify the account and retry.")
    return {
        "positions": state["assetPositions"],
        "marginSummary": state.get("marginSummary", {}),
    }


def _position_sizes(state: object) -> dict[str, str]:
    """Signed size per coin from a ``user_state`` payload (empty when flat)."""
    if not isinstance(state, dict):
        return {}
    sizes: dict[str, str] = {}
    for row in state.get("assetPositions") or []:
        pos = row.get("position") if isinstance(row, dict) else None
        if not isinstance(pos, dict):
            continue
        coin = str(pos.get("coin") or "")
        szi = str(pos.get("szi") or "0")
        if coin and _safe_float(szi):
            sizes[coin] = szi
    return sizes


def get_account_value(
    testnet: bool = True, require_connection: bool = False, *, account_address: str | None = None
) -> dict:
    """Get account equity, margin, and available balance (optionally for a sub-account)."""
    from forven.sim.clock import is_sim_active
    if is_sim_active():
        from forven.sim.mock_exchange import sim_get_account_value
        return sim_get_account_value()

    try:
        info, address = _get_account_info_client(testnet)
        if account_address:
            address = str(account_address).strip()
        state = _with_breaker("account", hl_account_breaker, info.user_state, address)
    except Exception as exc:
        if require_connection:
            raise
        # Paper mode does not require exchange credentials; keep risk loop alive.
        if get_execution_mode() == "paper":
            daily = kv_get("daily_risk", {}) or {}
            cached = kv_get("daemon_state", {}) or {}
            equity = (
                daily.get("current_equity")
                or daily.get("start_equity")
                or cached.get("account_equity")
                or 10_000.0
            )
            try:
                equity_f = float(equity)
            except Exception:
                equity_f = 10_000.0
            log.debug(
                "get_account_value: exchange credentials unavailable in paper mode (%s)",
                exc,
            )
            return {
                "accountValue": equity_f,
                "totalMarginUsed": 0.0,
                "totalNtlPos": 0.0,
                "totalRawUsd": equity_f,
                "source": "paper",
            }
        raise

    margin = state.get("marginSummary", {})
    perp_value = _safe_float(margin.get("accountValue"))
    total_margin_used = _safe_float(margin.get("totalMarginUsed"))
    total_ntl_pos = _safe_float(margin.get("totalNtlPos"))
    perp_raw_usd = _safe_float(margin.get("totalRawUsd"))
    perp_withdrawable = _safe_float(
        state.get("withdrawable")
        or margin.get("withdrawable")
        or state.get("availableToWithdraw")
        or state.get("available")
    )

    # Include FREE spot USDC in total equity. On Hyperliquid the perp collateral
    # and spot USDC are SEPARATE balances; opening an isolated perp position
    # moves margin out of the cross balance, so the perp accountValue drops to
    # ~the isolated margin while the rest of the collateral sits in spot. Reading
    # perp-only then makes equity look like it crashed — faking a drawdown that
    # trips the kill-switch and flattens live positions, and over-stating margin
    # usage (margin_used/accountValue -> ~100%). Adding spot makes the read
    # consistent whether collateral is in spot or perp, and whether or not a
    # position is open.
    #
    # Only the FREE portion counts (total - hold): spot USDC on "hold" backs an
    # open isolated perp position and is ALREADY reported in the perp
    # accountValue — observed live (testnet named wallet: spot hold tracked the
    # position's marginUsed tick-for-tick), so summing spot TOTAL double-counted
    # the held margin and showed a $19 wallet as $39. Forven never places spot
    # orders, so a hold from a real spot order (the other thing that could set
    # it) doesn't occur; if it ever did, excluding it understates equity — the
    # conservative direction.
    #
    # EQ-ATOMIC-1: the spot leg is part of the equity SUM, so a failed spot
    # read fails the WHOLE read — callers substitute last-known-good or skip
    # the tick. It used to degrade to perp-only "best effort", which is
    # indistinguishable from a real crash downstream: on 2026-07-28 a 429
    # storm read a $490 book as $8.13 (perp margin only), poisoned the book
    # cache, and latched a false −48% daily-loss halt.
    _spot_total, spot_free = _extract_spot_usdc_balance(info, address)

    # EQ-SNAPSHOT-1: perp and spot are two separate reads. A position that
    # closes between them leaves its isolated margin in the perp accountValue
    # AND releases it into free spot, so the sum counts it twice (~$25-28 per
    # close on the live books, 2026-09-15 / 2026-09-27) and latched a phantom
    # high-water mark. When the first perp read holds positions, re-read perp
    # after spot; if the position set moved, the pair straddled a fill, so take
    # one fresh pair and fail the read (EQ-ATOMIC-1 semantics) if it moves again.
    if _position_sizes(state):
        for attempt in range(2):
            confirm = _with_breaker("account", hl_account_breaker, info.user_state, address)
            if _position_sizes(confirm) == _position_sizes(state):
                break
            if attempt:
                raise RuntimeError(
                    f"account {address} equity read straddled a fill twice; "
                    "perp and spot legs are not one snapshot"
                )
            state = confirm
            _spot_total, spot_free = _extract_spot_usdc_balance(info, address)
            if not _position_sizes(state):
                break
        margin = state.get("marginSummary", {})
        perp_value = _safe_float(margin.get("accountValue"))
        total_margin_used = _safe_float(margin.get("totalMarginUsed"))
        total_ntl_pos = _safe_float(margin.get("totalNtlPos"))
        perp_raw_usd = _safe_float(margin.get("totalRawUsd"))
        perp_withdrawable = _safe_float(
            state.get("withdrawable")
            or margin.get("withdrawable")
            or state.get("availableToWithdraw")
            or state.get("available")
        )

    # Keep the original evidence bit. The compatibility numbers below are
    # useful to the dashboard, but their zero defaults cannot authorize risk.
    from forven.portfolio.limits import wallet_evidence

    verified = wallet_evidence(margin) is not None
    perp_value = 0.0 if perp_value is None else float(perp_value)
    perp_raw_usd = 0.0 if perp_raw_usd is None else float(perp_raw_usd)
    total_margin_used = 0.0 if total_margin_used is None else float(total_margin_used)
    total_ntl_pos = 0.0 if total_ntl_pos is None else float(total_ntl_pos)
    perp_withdrawable = perp_raw_usd if perp_withdrawable is None else float(perp_withdrawable)

    spot_free = max(0.0, float(spot_free or 0.0))
    return {
        "accountValue": float(perp_value + spot_free),
        **({"exposure_verified": verified} if not testnet else {}),
        "totalMarginUsed": float(total_margin_used),
        "totalNtlPos": float(total_ntl_pos),
        "totalRawUsd": float(perp_raw_usd + spot_free),
        "withdrawable": float(max(0.0, perp_withdrawable) + spot_free),
        "source": "exchange",
    }


def get_open_orders(
    testnet: bool = True, *, account_address: str | None = None, expected_wallet: tuple[bool, str] | None = None,
) -> list:
    """Get all open orders (optionally for a sub-account)."""
    from forven.sim.clock import is_sim_active
    if is_sim_active():
        return []

    from forven.exchange.pool_live import account_info

    if account_info.local_network():
        return account_info.idle_inventory(
            testnet, account_address, orders=True, connect=get_db_best_effort,
        )
    if account_address:
        _, info, address = get_exchange(testnet, vault_address=account_address)
    else:
        _, info, address = get_exchange(testnet)
    if expected_wallet is not None:
        _require_exit_wallet(expected_wallet, _effective_testnet(testnet), address, account_address)
    # The compact endpoint omits reduceOnly, trigger geometry and children.
    # An unidentified working order may still increase the wallet's exposure.
    fetch = info.open_orders if testnet else info.frontend_open_orders
    return _with_breaker("account", hl_account_breaker, fetch, address)


def get_user_fills(
    testnet: bool = True,
    *,
    account_address: str | None = None,
    start_time_ms: int | None = None,
    expected_wallet: tuple[bool, str] | None = None,
) -> list[dict]:
    """Return the account's recent fills (optionally for a sub-account).

    Each fill dict carries (per the Hyperliquid API): ``coin``, ``px``, ``sz``,
    ``side`` (B/A), ``time`` (ms), ``dir`` (e.g. "Close Long"), ``closedPnl``,
    ``fee``, ``oid``, ``hash``, ``startPosition``. Used by reconciliation to
    recover the TRUE exit price/fee of a closed position instead of stamping the
    reconcile-time mid (H4). Best-effort: returns [] on any failure.
    """
    from forven.sim.clock import is_sim_active
    if is_sim_active():
        return []

    try:
        if account_address:
            _, info, address = get_exchange(testnet, vault_address=account_address)
        else:
            _, info, address = get_exchange(testnet)
    except Exception as exc:
        log.debug("get_user_fills: client unavailable (%s)", exc)
        return []

    try:
        if expected_wallet is not None:
            _require_exit_wallet(expected_wallet, _effective_testnet(testnet), address, account_address)
        if start_time_ms is not None:
            fills = _with_breaker(
                "account",
                hl_account_breaker,
                info.user_fills_by_time,
                address,
                int(start_time_ms),
            )
        else:
            fills = _with_breaker("account", hl_account_breaker, info.user_fills, address)
    except AttributeError as exc:
        # HL-FILLS-1: an info client without a fills API is a MISSING CAPABILITY,
        # not a transient error — recovered closes will have unknown PnL
        # for as long as it lasts. Debug hid that for the
        # whole life of the direct-/info fallback client; warn so it is visible.
        log.warning(
            "get_user_fills: info client %s exposes no fills API (%s) — exit-price "
            "recovery from the fill ledger is DISABLED",
            type(info).__name__, exc,
        )
        return []
    except Exception as exc:
        log.debug("get_user_fills: query failed (%s)", exc)
        return []

    return list(fills) if isinstance(fills, (list, tuple)) else []


# PRICE-STALE-1: how old a cached mid may be before the breaker-open fallback
# refuses to serve it. Matches the scanner's _PRICE_CACHE_STALE_SECONDS so every
# consumer of a cached mark uses the same freshness contract.
_CACHED_MID_MAX_AGE_SECONDS = 120.0
_CACHED_MID_UNDATED_WARNED = False

# PRICE-STALE-2: the wall-clock of the last SUCCESSFUL LIVE ``all_mids`` fetch —
# the only clock in this process that a degraded HyperLiquid price API cannot
# refresh. ``daemon_state.last_tick_ts`` looked like the natural freshness stamp
# but is CIRCULAR: while the breaker is open the daemon's fallback poll
# (daemon.py, every 15s) and HyperLiquidFeed._run_http_fallback (every 5s) both
# call get_all_mids, receive THIS cache back, and the resulting tick re-stamps
# last_tick_ts + republishes market:prices with a fresh updated_at. The same
# cached numbers therefore looked <15s old forever and the bound never tripped —
# it only ever detected a DEAD DAEMON, never the dead price API it is scoped to.
# None = no live fetch has ever succeeded in this process (so the HL API has been
# unreachable from here since start); the daemon stamp is then the only signal we
# have, and it is still worth enforcing because another process may be feeding
# genuinely fresh prices (e.g. the binance-source config) into the same cache.
_LAST_LIVE_MIDS_TS: float | None = None


def _cached_mids_age_seconds(state: dict) -> float | None:
    """Age of the breaker-open cache: the WORST of every clock we can resolve."""
    ages: list[float] = []

    if _LAST_LIVE_MIDS_TS is not None:
        # PRICE-STALE-2: the non-circular bound. Once this process has seen the
        # live API work, how long ago that was IS the staleness of anything the
        # breaker-open path can serve.
        ages.append(max(0.0, time.time() - _LAST_LIVE_MIDS_TS))

    daemon_age: float | None = None
    tick_ts = state.get("last_tick_ts") if isinstance(state, dict) else None
    if tick_ts is not None:
        try:
            daemon_age = max(0.0, time.time() - float(tick_ts))
        except (TypeError, ValueError):
            daemon_age = None
    if daemon_age is None:
        # Same snapshot, written by the same daemon tick, but with a publish-time
        # stamp — read only when daemon_state carries no usable tick timestamp, so
        # the healthy path stays a single KV read.
        try:
            from forven.market_cache import load_price_snapshot

            _snapshot_prices, daemon_age = load_price_snapshot()
        except Exception:
            daemon_age = None
    if daemon_age is not None:
        ages.append(float(daemon_age))

    # WORST clock wins: the daemon stamp alone is defeatable (circular), and the
    # live stamp alone says nothing about a daemon that stopped writing.
    return max(ages) if ages else None


def _cached_mids_snapshot(*, allow_stale: bool = False) -> dict[str, float]:
    """The daemon's last-known mids for the breaker-open path, bounded by AGE.

    PRICE-STALE-1: this fallback exists so an emergency close can still price
    itself while the price API is degraded — but it had NO age check, so a daemon
    that had been down for hours happily priced live orders (and contaminated
    mark_price) off hours-old mids. Past the bound we return {} and let the caller
    fail closed (callers already handle an empty mid map by refusing the order).

    ``allow_stale`` is the EXIT carve-out: refusing to price a reduce-only close
    would strand real capital, and the close is a marketable IOC whose limit is a
    floor/ceiling in the protective direction — a stale mid can only make it fail
    to fill (which now surfaces as an error), never fill worse. Entries and marks
    keep failing closed.
    """
    state = kv_get("daemon_state", {}) or {}
    cached = state.get("last_prices") if isinstance(state, dict) else None
    if not isinstance(cached, dict) or not cached:
        return {}

    age_seconds = _cached_mids_age_seconds(state if isinstance(state, dict) else {})
    if age_seconds is not None and age_seconds > _CACHED_MID_MAX_AGE_SECONDS:
        if not allow_stale:
            log.warning(
                "get_all_mids: price breaker open and the cached mids are %.0fs old "
                "(limit %.0fs) — returning no prices rather than pricing off a stale mark",
                age_seconds, _CACHED_MID_MAX_AGE_SECONDS,
            )
            return {}
        log.critical(
            "get_all_mids: serving %.0fs-old cached mids (limit %.0fs) to an EXIT path — "
            "refusing would strand an open position. The resulting close is a marketable "
            "IOC, so a stale mid can only fail to fill, never fill worse.",
            age_seconds, _CACHED_MID_MAX_AGE_SECONDS,
        )
    if age_seconds is None:
        # Undatable snapshot (a legacy/hand-written daemon_state blob, with no live
        # fetch yet in this process). Serving it preserves the emergency-close fast
        # path this fallback exists for, but it is unverifiable freshness — say so once.
        global _CACHED_MID_UNDATED_WARNED
        if not _CACHED_MID_UNDATED_WARNED:
            _CACHED_MID_UNDATED_WARNED = True
            log.warning(
                "get_all_mids: cached mids carry no timestamp (daemon_state.last_tick_ts "
                "and market:prices both missing) — serving them UNVERIFIED"
            )
    return {str(k): float(v) for k, v in cached.items() if _is_valid_price(v)}


def get_all_mids(testnet: bool = True) -> dict[str, float]:
    """Get all mid prices.

    Fails CLOSED on a stale breaker-open cache. EXIT paths that must not be
    blocked by that call ``_cached_mids_snapshot(allow_stale=True)`` themselves
    (see ``close_position``) — the signature stays as every caller in the repo
    already binds it.
    """
    from forven.sim.clock import is_sim_active
    if is_sim_active():
        from forven.sim.mock_exchange import sim_get_all_mids
        return sim_get_all_mids()

    if not hl_price_breaker.can_execute():
        return _cached_mids_snapshot()

    try:
        _, info, _ = get_exchange(testnet)
    except Exception as exc:
        # all_mids is public; keep market-data paths resilient when creds are missing.
        log.debug("get_all_mids: using public info client (%s)", exc)
        info = _get_public_info_client(testnet)

    mids = _with_breaker("prices", hl_price_breaker, info.all_mids)
    prices = {}
    for k, v in mids.items():
        try:
            price = float(v)
        except (TypeError, ValueError):
            continue
        if _is_valid_price(price):
            prices[str(k).upper()] = price
    if prices:
        # PRICE-STALE-2: the one clock the degraded-API fallback cannot refresh.
        # Stamped only on a LIVE fetch that actually returned usable prices.
        global _LAST_LIVE_MIDS_TS
        _LAST_LIVE_MIDS_TS = time.time()
    return prices


def _is_valid_price(value) -> bool:
    try:
        return math.isfinite(float(value)) and float(value) > 0
    except (TypeError, ValueError, OverflowError):
        return False


def get_candles(coin: str, interval: str = "1h", bars: int = 220, testnet: bool = True) -> list[float]:
    """Get closing prices for a coin."""
    import urllib.request

    host = "api.hyperliquid-testnet.xyz" if testnet else "api.hyperliquid.xyz"
    end_ms = int(time.time() * 1000)
    interval_ms = {"1h": 3600000, "4h": 14400000, "1d": 86400000}.get(interval, 3600000)
    start_ms = end_ms - (bars * interval_ms)

    body = json.dumps({
        "type": "candleSnapshot",
        "req": {"coin": coin, "interval": interval, "startTime": start_ms, "endTime": end_ms}
    }).encode()

    req = urllib.request.Request(
        f"https://{host}/info",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.loads(r.read())
    return [float(c["c"]) for c in data]


def _is_clean_ws_close(exc: Exception) -> bool:
    """True for a normal websocket close (code 1000).

    HyperLiquid periodically closes the allMids socket with code 1000 ("Expired").
    That is a routine session rotation, not a connectivity failure, so callers
    should reconnect immediately rather than entering the HTTP fallback path.
    """
    try:
        import websockets

        closed_ok = getattr(websockets.exceptions, "ConnectionClosedOK", ())
        if isinstance(exc, closed_ok):
            return True
        for attr in ("rcvd", "sent"):
            code = getattr(getattr(exc, attr, None), "code", None)
            if code == 1000:
                return True
    except Exception:
        pass
    text = str(exc).lower()
    return "1000 (ok)" in text or "received 1000" in text


# WS-RECONNECT-1: a websocket session counts as PRODUCTIVE once it dispatched a
# price or simply stayed up this long. A clean close of a productive session is
# HyperLiquid's routine ~12-min allMids rotation (reconnect immediately); a clean
# close that arrives before this is a server refusing us, and reconnecting with
# zero delay turns it into an unthrottled connect loop.
_WS_PRODUCTIVE_SESSION_SECONDS = 5.0


class HyperLiquidFeed:
    """Async price feed with websocket priority and HTTP fallback."""

    def __init__(self, coins, on_price, testnet: bool | None = None):
        # Accept a list or a callable that returns a list
        if callable(coins):
            self._coins_fn = coins
        else:
            _static = [c.upper() for c in coins]
            self._coins_fn = lambda: _static
        self.on_price = on_price
        self._testnet = resolve_configured_testnet() if testnet is None else bool(testnet)
        self._ws_failed = False
        self._reconnect_delay = 1.0
        self._max_reconnect_delay = 60.0
        self._fallback_counter = 0
        self._session_dispatched = False

    async def start(self):
        """Start websocket loop with fallback to HTTP when needed."""
        while True:
            self._session_dispatched = False
            session_started = time.monotonic()
            try:
                await self._run_websocket()
            except Exception as exc:
                # A clean server-side close (code 1000 — HyperLiquid expires the
                # allMids session roughly every ~12 min) is NORMAL, not a
                # failure. Reconnect immediately instead of dropping to the
                # coarse, guaranteed-60s HTTP fallback (which needlessly degraded
                # the feed and spammed a misleading WARNING every cycle). Only
                # genuine connect/recv errors take the fallback + backoff path.
                if _is_clean_ws_close(exc):
                    session_seconds = time.monotonic() - session_started
                    productive = (
                        self._session_dispatched
                        or session_seconds >= _WS_PRODUCTIVE_SESSION_SECONDS
                    )
                    if productive:
                        log.debug(
                            "HyperLiquidFeed websocket closed cleanly after %.1fs (%s); reconnecting",
                            session_seconds, exc,
                        )
                        self._reconnect_delay = 1.0
                        continue
                    # WS-RECONNECT-1: clean close of an UNPRODUCTIVE session — a
                    # server closing us out immediately. The zero-delay reconnect
                    # above would spin this into an unthrottled connect loop, so
                    # apply the same exponential backoff a hard failure gets
                    # (without dropping to the HTTP fallback: the close is still
                    # clean, so the socket may well come back).
                    log.warning(
                        "HyperLiquidFeed websocket closed cleanly after only %.1fs with no prices "
                        "(%s); backing off %.1fs before reconnecting",
                        session_seconds, exc, self._reconnect_delay,
                    )
                    await asyncio.sleep(self._reconnect_delay)
                    self._reconnect_delay = min(self._reconnect_delay * 2, self._max_reconnect_delay)
                    continue
                log.warning("HyperLiquidFeed websocket failed, switching to HTTP fallback: %s", exc)
                self._ws_failed = True
                await self._run_http_fallback()
                await asyncio.sleep(self._reconnect_delay)
                self._reconnect_delay = min(self._reconnect_delay * 2, self._max_reconnect_delay)

    async def _dispatch_prices(self, prices: dict[str, float]):
        if not prices:
            return
        if asyncio.iscoroutinefunction(self.on_price):
            await self.on_price(prices)
            return
        result = self.on_price(prices)
        if inspect.isawaitable(result):
            await result

    async def _run_websocket(self):
        """Connect to HyperLiquid websocket feed for allMids."""
        import websockets

        url = (
            "wss://api.hyperliquid-testnet.xyz/ws"
            if self._testnet
            else "wss://api.hyperliquid.xyz/ws"
        )
        async with websockets.connect(
            url,
            open_timeout=10,
            ping_interval=20,
            ping_timeout=10,
            close_timeout=5,
        ) as ws:
            await ws.send(json.dumps({
                "method": "subscribe",
                "subscription": {"type": "allMids"},
            }))
            # WS-RECONNECT-1: connecting alone no longer clears the backoff — a
            # server that accepts and instantly closes would otherwise reset the
            # delay to 1s on every attempt and defeat the throttle. The FIRST
            # dispatched price (below) is what proves the session productive.
            self._ws_failed = False
            self._fallback_counter = 0
            while True:
                payload = await asyncio.wait_for(ws.recv(), timeout=30)
                data = json.loads(payload)
                prices = _resolve_price_payload(data)
                active = self._coins_fn()
                if active:
                    prices = {
                        coin: prices[coin]
                        for coin in active
                        if coin in prices and _is_valid_price(prices[coin])
                    }
                if prices:
                    self._session_dispatched = True
                    self._reconnect_delay = 1.0
                await self._dispatch_prices(prices)

    async def _run_http_fallback(self):
        self._fallback_counter = 0
        while self._fallback_counter < 12:
            try:
                prices = await asyncio.to_thread(get_all_mids, self._testnet)
                await self._dispatch_prices(prices)
            except Exception:
                pass
            self._fallback_counter += 1
            await asyncio.sleep(5)
