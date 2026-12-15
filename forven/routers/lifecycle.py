from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from forven import strategy_lifecycle as lifecycle
from forven.api_security import require_operator_access


router = APIRouter(tags=["lifecycle"], dependencies=[Depends(require_operator_access)])


@router.get("/api/lifecycle/strategies")
def read_lifecycle_strategies(
    state: str | None = None,
    source: str | None = None,
    symbol: str | None = None,
    name: str | None = None,
    source_ref: str | None = None,
    limit: int = 500,
    offset: int = 0,
) -> list[dict[str, Any]]:
    # Return type declared so the multi-megabyte list is serialized off the
    # event loop's slow path (see forven/routers/paper.py).
    return lifecycle.read_lifecycle_strategies(
        state=state,
        source=source,
        symbol=symbol,
        name=name,
        source_ref=source_ref,
        limit=limit,
        offset=offset,
    )


@router.get("/api/lifecycle/strategies/{strategy_id}")
def read_lifecycle_strategy(strategy_id: str):
    return lifecycle.read_lifecycle_strategy(strategy_id)


@router.post("/api/lifecycle/strategies")
def create_lifecycle_strategy(body: lifecycle.LifecycleCreateBody):
    try:
        return lifecycle.create_lifecycle_strategy(body)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/api/lifecycle/transition")
def transition_lifecycle_strategy(body: lifecycle.LifecycleTransitionBody):
    return lifecycle.transition_lifecycle_strategy(body)


@router.get("/api/lifecycle/events")
def read_lifecycle_events(limit: int = 100):
    return lifecycle.read_lifecycle_events(limit=limit)


@router.get("/api/lifecycle/strategies/{strategy_id}/readiness")
def read_promotion_readiness(strategy_id: str):
    """Return a full promotion-readiness checklist for a strategy.

    Each step includes status (passed/failed/skipped/warning), detail text,
    and an ``actionable`` hint so the frontend can offer action buttons.
    """
    from forven.policy import check_promotion_readiness

    return check_promotion_readiness(strategy_id)


@router.get("/api/lifecycle/strategies/{strategy_id}/gauntlet-status")
def read_gauntlet_status(strategy_id: str):
    """Rollup of all gauntlet robustness tests for a single strategy.

    Returns a shape the frontend can drive a stoplight summary from:
    per-test status + verdict, composite score, which required tests are
    still missing, and whether the strategy is ready to promote to paper.
    """
    from forven.gauntlet.status import get_strategy_gauntlet_status

    return get_strategy_gauntlet_status(strategy_id)


@router.get("/api/lifecycle/pipeline/activity")
def read_pipeline_activity() -> dict[str, Any]:
    """Current pipeline counts, queue, blocked steps and scheduler worker sample."""
    from forven.db import get_db
    from forven.pipeline_activity import pipeline_activity

    return pipeline_activity(get_db)


@router.get("/api/lifecycle/pipeline/explain")
def read_pipeline_explain(stage: str | None = None, limit: int = 200, fresh: bool = False) -> dict[str, Any]:
    """Fleet-wide pipeline explanation.

    For every strategy in an active stage: why it is stuck (gate + readiness
    blockers, classified evidence-vs-merit), which evidence is missing or stale
    and how old what exists is, the specific unblocking action, and the expected
    next transition. Read-only: gates are evaluated in dry_run mode and never
    record rejections, queue dethrones, or mutate state.

    Served from a short stale-while-revalidate cache (forven.pipeline_explain_cache)
    so the Forge never waits on a full rebuild; ``fresh=true`` rebuilds now.
    """
    from forven.pipeline_explain_cache import cached_explain_pipeline

    return cached_explain_pipeline(stage=stage, limit=limit, fresh=fresh)


@router.get("/api/lifecycle/strategies/{strategy_id}/explain")
def read_strategy_explain(strategy_id: str):
    """Single-strategy pipeline explanation (same shape as the fleet entries)."""
    from forven.pipeline_explain import explain_strategy

    return explain_strategy(strategy_id)


@router.get("/api/lifecycle/strategies/{strategy_id}/gate-report")
def read_strategy_gate_report(strategy_id: str) -> dict[str, Any]:
    """Actionable stage, gate and data evidence shared by all research clients."""
    from forven.gate_report import strategy_gate_report

    return strategy_gate_report(strategy_id)


class EnqueueCandidateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset_id: str | None = None
    trade_mode: str | None = None
    parameters: dict[str, Any] | None = None
    session_id: str | None = None


@router.post("/api/lifecycle/strategies/{strategy_id}/enqueue")
def enqueue_research_candidate(strategy_id: str, body: EnqueueCandidateBody) -> dict[str, Any]:
    """Explicitly start or reuse a registered candidate's canonical research workflow."""
    from forven.agent_queue import enqueue_candidate

    return enqueue_candidate(strategy_id, **body.model_dump())


@router.get("/api/lifecycle/strategies/{strategy_id}/paper-live-readiness")
def read_paper_live_readiness(strategy_id: str):
    """Preview the paper evidence checks. Probation admission and graduation remain separate decisions."""
    from forven.policy import check_paper_live_readiness

    return check_paper_live_readiness(strategy_id, include_gate=True)


@router.post("/api/lifecycle/strategies/{strategy_id}/run-timeframe-sweep")
def run_timeframe_sweep(strategy_id: str) -> dict[str, Any]:
    """Run the configured timeframes still missing evidence for this strategy."""
    from forven.evolution import run_missing_timeframe_sweep

    return run_missing_timeframe_sweep(strategy_id)


# --- Paper pool (2026-10 gate plan, forven.paper_pool) ---------------------------


class PaperPoolRequeueBody(BaseModel):
    strategy_ids: list[str]


@router.get("/api/lifecycle/paper-pool")
def read_paper_pool():
    """Paper occupancy, limits, the evidence-ranked queue and the door in force."""
    from forven import paper_door
    from forven.policy import load_pipeline_config, paper_pool_status

    config = load_pipeline_config()
    return {**paper_pool_status(config), "paper_door": paper_door.describe(config)}


@router.get("/api/lifecycle/paper-pool/readmit-candidates")
def read_paper_pool_readmit_candidates(days: int = 30, limit: int = 100):
    """Recent archives whose last paper rejection the research door no longer blocks on (report only)."""
    from forven.evolution import paper_readmit_candidates

    return {"candidates": paper_readmit_candidates(days=days, limit=limit)}


@router.post("/api/lifecycle/paper-pool/requeue")
def requeue_paper_pool(body: PaperPoolRequeueBody):
    """Operator action: move the listed archives back through the research paper door."""
    from forven.evolution import paper_requeue

    if not body.strategy_ids:
        raise HTTPException(status_code=422, detail="strategy_ids is empty")
    if len(body.strategy_ids) > 100:
        raise HTTPException(status_code=422, detail="at most 100 strategies per request")
    return {"results": paper_requeue(body.strategy_ids, actor="api")}


@router.get("/api/lifecycle/paper-pool/live-recheck")
def read_paper_pool_live_recheck():
    """The stored report of how live strategies fare against the new live gate."""
    from forven.db import kv_get
    from forven.paper_pool import LIVE_RECHECK_KEY

    return kv_get(LIVE_RECHECK_KEY) or {"checked_at": None, "strategies": []}


@router.post("/api/lifecycle/paper-pool/live-recheck")
def run_paper_pool_live_recheck():
    """Re-run the report-only live re-check (never demotes anything)."""
    from forven.evolution import paper_live_recheck

    return paper_live_recheck()
