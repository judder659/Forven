"""Operator view of auxiliary routes. Never send credentials or private URLs back."""

from __future__ import annotations

from fastapi import HTTPException

from forven.model_routing import (
    AUXILIARY_TASK_KINDS,
    _coerce_auxiliary_entry,
    edit_model_routing,
    read_versioned_routing,
)


def _public_slots(policy: dict, revision: str) -> dict:
    auxiliary = policy.get("auxiliary") or {}
    slots = {}
    for kind in AUXILIARY_TASK_KINDS:
        entry = auxiliary.get(kind) or {}
        slots[kind] = {
            "provider": entry.get("provider"),
            "model_id": entry.get("model_id"),
            "api_key": None,
            "base_url": None,
            "api_key_configured": bool(entry.get("api_key")),
            "base_url_configured": bool(entry.get("base_url")),
            "revision": revision,
        }
    return {"auxiliary": slots, "task_kinds": list(AUXILIARY_TASK_KINDS)}


def auxiliary_overview() -> dict:
    return _public_slots(*read_versioned_routing())


def _merge_slot(current: dict, patch: dict, revision: str) -> dict | None:
    expected = patch.get("expected_revision")
    if expected is not None and expected != revision:
        raise HTTPException(409, "Model settings have changed. Reload and review your edits before saving.")
    if not {"provider", "model_id"} <= patch.keys():
        raise HTTPException(422, "Supply both a provider and a model, or clear both together.")

    data = {k: (patch.get(k) or "").strip() or None for k in ("provider", "model_id", "api_key", "base_url")}
    removing = data["provider"] is None and data["model_id"] is None
    if removing and (data["api_key"] or data["base_url"]):
        raise HTTPException(422, "Select a model before entering credentials.")
    entry = _coerce_auxiliary_entry(data)
    if not removing and not entry:
        raise HTTPException(422, "Choose a supported provider and a model together.")

    # Nulls from older clients and redacted readbacks do not imply deletion.
    old_key, old_url = current.get("api_key"), current.get("base_url")
    clear = patch.get("clear_credentials", False)
    if clear and (data["api_key"] or data["base_url"]):
        raise HTTPException(422, "Clear the old settings or supply replacements, not both.")
    if clear:
        if (old_key or old_url) and expected is None:
            raise HTTPException(409, "Reload and include the current revision to clear saved credentials.")
        return entry

    if removing:
        if old_key or old_url:
            raise HTTPException(409, "Confirm clearing the saved key and endpoint before removing this model.")
        return None
    assert entry is not None
    provider_changed = entry["provider"] != current.get("provider")
    endpoint_changed = entry["base_url"] and entry["base_url"] != old_url
    if (provider_changed and old_url and (not entry["base_url"] or entry["base_url"] == old_url)) or (
        (provider_changed or endpoint_changed) and old_key and (not entry["api_key"] or entry["api_key"] == old_key)
    ):
        raise HTTPException(409, "Clear or replace saved credentials before changing the provider or endpoint.")
    entry["api_key"] = entry["api_key"] or old_key
    entry["base_url"] = entry["base_url"] or old_url
    return entry


def update_auxiliary_slots(patches: dict[str, dict]) -> dict:
    if any(kind not in AUXILIARY_TASK_KINDS for kind in patches):
        raise HTTPException(422, {"error": "unknown_task_kind", "valid": list(AUXILIARY_TASK_KINDS)})
    if not patches:
        return auxiliary_overview()

    def apply(policy: dict, revision: str) -> None:
        slots = policy["auxiliary"]
        for kind, patch in patches.items():
            entry = _merge_slot(slots.get(kind) or {}, patch, revision)
            if entry is None:
                slots.pop(kind, None)
            else:
                slots[kind] = entry

    return _public_slots(*edit_model_routing(apply))
