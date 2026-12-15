"""Surface and repair agents pinned to a credential-less AI provider.

A fresh install seeds every agent with ``model="openai"``. If the operator
connects a *different* provider (e.g. MiniMax) those agents would otherwise fail
every task with "openai has no API credentials". A credential lookup alone
does not establish operator authorization. Advertise only a connected and
selected replacement, never promise that a run will use it.
"""
from __future__ import annotations

import logging

from forven import model_selection
from forven.agents.runner import _first_configured_provider as _worker_candidate
from forven.db import get_db

log = logging.getLogger("forven.agents.provider_health")


def _first_configured_provider() -> tuple[str, str] | None:
    # The worker can find an env-only token or a keyless CLI profile even on
    # first run. It will reject an unauthorized pair at the actual call. Do
    # not offer or persist that pair as a repair, or silently choose another.
    candidate = _worker_candidate()
    if candidate and model_selection.is_callable(*candidate):
        return candidate
    return None


def _provider_has_credentials(provider: str) -> bool:
    return model_selection.provider_is_connected(provider)


def _agent_provider(row) -> str:
    value = row["model"] if row["model"] is not None else ""
    return str(value).strip() or "openai"


def list_agent_provider_warnings() -> list[dict]:
    """Enabled agents whose configured provider has no usable credentials."""
    alt = _first_configured_provider()
    fallback = alt[0] if alt else None
    warnings: list[dict] = []
    with get_db() as conn:
        rows = conn.execute("SELECT id, model FROM agents WHERE enabled = 1").fetchall()
    connected = {p: _provider_has_credentials(p) for p in {_agent_provider(row) for row in rows}}
    for row in rows:
        provider = _agent_provider(row)
        if not connected[provider]:
            warnings.append(
                {"agent_id": row["id"], "provider": provider, "fallback": fallback,
                 "fallback_model": alt[1] if alt else None}
            )
    return warnings


class ProviderAssignmentChanged(Exception):
    """A reviewed model or set of affected agents has changed."""


def reconcile_agent_providers(
    *, expected: tuple[str, str] | None = None, agent_ids: list[str] | None = None,
) -> dict:
    """Repoint enabled agents whose provider lacks credentials to a configured one.

    No-op (``updated=0``) when no provider is configured. Used at setup-wizard
    finish so connecting a provider makes it the agents' default, and exposed via
    ``POST /api/agents/reconcile-providers`` for manual repair.
    """
    alt = _first_configured_provider()
    if expected is not None and alt != expected:
        raise ProviderAssignmentChanged
    if alt is None:
        return {"updated": 0, "provider": None, "model_id": None, "agents": []}
    provider, model_id = alt
    updated: list[str] = []
    with get_db() as conn:
        rows = conn.execute("SELECT id, model, model_id FROM agents WHERE enabled = 1").fetchall()
    connected = {p: _provider_has_credentials(p) for p in {_agent_provider(row) for row in rows}}
    affected = [row for row in rows if not connected[_agent_provider(row)]]
    if agent_ids is not None and set(agent_ids) != {row["id"] for row in affected}:
        raise ProviderAssignmentChanged
    with get_db() as conn:
        for row in affected:
            changed = conn.execute(
                "UPDATE agents SET model = ?, model_id = ? "
                "WHERE id = ? AND enabled = 1 AND model IS ? AND model_id IS ?",
                (provider, model_id, row["id"], row["model"], row["model_id"]),
            ).rowcount
            if changed:
                updated.append(row["id"])
            elif expected is not None:
                raise ProviderAssignmentChanged
    if updated:
        log.info(
            "Reconciled %d agent(s) to configured provider %s/%s: %s",
            len(updated), provider, model_id, ", ".join(updated),
        )
    return {
        "updated": len(updated),
        "provider": provider,
        "model_id": model_id,
        "agents": updated,
    }
