"""Phase 1 (P1-T12) — Brain API: memory, decisions, recall.

Backs the SvelteKit `/brain` page (P1-T14..T17) and the Settings auxiliary
picker (P1-T18). All endpoints are auth-protected by the global
`ApiKeyMiddleware`. The shape of every response is the contract — any change
must be matched in `frontend/src/lib/api/brain.ts` (P1-T13).
"""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StrictBool

from forven.api_domains.auxiliary_models import auxiliary_overview, update_auxiliary_slots
from forven.api_security import require_operator_access
from forven import recall as recall_mod
from forven.api_domains import brain_console
from forven.brain_memory import (
    BrainMemoryConflict,
    BrainMemoryTooLargeError,
    MAX_MEMORY_CHARS,
    get_memory_with_meta,
    list_history,
    set_memory,
)

router = APIRouter(prefix="/api/brain", tags=["brain"], dependencies=[Depends(require_operator_access)])


@router.get("/overview")
def get_overview_endpoint() -> dict[str, Any]:
    return brain_console.overview()


class _RunNowBody(BaseModel):
    message: str | None = Field(default=None, max_length=1000)
    force: StrictBool = False


@router.post("/run-now")
def trigger_brain_cycle_endpoint(body: _RunNowBody | None = None) -> dict[str, Any]:
    """Request a manual cycle with the scheduled tool restrictions."""
    request = body or _RunNowBody()
    try:
        return brain_console.queue_cycle(request.message, allow_duplicate=request.force)
    except brain_console.BrainPaused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class _MemoryPutBody(BaseModel):
    body: str = Field(..., description="Full replacement body. Max 2000 chars.")
    mutation_type: Literal["replace"] = "replace"
    expected_revision: str | None = Field(default=None, max_length=64)
    mutated_by: str | None = None


@router.get("/memory")
def get_memory_endpoint() -> dict[str, Any]:
    """Return the current Brain operational memory plus metadata."""
    return get_memory_with_meta()


@router.put("/memory")
def put_memory_endpoint(body: _MemoryPutBody) -> dict[str, Any]:
    """Full overwrite of the Brain memory body. 422 if cap exceeded."""
    try:
        set_memory(
            body.body,
            mutated_by=body.mutated_by or "operator",
            mutation_type=body.mutation_type,
            expected_revision=body.expected_revision,
        )
    except BrainMemoryConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except BrainMemoryTooLargeError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "memory_cap_exceeded",
                "current_len": exc.current_len,
                "attempted_len": exc.attempted_len,
                "cap": exc.cap,
            },
        )
    return get_memory_with_meta()


@router.get("/memory/history")
def get_memory_history_endpoint(limit: int = Query(20, ge=1, le=200)) -> dict[str, Any]:
    """Return the most recent memory mutation rows, newest first."""
    return {"history": list_history(limit=limit), "cap": MAX_MEMORY_CHARS}


# --------------------------------------------------------------------------- #
# Decisions                                                                   #
# --------------------------------------------------------------------------- #


@router.get("/decisions")
def list_decisions(
    cycle_id: str | None = None,
    action_type: str | None = None,
    strategy_id: str | None = None,
    outcome: str | None = None,
    has_tasks: bool | None = None,
    hours: int | None = Query(None, ge=1, le=24 * 365),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """Paginated list of brain decisions with optional filters."""
    return brain_console.decisions(
        cycle_id=cycle_id, action_type=action_type, strategy_id=strategy_id, outcome=outcome,
        has_tasks=has_tasks, hours=hours, limit=limit, offset=offset,
    )


@router.get("/decisions/{decision_id}")
def get_decision_endpoint(decision_id: int) -> dict[str, Any]:
    decision = brain_console.decision_detail(decision_id)
    if not decision:
        raise HTTPException(status_code=404, detail="decision not found")
    return decision


@router.get("/recall")
def recall_endpoint(
    q: str = Query(..., description="Free-text recall query"),
    scope: Literal["all", "decisions", "tasks"] = "all",
    limit: int = Query(5, ge=1, le=20),
) -> dict[str, Any]:
    """Hybrid FTS5 + auxiliary-LLM recall. Same shape as the Brain tool envelope."""
    try:
        result = recall_mod.recall_similar_situation(q, scope=scope, limit=limit)
    except Exception:  # noqa: BLE001 — recall must never 500
        return {
            "ok": False,
            "error": "recall_failed",
            "detail": "Recall is unavailable. Check the configured model and local index before retrying.",
            "summary": "",
            "hits": [],
            "aux_model": None,
            "latency_ms": 0,
        }
    return {
        "ok": True,
        "query": q,
        "scope": scope,
        "limit": limit,
        **result,
    }


# --------------------------------------------------------------------------- #
# Auxiliary model routing (Settings -> Models)                                #
# --------------------------------------------------------------------------- #


class _AuxiliaryEntry(BaseModel):
    provider: str | None
    model_id: str | None
    base_url: str | None = None
    api_key: str | None = None
    clear_credentials: StrictBool = False
    expected_revision: str | None = None


class _AuxiliaryUpdateBody(BaseModel):
    auxiliary: dict[str, _AuxiliaryEntry]


@router.get("/auxiliary")
def get_auxiliary_endpoint() -> dict[str, Any]:
    """List routing assignments without returning keys or private endpoints."""
    return auxiliary_overview()


@router.put("/auxiliary")
def put_auxiliary_endpoint(body: _AuxiliaryUpdateBody) -> dict[str, Any]:
    """Merge explicit edits. Omitted or null credential fields retain existing values."""
    return update_auxiliary_slots({kind: row.model_dump() for kind, row in body.auxiliary.items()})


__all__ = ["router"]
