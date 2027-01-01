"""Model routing policy shared by all inference paths."""

from __future__ import annotations

import copy
import json
import logging
import os
import sqlite3
from collections.abc import Callable, Iterable

from forven.db import _bump_kv_write_generation, _now, get_db, kv_get, kv_set

log = logging.getLogger("forven.model_routing")

_SUPPORTED_PROVIDERS: tuple[str, ...] = (
    "openai",
    "minimax",
    "lmstudio",
    "zai",
    "openrouter",
    "anthropic",
    "deepseek",
    "groq",
    "gemini",
    "cerebras",
    "mistral",
    "xai",
    "together",
    "nvidia",
    "opencode-zen",
    "opencode-go",
    "claude-code",
)
_MODEL_ROUTING_STORAGE_KEY = "forven:model-routing"
_LEGACY_MODEL_ALIASES: dict[str, dict[str, str]] = {}
_LEGACY_PROVIDER_PRIORITY = ["openai", "minimax", "lmstudio", "zai"]
_ZAI_PRIMARY_PROVIDER_PRIORITY = [
    "zai",
    "openai",
    "minimax",
    "lmstudio",
    "openrouter",
    "anthropic",
    "deepseek",
    # Free-tier providers default to the bottom of the priority order: their
    # rate limits are aggressive, so they shouldn't outrank paid providers on
    # the hot path unless the operator reorders them.
    "groq",
    "gemini",
    "cerebras",
    "mistral",
    "xai",
    "together",
    "nvidia",
    # Paid coding-model gateways — below the free tiers by default.
    "opencode-zen",
    "opencode-go",
    # The operator's own Claude Code login (forven.providers.claude_code).
    "claude-code",
]

# Auxiliary task kinds — small/cheap helper models that run *outside* the
# primary Brain reasoning path. Recall and approval favor a fast/cheap model;
# skill extraction needs stronger reasoning, so it defaults to a Sonnet-class
# model. Every kind listed here MUST have a consumer that calls
# ``get_auxiliary_routing(kind)`` — the historical "compression" and
# "post_mortem" slots were removed because nothing ever read them (post-mortems
# run as agent tasks on the quant-researcher's model), yet models parked there
# still counted as SELECTED in the spend-safety gate.
AUXILIARY_TASK_KINDS: tuple[str, ...] = (
    "recall",
    "skill_extraction",
    "approval",
)

_DEFAULT_AUXILIARY_ROUTING: dict[str, dict[str, str | None]] = {
    "recall": {
        "provider": "openrouter",
        "model_id": "openai/gpt-4o-mini",
        "base_url": None,
        "api_key": None,
    },
    "skill_extraction": {
        "provider": "openrouter",
        "model_id": "anthropic/claude-sonnet-5.5",
        "base_url": None,
        "api_key": None,
    },
    "approval": {
        # Smart-approval classifier (Phase 5 / P5-T03): cheap + fast model is
        # appropriate. Output is a tiny JSON blob so even a small model can
        # nail the schema. Hard-coded escalations in smart_approval.py protect
        # against classifier mistakes on high-stakes categories.
        "provider": "openrouter",
        "model_id": "openai/gpt-4o-mini",
        "base_url": None,
        "api_key": None,
    },
}

