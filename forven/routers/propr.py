"""Propr.xyz prop-firm integration API (PROPR-1).

Deliberately hidden: every route except GET /api/propr/status returns 404
while the hidden integration flag (forven.config.propr_enabled) is off, and
status itself reports only {"enabled": false} in that state — a casual caller
learns nothing. The flag is env/config-only (FORVEN_PROPR_ENABLED) and is NOT
in the settings manifest; real account entries also require explicit live opt-in.
Exits, protective legs and cancellations remain separate from entry permission.
"""

from types import ModuleType

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StrictBool

from forven.api_security import require_operator_access
from forven.config import propr_enabled
from forven.control_plane.credentials import change_propr_key, propr_connection_info
from forven.control_plane import propr_desk, propr_review
from forven.control_plane.propr_review import ReviewedAccount, exclusive_write

router = APIRouter(tags=["propr"], dependencies=[Depends(require_operator_access)])


def _require_enabled() -> None:
    if not propr_enabled():
        # 404 (not 403): while the flag is off this surface does not exist.
        raise HTTPException(status_code=404, detail="Not Found")


def _propr() -> ModuleType:
    from forven.exchange import propr
    return propr


class ApiKeyRequest(BaseModel):
    api_key: str
    credential_revision: str | None = None


class MirrorReview(BaseModel):
    revision: str | None = None
    review: ReviewedAccount | None = None


class MirrorTickRequest(MirrorReview):
    exits_only: StrictBool = False


class MirrorConfigRequest(MirrorReview):
    enabled: StrictBool | None = None
    strategies: list[str] | None = None
    mode: str | None = Field(default=None, pattern="^(manual|track_record)$")


class ClosePositionRequest(BaseModel):
    asset: str = Field(pattern="^[A-Za-z0-9_][A-Za-z0-9_.:/-]{0,79}$")
    position_side: str = Field(pattern="^(long|short)$")
    quantity: float = Field(gt=0, allow_inf_nan=False, strict=True)
    confirm: StrictBool = False
    review: ReviewedAccount | None = None


@router.get("/api/propr/status")
def propr_status(remote: bool = True) -> dict:
    if remote:
        from forven.control_plane.propr_overview import load_status

        adapter = _propr()
        return propr_desk.permissions(adapter, load_status(adapter))
    status = _propr().get_status(include_remote=False)
    if not status.get("enabled"):
        return status
    return {**status, **propr_connection_info(), "background_scorecard": True}


@router.put("/api/propr/api-key")
def propr_set_api_key(body: ApiKeyRequest) -> dict:
    _require_enabled()
    key = str(body.api_key or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="api_key is required")
    with exclusive_write():
        change_propr_key(key, expected_revision=body.credential_revision)
    return {"ok": True, "status": _propr().get_status(include_remote=False)}


@router.delete("/api/propr/api-key")
def propr_clear_api_key(credential_revision: str | None = None) -> dict:
    _require_enabled()
    with exclusive_write():
        change_propr_key(None, expected_revision=credential_revision)
    return {"ok": True}


@router.get("/api/propr/overview")
def propr_overview() -> dict:
    """Independent account sections under a single read deadline."""
    _require_enabled()
    return propr_desk.desk_overview(_propr())


@router.get("/api/propr/mirror")
def propr_get_mirror() -> dict:
    """Mirror config, ledger, challenge limits, unmanaged positions and schedule."""
    _require_enabled()
    return propr_desk.mirror_payload()


@router.get("/api/propr/scorecard")
def propr_scorecard(
    refresh: bool = False, include_track_record: bool = True, background: bool = False,
) -> dict:
    """The page can poll for venue performance without waiting on every live gate."""
    _require_enabled()
    from forven.propr_scorecard import ProprScorecardUnavailable, get_scorecard

    try:
        return get_scorecard(force=refresh, include_track_record=include_track_record, background=background)
    except ProprScorecardUnavailable as exc:
        raise HTTPException(503, "Scorecard unavailable. Check your Propr connection and retry shortly.") from exc


@router.put("/api/propr/mirror")
def propr_update_mirror(body: MirrorConfigRequest) -> dict:
    _require_enabled()
    return propr_desk.update_mirror(
        _propr(), enabled=body.enabled, strategies=body.strategies, mode=body.mode,
        revision=body.revision, review=body.review,
    )


@router.post("/api/propr/mirror/tick")
def propr_mirror_tick_now(body: MirrorTickRequest | None = None) -> dict:
    """Run one reviewed pass. An exits-only pass cannot submit a new entry."""
    _require_enabled()
    request = body or MirrorTickRequest()
    return propr_desk.run_mirror(
        _propr(), revision=request.revision, review=request.review, exits_only=request.exits_only,
    )


@router.post("/api/propr/positions/close")
def propr_close_position(body: ClosePositionRequest) -> dict:
    """Manual reduce-only close. No live entry permission is required."""
    _require_enabled()
    if not body.confirm:
        raise HTTPException(status_code=400, detail="confirm=true is required")
    adapter = _propr()
    with propr_review.reviewed_close(adapter, body.asset, body.position_side, body.quantity, body.review) as side:
        result = adapter.close_position(body.asset, body.quantity, side)
        return propr_review.close_receipt(result, body.quantity, body.review)


@router.post("/api/propr/orders/{order_id}/cancel")
def propr_cancel_order(order_id: str, review: ReviewedAccount | None = None) -> dict:
    _require_enabled()
    adapter = _propr()
    with propr_review.reviewed_cancel(adapter, order_id, review):
        return propr_review.cancellation_receipt(adapter.cancel_order("", order_id), order_id, review)


@router.post("/api/propr/connection-test")
def propr_connection_test() -> dict:
    """Read-only reachability probe for the authenticated account."""
    _require_enabled()
    return propr_desk.connection_test(_propr())
