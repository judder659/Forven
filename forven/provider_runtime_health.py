"""Runtime provider-health signal — reflects what providers actually DID.

Distinct from ``agents/provider_health.py`` (which detects the static
"agent pinned to a provider with no credentials" config drift). This store
records what happened at call time — a provider got rate-limited, quota/spend
exhausted, returned auth errors, or a call silently fell back to another
provider — so the UI can fail LOUDLY and immediately instead of leaving the
operator to discover a degraded provider from server logs.

Written from the runner's error-classification branches (and on success) keyed
by the ACTUAL provider the call used. Read by the provider-health endpoint, the
global ConnectionHealthBanner, and the health-monitor's AI-provider check.
"""

from __future__ import annotations

import math
import time

from forven.db import kv_get, kv_set
from forven.operational_privacy import log_text

_KEY = "forven:provider-health-runtime"

# state: "ok" | "degraded" | "down"
# kind:  "ok" | "rate_limit" | "quota" | "auth" | "transient" | "fallback"
_DOWN_KINDS = {"quota", "auth"}
_DEGRADED_KINDS = {"rate_limit", "transient", "fallback"}

# A single timeout or rate-limit between successful calls is normal provider
# noise. The health check only calls a degraded provider AMBER once this many
# failure events arrive with no successful call in between; otherwise the
# health status flaps between healthy and degraded on every one-off timeout.
DEGRADED_STREAK_THRESHOLD = 3


def _load() -> dict:
    store = kv_get(_KEY, {})
    return store if isinstance(store, dict) else {}


def _health_message(provider: str, kind: str, fallback_to: str | None = None) -> str:
    """Build actionable advice from the classified outcome, never the provider body."""
    if kind == "fallback" and fallback_to:
        return f"{provider} was unavailable. Forven used {fallback_to}. Check the primary connection."
    return {
        "ok": "",
        "quota": "Check the provider's spend cap and account quota before retrying.",
        "auth": "Check the credentials and reconnect in Agents → Setup → Providers.",
        "rate_limit": "The provider is limiting requests. Wait before retrying.",
        "transient": "A provider request failed. Check connectivity and retry.",
    }.get(kind, "Provider status is incomplete. Check the connection and retry.")


def _health_entry(name: str, raw: object) -> dict:
    """Older entries may contain raw HTTP errors, private URLs or invalid payloads."""
    entry = raw if isinstance(raw, dict) else {}
    provider = log_text(str(name))
    kind = str(entry.get("kind") or "")
    if kind not in _DOWN_KINDS | _DEGRADED_KINDS | {"ok"}:
        kind = "unknown"
    fallback = log_text(str(entry["fallback_to"])) if entry.get("fallback_to") else None
    state = entry.get("state")
    if state not in ("down", "degraded", "ok") or (kind == "unknown" and state == "ok"):
        state = "degraded"
    result = {
        "provider": provider, "kind": kind, "state": state, "fallback_to": fallback,
        "message": _health_message(provider, kind, fallback),
    }
    for key in ("since", "last_ok_at", "last_event_at", "fail_streak"):
        value = entry.get(key)
        if (type(value) is int and 0 <= value < 2**63) or (isinstance(value, float) and math.isfinite(value)):
            result[key] = value
        elif key != "fail_streak":
            result[key] = None
    return result


def record_provider_event(
    provider: str,
    kind: str,
    message: str = "",
    *,
    fallback_to: str | None = None,
) -> None:
    """Record a runtime health event for ``provider``.

    ``kind`` is classified into a ``state`` (down/degraded/ok). Keep this keyed
    on the provider that actually ran (or was attempted), not an agent's
    configured model string, so the surfaced message names the right provider.
    """
    p = str(provider or "").strip().lower()
    if not p:
        return
    if kind == "ok":
        state = "ok"
    elif kind in _DOWN_KINDS:
        state = "down"
    else:
        state = "degraded"

    # Best-effort observability: this store is now written from the hot call path
    # (the runner tool loop and call_ai), so a backing-store error (e.g. an
    # uninitialised DB in a unit test, or a transient KV failure) must NEVER
    # propagate and break the LLM call that invoked it.
    try:
        now = time.time()
        store = _load()
        prev = _health_entry(p, store.get(p))
        store[p] = {
            "provider": p,
            "state": state,
            "kind": kind,
            # Keep the legacy message argument for callers. Free text may contain
            # API keys even when it does not resemble a known credential format.
            "message": _health_message(p, kind, fallback_to),
            "fallback_to": fallback_to,
            # 'since' marks when the current state began (sticky across same-state events).
            "since": (prev.get("since") or now) if prev.get("state") == state else now,
            "last_event_at": now,
            "last_ok_at": now if state == "ok" else prev.get("last_ok_at"),
            # Failure events since the last successful call.
            "fail_streak": 0 if state == "ok" else int(prev.get("fail_streak") or 0) + 1,
        }
        kv_set(_KEY, store)
    except Exception:  # pragma: no cover — never break a call path on a health write
        pass


def record_provider_ok(provider: str) -> None:
    """Mark a provider healthy again after a successful call."""
    record_provider_event(provider, "ok")