_DEFAULT_MODEL_ROUTING = {
    "provider_priority": list(_ZAI_PRIMARY_PROVIDER_PRIORITY),
    "default_models": {
        "openai": "gpt-5.2",
        "minimax": "MiniMax-M3.1-Flash",
        "lmstudio": "local-model",
        "zai": "glm-5.1",
        "openrouter": "openai/gpt-4o-mini",
        "anthropic": "claude-sonnet-4-6",
        "deepseek": "deepseek-flash",
        "groq": "openai/gpt-oss-120b",
        # Google's recommended low-cost model for new projects (~$0.30/$2.50
        # per 1M tokens, free tier available); step up to gemini-3.8-flash or
        # Gemini 4 (carbon/argon/neon) if strategy quality looks weak.
        "gemini": "gemini-3.5-flash-lite",
        "cerebras": "gpt-oss-120b",
        "mistral": "mistral-small-latest",
        "xai": "grok-4.3",
        "together": "meta-llama/Llama-3.3-70B-Instruct-Turbo",
        "nvidia": "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "opencode-zen": "big-pickle",
        "opencode-go": "glm-5.3",
        "claude-code": "sonnet",
    },
    # Every default chain is SELF-ONLY (fail-closed): a slot NEVER silently falls
    # back to a provider the operator didn't choose for it. A throttled/failed
    # primary surfaces instead of quietly switching. Operators opt into
    # cross-provider fallback per-slot in the Routing & Fallbacks tab.
    "fallback_chains": {
        "openai": [
            {"provider": "openai", "model_id": "gpt-5.2"},
        ],
        "minimax": [
            {"provider": "minimax", "model_id": "MiniMax-M3.1-Flash"},
        ],
        "lmstudio": [
            {"provider": "lmstudio", "model_id": "local-model"},
        ],
        "zai": [
            {"provider": "zai", "model_id": "glm-5.1"},
        ],
        "openrouter": [
            {"provider": "openrouter", "model_id": "openai/gpt-4o-mini"},
        ],
        "anthropic": [
            {"provider": "anthropic", "model_id": "claude-sonnet-4-6"},
        ],
        "deepseek": [
            {"provider": "deepseek", "model_id": "deepseek-flash"},
        ],
        "groq": [
            {"provider": "groq", "model_id": "openai/gpt-oss-120b"},
        ],
        "gemini": [
            {"provider": "gemini", "model_id": "gemini-3.5-flash-lite"},
        ],
        "cerebras": [
            {"provider": "cerebras", "model_id": "gpt-oss-120b"},
        ],
        "mistral": [
            {"provider": "mistral", "model_id": "mistral-small-latest"},
        ],
        "xai": [
            {"provider": "xai", "model_id": "grok-4.3"},
        ],
        "together": [
            {"provider": "together", "model_id": "meta-llama/Llama-3.3-70B-Instruct-Turbo"},
        ],
        "nvidia": [
            {"provider": "nvidia", "model_id": "nvidia/nemotron-3.5-super-vl-120b-a12b"},
        ],
        "opencode-zen": [
            {"provider": "opencode-zen", "model_id": "big-pickle"},
        ],
        "opencode-go": [
            {"provider": "opencode-go", "model_id": "glm-5.3"},
        ],
        "claude-code": [
            {"provider": "claude-code", "model_id": "sonnet"},
        ],
    },
    "auxiliary": copy.deepcopy(_DEFAULT_AUXILIARY_ROUTING),
    "skeptic": {
        "provider": "openai",
        "model_id": "gpt-6.2-sol",
    },
}


def get_model_routing_snapshot() -> dict:
    """Return a validated copy of the persisted model routing policy."""
    return get_model_routing()


def _default_model_routing() -> dict:
    return copy.deepcopy(_DEFAULT_MODEL_ROUTING)


def _zai_env_configured() -> bool:
    for key in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ZAI_API_KEY", "ZAI_BASE_URL"):
        if str(os.environ.get(key) or "").strip():
            return True
    return False


def _coerce_provider(value: object) -> str | None:
    provider = str(value or "").strip().lower()
    if provider in _SUPPORTED_PROVIDERS:
        return provider
    return None


def _coerce_model_id(value: object) -> str | None:
    model_id = str(value or "").strip()
    return model_id or None


def _coerce_model_for_provider(provider: str | None, value: object) -> str | None:
    model_id = _coerce_model_id(value)
    if not model_id:
        return None
    provider_key = _coerce_provider(provider)
    if not provider_key:
        return model_id
    return _LEGACY_MODEL_ALIASES.get(provider_key, {}).get(model_id.lower(), model_id)


