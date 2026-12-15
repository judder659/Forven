from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from forven import api_core as core
from forven.api_security import require_operator_access
from forven.control_plane import ops as control_plane_ops
from forven.control_plane.models import QueueProcessingBody

router = APIRouter(tags=["agents"], dependencies=[Depends(require_operator_access)])


@router.get("/api/agents")
def read_agents(enabled_only: bool = False):
    return core.read_agents(enabled_only=enabled_only)


@router.get("/api/agents/model-options")
def get_agent_model_options(refresh: bool = False):
    return core.get_agent_model_options(refresh=refresh)


@router.get("/api/model-policy")
def get_model_policy():
    return core.get_model_policy()


@router.put("/api/model-policy")
def put_model_policy(body: core.ModelPolicyUpdateBody):
    return core.put_model_policy(body)


@router.get("/api/agents/provider-health")
def get_agent_provider_health():
    """Provider health: static config-drift warnings + runtime call outcomes.

    ``warnings`` — enabled agents whose configured provider has no credentials
    (static). ``runtime`` — what providers actually did at call time
    (rate_limit/quota/auth/transient/fallback), so the UI fails loudly when a
    connected provider degrades or a call falls back.
    """
    from forven.agents.provider_health import list_agent_provider_warnings
    from forven.provider_runtime_health import get_provider_health_runtime

    warnings = list_agent_provider_warnings()
    runtime = get_provider_health_runtime()
    return {"warnings": warnings, "count": len(warnings), "runtime": runtime}


@router.post("/api/agents/provider-health/clear")
def post_clear_provider_health(body: dict | None = None):
    """Dismiss runtime provider-health entries (one provider, or all).

    Covers the case auto-retirement (PROV-HEALTH-2) can't: a provider that is
    still connected/referenced but idle, carrying an old degraded/down tile the
    operator has already dealt with. A new event re-creates the tile."""
    from forven.provider_runtime_health import clear_provider_health, get_provider_health_runtime

    provider = str((body or {}).get("provider") or "").strip().lower() or None
    clear_provider_health(provider)
    return {"cleared": provider or "all", "runtime": get_provider_health_runtime()}


class ProviderAssignmentReview(BaseModel):
    provider: str
    model_id: str
    agent_ids: list[str]


@router.post("/api/agents/reconcile-providers")
def post_reconcile_agent_providers(body: ProviderAssignmentReview | None = None) -> dict:
    """Check a reviewed destination, retaining the wizard's automatic setup flow."""
    from forven.agents.provider_health import ProviderAssignmentChanged, reconcile_agent_providers

    try:
        if body is None:
            return reconcile_agent_providers()
        return reconcile_agent_providers(expected=(body.provider, body.model_id), agent_ids=body.agent_ids)
    except ProviderAssignmentChanged as exc:
        raise HTTPException(409, "Model assignments changed. Review the latest agents and provider before moving them.") from exc


@router.post("/api/agents/strategy-developers")
def post_strategy_developer_agent(body: core.LegacyAgentCreateBody):
    return core.post_strategy_developer_agent(body)


@router.get("/api/agents/spend")
def get_agents_spend(days: int = 30):
    """Per-agent daily spend rollup (survives run-row pruning)."""
    from forven.db import get_agent_spend

    rows = get_agent_spend(days=days)
    totals: dict[str, dict] = {}
    for row in rows:
        agent = totals.setdefault(
            row["agent_id"],
            {"agent_id": row["agent_id"], "tasks": 0, "cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0},
        )
        agent["tasks"] += int(row["tasks"] or 0)
        agent["cost_usd"] += float(row["cost_usd"] or 0.0)
        agent["input_tokens"] += int(row["input_tokens"] or 0)
        agent["output_tokens"] += int(row["output_tokens"] or 0)
    return {"days": days, "daily": rows, "totals": sorted(totals.values(), key=lambda a: -a["cost_usd"])}


@router.get("/api/agents/fleet")
def get_agents_fleet(window: str = "24h") -> dict:
    """Every agent's state now, its runs over the window, and what needs the operator."""
    from forven.api_domains.agents_fleet import build_fleet

    return build_fleet(window)


@router.get("/api/agents/yield")
def get_agents_yield(days: int = Query(default=7, ge=1, le=90)) -> dict:
    """Strategies the agents created in the last `days` and how far each got."""
    from forven.api_domains.agents_fleet import build_yield

    return build_yield(days)


@router.get("/api/agents/activity")
def get_agents_activity(limit: int = Query(default=40, ge=1, le=200)) -> list[dict]:
    """The latest finished runs across every agent, Brain cycles included."""
    from forven.api_domains.agents_fleet import recent_runs

    return recent_runs(limit)


@router.get("/api/agents/{agent_id}")
def get_agent(agent_id: str):
    return core.get_agent(agent_id)


@router.patch("/api/agents/{agent_id}")
def patch_agent(agent_id: str, body: core.LegacyAgentUpdateBody):
    return core.patch_agent(agent_id, body)


@router.delete("/api/agents/{agent_id}")
def delete_agent(agent_id: str):
    return core.delete_agent_row(agent_id)


@router.get("/api/agents/{agent_id}/documents")
def get_agent_documents(agent_id: str):
    return core.get_agent_documents(agent_id)


@router.get("/api/agents/{agent_id}/documents/{document}")
def get_agent_document(agent_id: str, document: str):
    return core.get_agent_document(agent_id, document)


@router.put("/api/agents/{agent_id}/documents/{document}")
def put_agent_document(agent_id: str, document: str, body: core.LegacyAgentDocumentBody):
    return core.put_agent_document(agent_id, document, body)


@router.patch("/api/agents/{agent_id}/model")
def patch_agent_model(agent_id: str, body: core.LegacyAgentModelBody):
    return core.patch_agent_model(agent_id, body)


@router.post("/api/agents/{agent_id}/test-discord")
def post_agent_test_discord(agent_id: str, body: core.AgentDiscordTestBody | None = None):
    return core.post_agent_test_discord(agent_id, body)


@router.get("/api/agents/{agent_id}/terminal")
def get_agent_terminal(agent_id: str):
    return core.get_agent_terminal(agent_id)


@router.post("/api/agent-tasks/process")
async def process_task_queues(body: QueueProcessingBody):
    return await control_plane_ops.process_task_queues(body)
