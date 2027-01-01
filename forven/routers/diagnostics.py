"""Diagnostics API: /api/diagnostics/snapshot, /api/diagnostics/resumable.

Backs the /diagnostics frontend page (T12) and the LaunchBanner (T15).
The shape of ``snapshot`` is the contract: any change here must be
matched in ``frontend/src/lib/api/diagnostics.ts`` (T11).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from forven.api_security import require_operator_access
from forven.diagnostics import api_snapshot
from forven.task_progress import NOT_INTERRUPTED, list_resumable_tasks, resume_interrupted_task

router = APIRouter(prefix="/api/diagnostics", tags=["diagnostics"])


@router.get("/snapshot")
def get_snapshot() -> dict:
    """Aggregated health checks + cost / truncation rollups."""
    return api_snapshot()


@router.get("/resumable", dependencies=[Depends(require_operator_access)])
def get_resumable_tasks() -> dict:
    """List interrupted tasks waiting to be resumed."""
    return {"tasks": list_resumable_tasks(include_payload=False)}


@router.post("/resumable/{task_id}/resume", dependencies=[Depends(require_operator_access)])
def post_resume_task(task_id: int) -> dict:
    """Flip an interrupted task back to ``pending`` so the runner picks it up."""
    reason = resume_interrupted_task(task_id)
    if reason:
        raise HTTPException(status_code=404 if reason == NOT_INTERRUPTED else 409, detail=reason)
    return {"ok": True, "task_id": task_id}