def _coerce_chain_entry(entry: object) -> tuple[str, str] | None:
    if isinstance(entry, str):
        if ":" not in entry:
            return None
        raw_provider, raw_model = entry.split(":", 1)
    elif isinstance(entry, dict):
        raw_provider = entry.get("provider")
        raw_model = entry.get("model_id")
    elif isinstance(entry, (tuple, list)) and len(entry) == 2:
        raw_provider, raw_model = entry
    else:
        return None

    provider = _coerce_provider(raw_provider)
    model_id = _coerce_model_for_provider(provider, raw_model)
    if not provider or not model_id:
        return None
    return provider, model_id


def _coerce_fallback_chain(raw_chain: object, fallback_to: list[tuple[str, str]]) -> list[tuple[str, str]]:
    normalized: list[tuple[str, str]] = []
    if isinstance(raw_chain, Iterable) and not isinstance(raw_chain, (str, bytes, dict)):
        for entry in raw_chain:
            coerced = _coerce_chain_entry(entry)
            if not coerced:
                continue
            normalized.append(coerced)

    if not normalized:
        # ``fallback_to`` is the existing/seed chain for this slot. For a
        # per-provider slot it is a list of DICTS (e.g.
        # ``{"provider": "openai", "model_id": "gpt-5.2"}``), while a few
        # callers pass plain ``(provider, model_id)`` tuples. Normalize each
        # element through the chain-entry coercion so we never unpack a dict's
        # KEYS into the garbage tuple ``("provider", "model_id")`` (which would
        # then persist as a bogus chain entry).
        for entry in fallback_to:
            coerced = _coerce_chain_entry(entry)
            if not coerced:
                continue
            normalized.append(coerced)

    deduped: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for provider, model_id in normalized:
        key = (provider, model_id)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(key)
    return deduped


def _coerce_fallback_slot_key(key: object) -> str | None:
    """Normalize a fallback-chains key.

    Accepts a supported provider name, the global ``backup`` slot, or an
    ``aux:<kind>`` slot (one of :data:`AUXILIARY_TASK_KINDS`). The Routing &
    Fallbacks UI stores per-slot fallback lists under these slot-scoped keys
    alongside the per-provider chains, so coercion must PRESERVE them instead of
    dropping every non-provider key (which silently discarded saved fallbacks).
    """
    k = str(key or "").strip().lower()
    if not k:
        return None
    if k in _SUPPORTED_PROVIDERS:
        return k
    if k == "backup":
        return "backup"
    if k.startswith("aux:") and k[len("aux:"):] in AUXILIARY_TASK_KINDS:
        return k
    # Per-agent fallback chains (Routing tab "Agents" section): agent:<id>.
    if k.startswith("agent:") and len(k) > len("agent:"):
        return k
    return None


def _coerce_model_routing(raw: object) -> dict:
    if not isinstance(raw, dict):
        return _default_model_routing()

    base = _default_model_routing()
    raw_priority = raw.get("provider_priority")
    if isinstance(raw_priority, Iterable) and not isinstance(raw_priority, (str, bytes, dict)):
        priority: list[str] = []
        seen: set[str] = set()
        for provider in raw_priority:
            normalized = _coerce_provider(provider)
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            priority.append(normalized)
        base["provider_priority"] = priority or list(_SUPPORTED_PROVIDERS)

    raw_defaults = raw.get("default_models")
    if isinstance(raw_defaults, dict):
        for key, value in raw_defaults.items():
            provider = _coerce_provider(key)
            model_id = _coerce_model_for_provider(provider, value)
            if not provider or not model_id:
                continue
            base["default_models"][provider] = model_id

    raw_chains = raw.get("fallback_chains")
    if isinstance(raw_chains, dict):
        for chain_key, entries in raw_chains.items():
            slot = _coerce_fallback_slot_key(chain_key)
            if not slot:
                continue
            fallback = base["fallback_chains"].get(slot, [])
            base_fallback = _coerce_fallback_chain(entries, fallback)
            base["fallback_chains"][slot] = [
                {"provider": p, "model_id": m}
                for p, m in base_fallback
            ]
    else:
        # Ensure each chain at least has a sane fallback
        for provider, fallback in list(base["fallback_chains"].items()):
            base["fallback_chains"][provider] = [
                {"provider": p, "model_id": m}
                for p, m in _coerce_fallback_chain(fallback, [])
            ]

    raw_auxiliary = raw.get("auxiliary")
    if isinstance(raw_auxiliary, dict):
        # An explicit auxiliary block lets the operator CLEAR a slot: a kind the
        # block omits is treated as cleared (removed) rather than re-seeded to
        # the hardcoded openrouter default. Re-seeding a cleared slot would
        # silently re-introduce spend on a provider the operator never chose —
        # exactly the "silent default switch" the spend-safety invariant
        # forbids. (When the block is absent entirely, the seeded defaults are
        # kept — see the legacy-policy path.) A kind that IS present but
        # bad-shaped still keeps its default, matching long-standing behavior.
        for task_kind in AUXILIARY_TASK_KINDS:
            if task_kind not in raw_auxiliary:
                base["auxiliary"].pop(task_kind, None)
                continue
            coerced = _coerce_auxiliary_entry(raw_auxiliary[task_kind])
            if coerced is None:
                # Bad shape — keep the default we already seeded.
                continue
            base["auxiliary"][task_kind] = coerced

    raw_skeptic = raw.get("skeptic")
    if isinstance(raw_skeptic, dict):
        skeptic_provider = _coerce_provider(raw_skeptic.get("provider"))
        skeptic_model = _coerce_model_for_provider(skeptic_provider, raw_skeptic.get("model_id"))
        if skeptic_provider and skeptic_model:
            base["skeptic"] = {"provider": skeptic_provider, "model_id": skeptic_model}

    return base