def record_call_failure(provider: str, error: BaseException) -> None:
    """Classify an LLM-call exception and record it, keyed on the provider that ran.

    Shared by the agent/brain tool loop and the simple-completion path (call_ai)
    so EVERY provider failure — not just the agent runner's — lights the
    provider-health surface (banner / Health tab / Discord critical), instead of
    an entire class of Brain/auxiliary failures staying invisible.
    """
    p = str(provider or "").strip().lower()
    if not p:
        return
    kind = "transient"
    try:
        from forven.ai import (
            _is_quota_exhausted,
            _is_rate_limit_exception,
            is_transient_provider_exception,
        )
        from forven.model_selection import UnconfiguredRouteError

        if isinstance(error, UnconfiguredRouteError) or error.__class__.__name__ == "CredentialError":
            kind = "auth"
        elif _is_quota_exhausted(error):
            kind = "quota"
        elif _is_rate_limit_exception(error):
            kind = "rate_limit"
        elif is_transient_provider_exception(error):
            kind = "transient"
    except Exception:  # pragma: no cover — health recording must never break a call path
        pass
    record_provider_event(p, kind)


# PROV-HEALTH-2: how long an entry for a DISCONNECTED provider stays visible
# after its last event. A straggler call to a disconnected provider must stay
# loud while it is actually happening (each attempt refreshes last_event_at);
# once the calls stop, the tile retires.
_DISCONNECTED_GRACE_SECONDS = 15 * 60


def _connected_providers() -> set[str] | None:
    """Providers connected in-app. ``None`` on any read error — fail OPEN:
    better to keep showing every tile than to hide a real failure because the
    config read broke.

    Deliberately NOT "connected or referenced": the routing policy seeds a
    default-model entry for every known provider and the enabled-models list
    keeps free-tier rows around, so reference-based retention would keep every
    tile forever. A disconnected provider cannot be spent on (the allowed-pairs
    gate fails closed), so its health is only interesting while something is
    still actively attempting it — which the recency grace covers.
    """
    try:
        from forven.model_selection import list_connected_providers

        return {str(p or "").strip().lower() for p in list_connected_providers() if p}
    except Exception:  # pragma: no cover — never let a config read break the health view
        return None


def get_provider_health_runtime() -> list[dict]:
    """Recorded per-provider runtime health entries (most-degraded first).

    PROV-HEALTH-2: entries used to live forever — a provider the operator had
    disconnected kept its last DOWN/degraded tile indefinitely ("why is
    OpenRouter still appearing?"), with no expiry, no reconciliation against
    the current configuration, and no dismiss. Entries for providers that are
    no longer connected are now garbage-collected once their last event is
    older than a grace window; a provider that is still being CALLED keeps
    refreshing its last_event_at and stays visible (the fail-loud purpose of
    this store), and connected providers always show their state.
    """
    store = _load()
    connected = _connected_providers()
    if connected is not None:
        now = time.time()
        keep: dict = {}
        for name, entry in store.items():
            provider = str(name or "").strip().lower()
            last_event = entry.get("last_event_at") if isinstance(entry, dict) else None
            try:
                recent = (now - float(last_event)) <= _DISCONNECTED_GRACE_SECONDS
            except (TypeError, ValueError):
                recent = False
            if provider in connected or recent:
                keep[name] = entry
        if len(keep) != len(store):
            try:
                kv_set(_KEY, keep)
            except Exception:  # pragma: no cover — GC is best-effort
                pass
        store = keep

    order = {"down": 0, "degraded": 1, "ok": 2}
    entries = [_health_entry(name, raw) for name, raw in store.items()]
    entries.sort(key=lambda e: order.get(str(e.get("state")), 3))
    return entries


def clear_provider_health(provider: str | None = None) -> None:
    """Clear runtime health for one provider (or all)."""
    if provider is None:
        kv_set(_KEY, {})
        return
    store = _load()
    store.pop(str(provider).strip().lower(), None)
    kv_set(_KEY, store)


def is_persistently_degraded(entry: dict) -> bool:
    """True when a degraded entry has failed repeatedly, not just once.

    Entries written before ``fail_streak`` existed count as persistent so an
    old degraded record is never silently hidden.
    """
    if entry.get("state") != "degraded":
        return False
    streak = entry.get("fail_streak")
    if streak is None:
        return True
    try:
        return int(streak) >= DEGRADED_STREAK_THRESHOLD
    except (TypeError, ValueError):
        return True


# A plan usage limit (MiniMax Token Plan, 2026-10-27: "Token Plan usage limit
# reached (2056)") holds until the plan's window resets, often hours away. Every
# task on that provider would hit it and burn its retries, so the provider is
# paused instead: no new tasks are claimed for its agents until the pause ends,
# and the first call after that finds out whether the window has reset.
PROVIDER_PAUSE_MINUTES = 20
_PAUSE_KEY_PREFIX = "forven:provider-paused-until:"


def _pause_key(provider: str) -> str:
    return _PAUSE_KEY_PREFIX + ((provider or "unknown").strip().lower() or "unknown")


def pause_provider(provider: str, minutes: float = PROVIDER_PAUSE_MINUTES) -> float:
    """Pause claiming work for ``provider`` for ``minutes``; returns the end (epoch seconds)."""
    until = time.time() + max(0.0, float(minutes)) * 60
    kv_set(_pause_key(provider), until)
    return until


def provider_paused_until(provider: str) -> float | None:
    """Epoch seconds when ``provider``'s pause ends, or None when it is not paused."""
    try:
        until = float(kv_get(_pause_key(provider), 0) or 0)
    except (TypeError, ValueError):
        return None
    return until if until > time.time() else None