def _coerce_auxiliary_entry(entry: object) -> dict[str, str | None] | None:
    """Validate one ``auxiliary[<task>]`` row. Returns None on bad shape.

    Required: ``provider`` (must be a supported provider) and ``model_id``.
    Optional: ``base_url``, ``api_key`` — pass-through strings or None.
    """
    if not isinstance(entry, dict):
        return None
    provider = _coerce_provider(entry.get("provider"))
    if not provider:
        return None
    model_id = _coerce_model_id(entry.get("model_id"))
    if not model_id:
        return None
    base_url = entry.get("base_url")
    api_key = entry.get("api_key")
    return {
        "provider": provider,
        "model_id": model_id,
        "base_url": str(base_url).strip() or None if base_url is not None else None,
        "api_key": str(api_key).strip() or None if api_key is not None else None,
    }


def _should_migrate_legacy_zai_priority(raw: object, policy: dict) -> bool:
    if not _zai_env_configured():
        return False
    if not isinstance(raw, dict):
        return False

    raw_priority = raw.get("provider_priority")
    if not isinstance(raw_priority, Iterable) or isinstance(raw_priority, (str, bytes, dict)):
        return False

    normalized_priority: list[str] = []
    for provider in raw_priority:
        normalized = _coerce_provider(provider)
        if normalized:
            normalized_priority.append(normalized)

    if normalized_priority != _LEGACY_PROVIDER_PRIORITY:
        return False
    return policy.get("provider_priority") == _LEGACY_PROVIDER_PRIORITY


def get_model_routing() -> dict:
    raw = kv_get(_MODEL_ROUTING_STORAGE_KEY, _default_model_routing())
    policy = _coerce_model_routing(raw)
    if _should_migrate_legacy_zai_priority(raw, policy):
        migrated = copy.deepcopy(policy)
        migrated["provider_priority"] = list(_ZAI_PRIMARY_PROVIDER_PRIORITY)
        kv_set(_MODEL_ROUTING_STORAGE_KEY, migrated)
        return migrated
    return policy


def update_model_routing(raw_policy: object) -> dict:
    policy = _coerce_model_routing(raw_policy)
    kv_set(_MODEL_ROUTING_STORAGE_KEY, policy)
    return policy


def _read_policy_row(conn: sqlite3.Connection) -> tuple[dict, str]:
    row = conn.execute(
        "SELECT value, updated_at FROM kv WHERE key=?", (_MODEL_ROUTING_STORAGE_KEY,)
    ).fetchone()
    raw = json.loads(row["value"]) if row else None
    policy = _coerce_model_routing(raw)
    if _should_migrate_legacy_zai_priority(raw, policy):
        policy["provider_priority"] = list(_ZAI_PRIMARY_PROVIDER_PRIORITY)
    # Never derive a public revision from an API key or private endpoint.
    return policy, str(row["updated_at"]) if row else "initial"


def read_versioned_routing() -> tuple[dict, str]:
    """Read both the private policy and its revision from the same SQLite row."""
    with get_db() as conn:
        return _read_policy_row(conn)


def edit_model_routing(edit: Callable[[dict, str], None]) -> tuple[dict, str]:
    """Serialize partial operator edits across processes sharing the one policy row."""
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        policy, revision = _read_policy_row(conn)
        edit(policy, revision)
        policy = _coerce_model_routing(policy)
        updated_at = _now()
        conn.execute(
            "INSERT OR REPLACE INTO kv (key,value,updated_at) VALUES (?,?,?)",
            (_MODEL_ROUTING_STORAGE_KEY, json.dumps(policy), updated_at),
        )
    _bump_kv_write_generation()
    return policy, updated_at


def patch_model_policy(updates: dict) -> dict:
    """Apply public fields without replacing unrelated defaults or private slots."""
    def apply(policy: dict, _revision: str) -> None:
        priority = updates.get("provider_priority")
        defaults = updates.get("default_models") or {}
        if "primary_provider" in updates or "primary_model" in updates:
            provider = _coerce_provider(updates.get("primary_provider"))
            model = _coerce_model_for_provider(provider, updates.get("primary_model"))
            if not provider or not model:
                raise ValueError("Choose a supported primary provider and a model together.")
            if priority is not None and (not priority or _coerce_provider(priority[0]) != provider):
                raise ValueError("Put the selected primary provider first in provider priority.")
            for name, value in defaults.items():
                if _coerce_provider(name) == provider and _coerce_model_for_provider(provider, value) != model:
                    raise ValueError("The primary model must match its provider default.")
            if priority is None:
                priority = [provider, *[p for p in policy["provider_priority"] if p != provider]]
            policy["default_models"][provider] = model
        if priority is not None:
            policy["provider_priority"] = priority
        policy["default_models"].update(defaults)
        policy["fallback_chains"].update(updates.get("fallback_chains") or {})
        if "skeptic" in updates and updates["skeptic"] is not None:
            raw_skeptic = updates["skeptic"]
            if not isinstance(raw_skeptic, dict):
                raise ValueError("Choose a supported Skeptic provider and model together.")
            skeptic_provider = _coerce_provider(raw_skeptic.get("provider"))
            skeptic_model = _coerce_model_for_provider(skeptic_provider, raw_skeptic.get("model_id"))
            if not skeptic_provider or not skeptic_model:
                raise ValueError("Choose a supported Skeptic provider and model together.")
            policy["skeptic"] = {"provider": skeptic_provider, "model_id": skeptic_model}

    policy, _ = edit_model_routing(apply)
    return policy


def get_default_model_for_provider(provider: str | None) -> str:
    normalized = _coerce_provider(provider) or "openai"
    policy = get_model_routing()
    default = policy["default_models"].get(normalized)
    if default:
        return default
    return _DEFAULT_MODEL_ROUTING["default_models"][normalized]


def get_primary_provider_model() -> tuple[str, str]:
    policy = get_model_routing()
    for provider in policy.get("provider_priority", []) or []:
        model_id = _coerce_model_id(policy.get("default_models", {}).get(provider))
        if model_id:
            return provider, model_id

    for provider in _SUPPORTED_PROVIDERS:
        model_id = _coerce_model_id(policy.get("default_models", {}).get(provider))
        if model_id:
            return provider, model_id

    return "openai", _DEFAULT_MODEL_ROUTING["default_models"]["openai"]


def saved_brain_selection(
    provider: str | None, model_id: str | None, primary: Callable[[], tuple[str, str]],
) -> tuple[str, str]:
    """Prefer Brain's own choice. The caller supplies a snapshot-appropriate global fallback."""
    from forven.ai import normalize_provider_and_model

    provider = str(provider or "").strip()
    model_id = str(model_id or "").strip()
    if provider or model_id:
        return normalize_provider_and_model(provider or None, model_id)
    return normalize_provider_and_model(*primary())


def _provider_has_credentials(provider: str) -> bool:
    """Whether ``provider`` has resolvable credentials (so a call could succeed).

    Mirrors the auth check the actual call performs (same intent as
    ``forven.ai._provider_has_credentials``). Lazy import to avoid a cycle —
    ``forven.ai`` imports this module at load time.
    """
    try:
        from forven.auth.store import get_token

        get_token(provider)
        return True
    except Exception:
        return False


def _degrade_aux_entry_to_credentialed(
    entry: dict[str, str | None], policy: dict, task_kind: str = ""
) -> dict[str, str | None]:
    """Divert an auxiliary routing entry to a provider that can actually run.

    The seeded auxiliary defaults route to 'openrouter', but an operator may
    only have keys for e.g. openai/minimax — in that case every auxiliary
    feature (recall re-rank/synthesis, smart-approval classifier, skill
    extraction, post-mortem) would silently die on "no auth profile". When the
    routed provider has no usable credentials AND the entry carries no explicit
    per-task ``api_key``, divert to another provider — but ONLY one the operator
    has CONNECTED in-app *and* SELECTED (so its default model is callable). We
    must never silently divert spend to a provider the operator merely has an
    env var for (the spend-safety invariant forbids that "silent default
    switch"); an env-only/unselected provider is not a valid substitute.

    If NO candidate qualifies, return the entry UNCHANGED so the downstream call
    fails closed with a clear ``UnconfiguredRouteError`` naming the provider the
    policy asked for — never an env-only divert. An explicitly configured
    ``api_key`` is always honored — never diverted.

    A divert is a degraded, operator-visible event: it is logged at WARNING and
    recorded as a runtime-health ``fallback`` event so the UI surfaces it (not a
    quiet ``log.info`` that only the server log ever sees).
    """
    # Lazy imports: ``model_selection`` imports this module at load time, so a
    # top-level import would be circular.
    from forven import model_selection

    provider = str(entry.get("provider") or "")
    if entry.get("api_key") or _provider_has_credentials(provider):
        return entry

    candidates: list[str] = list(policy.get("provider_priority") or _SUPPORTED_PROVIDERS)
    default_models = policy.get("default_models") or {}
    for candidate in candidates:
        if candidate == provider:
            continue
        model_id = _coerce_model_id(default_models.get(candidate)) or (
            _DEFAULT_MODEL_ROUTING["default_models"].get(candidate)
        )
        if not model_id:
            continue
        # The substitute must be BOTH connected in-app AND callable (its default
        # model selected) — not merely env-credentialed.
        if not model_selection.provider_is_connected(candidate):
            continue
        if not model_selection.is_callable(candidate, model_id):
            continue
        log.warning(
            "auxiliary routing: provider %r has no usable credentials; diverting "
            "aux %s to connected+callable provider %s/%s",
            provider, task_kind or "task", candidate, model_id,
        )
        # Loud, operator-visible signal so the UI can show the degraded route.
        from forven.provider_runtime_health import record_provider_event

        record_provider_event(
            provider,
            "fallback",
            message=f"aux {task_kind or 'task'} fell back from {provider} to {candidate}",
            fallback_to=candidate,
        )
        return {"provider": candidate, "model_id": model_id, "base_url": None, "api_key": None}
    return entry


def get_auxiliary_routing(task_kind: str) -> dict[str, str | None]:
    """Return ``{provider, model_id, base_url, api_key}`` for an auxiliary task.

    ``task_kind`` is one of :data:`AUXILIARY_TASK_KINDS`. If the configured
    auxiliary block is missing the requested key (e.g. legacy policy that
    pre-dates this field), fall back to the seeded default for that kind. If
    the kind itself isn't recognized, fall back to the primary provider's
    default model with no overrides.

    Resilience (fail-closed): when the routed provider has no usable
    credentials (and the entry has no explicit ``api_key``), the result is
    diverted ONLY to a provider the operator has connected in-app AND selected
    (callable) — see :func:`_degrade_aux_entry_to_credentialed`. If no such
    substitute exists the original entry is returned unchanged so the call
    fails closed with a clear error rather than silently spending on a provider
    the operator never chose. A divert is logged at WARNING and recorded as a
    runtime-health event so the UI surfaces the degraded route.
    """
    policy = get_model_routing()
    aux = policy.get("auxiliary") or {}

    entry = aux.get(task_kind)
    if not isinstance(entry, dict) or not entry.get("provider") or not entry.get("model_id"):
        # Try the seeded default for this kind.
        default_entry = _DEFAULT_AUXILIARY_ROUTING.get(task_kind)
        if default_entry:
            resolved = {
                "provider": default_entry["provider"],
                "model_id": default_entry["model_id"],
                "base_url": default_entry.get("base_url"),
                "api_key": default_entry.get("api_key"),
            }
        else:
            # Unknown kind: degrade to provider_priority[0] with its default model.
            priority = policy.get("provider_priority") or list(_SUPPORTED_PROVIDERS)
            provider = (priority[0] if priority else "openai")
            resolved = {
                "provider": provider,
                "model_id": get_default_model_for_provider(provider),
                "base_url": None,
                "api_key": None,
            }
    else:
        resolved = {
            "provider": entry["provider"],
            "model_id": entry["model_id"],
            "base_url": entry.get("base_url"),
            "api_key": entry.get("api_key"),
        }

    resolved = _degrade_aux_entry_to_credentialed(resolved, policy, task_kind)
    # Attach the operator-configured fallback list for this kind so callers can
    # execute it at runtime (Routing tab stores it under `aux:<kind>`).
    resolved["fallbacks"] = [
        (entry.get("provider"), entry.get("model_id"))
        for entry in (policy.get("fallback_chains") or {}).get(f"aux:{task_kind}", [])
        if isinstance(entry, dict) and entry.get("provider") and entry.get("model_id")
    ]
    return resolved


def get_skeptic_route() -> tuple[str, str]:
    """Return the configured ``(provider, model_id)`` for Independent review (Skeptic)."""
    policy = get_model_routing()
    entry = policy.get("skeptic") if isinstance(policy.get("skeptic"), dict) else {}
    provider = _coerce_provider(entry.get("provider"))
    model_id = _coerce_model_for_provider(provider, entry.get("model_id"))
    if provider and model_id:
        return provider, model_id
    default = _DEFAULT_MODEL_ROUTING["skeptic"]
    return str(default["provider"]), str(default["model_id"])


def get_skeptic_fallback_chain() -> list[tuple[str, str]]:
    """Return ordered fallback ``(provider, model_id)`` pairs configured for ``agent:@skeptic``."""
    policy = get_model_routing()
    raw = (policy.get("fallback_chains") or {}).get("agent:@skeptic", [])
    resolved: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for entry in raw:
        coerced = _coerce_chain_entry(entry)
        if not coerced or coerced in seen:
            continue
        seen.add(coerced)
        resolved.append(coerced)
    return resolved


def get_fallback_chain(provider: str) -> list[tuple[str, str]]:
    normalized = _coerce_provider(provider) or "openai"
    policy = get_model_routing()
    chain = policy.get("fallback_chains", {}).get(normalized, [])
    resolved = [
        (entry.get("provider", ""), entry.get("model_id", ""))
        for entry in chain
        if _coerce_provider(entry.get("provider")) and _coerce_model_id(entry.get("model_id"))
    ]
    if not resolved:
        # Fail-closed: a provider with no configured chain falls back only to
        # ITSELF. We no longer inject cross-provider hops (the old
        # "-> openai/gpt-5.2 / -> minimax" appends), which routed spend to
        # providers the operator never selected. Cross-provider fallback is now
        # opt-in: the operator adds explicit entries to the chain.
        return [(normalized, get_default_model_for_provider(normalized))]

    # Dedupe while preserving order.
    deduped: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for entry in resolved:
        if entry in seen:
            continue
        seen.add(entry)
        deduped.append(entry)

    return deduped
