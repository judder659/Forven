from typing import Any

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field

from forven import api_core as core
from forven.api_domains import paper as paper_domain
from forven.api_domains import paper_control as paper_control_domain
from forven.api_desk_review import bind_review
from forven.api_security import require_operator_access
from forven.paper_revalidation import PaperRevalidationStatus

router = APIRouter(tags=["paper"], dependencies=[Depends(require_operator_access)])


# The large polled payloads declare a return type on purpose. With one, FastAPI
# validates in the worker thread and writes the JSON through Pydantic; without
# one it walks the whole payload with jsonable_encoder on the event loop, which
# for a multi-megabyte body stalls every other request and the live WebSocket.
@router.get("/api/paper/sessions")
def get_paper_sessions(
    include_deployed: bool = False,
    only_deployed: bool = False,
    session_limit: int | None = None,
    trades_limit: int = 500,
) -> list[dict[str, Any]]:
    return paper_domain.get_paper_sessions(
        include_deployed=include_deployed,
        only_deployed=only_deployed,
        session_limit=session_limit,
        trades_limit=trades_limit,
    )


@router.get("/api/paper/revalidation")
def paper_revalidation_queue(
    limit: int = Query(50, ge=1, le=250), offset: int = Query(0, ge=0),
    status: PaperRevalidationStatus | None = None,
) -> dict[str, Any]:
    """Read the current engine's paper validation queue without starting work."""
    return paper_domain.get_paper_revalidation_queue(limit, offset, status)


class PaperRevalidationRetry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    retry_token: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post("/api/paper/revalidation/{strategy_id}/retry")
def retry_paper_revalidation(strategy_id: str, body: PaperRevalidationRetry) -> dict[str, object]:
    """Queue a repaired paper check for the next worker pass."""
    return paper_domain.retry_paper_revalidation(strategy_id, body.retry_token)


@router.get("/api/paper/summary")
def get_paper_summary(include_deployed: bool = False) -> dict[str, Any]:
    """Per-session PnL rollup + close_reason breakdown for paper sessions."""
    return paper_domain.get_paper_summary(include_deployed=include_deployed)


@router.post("/api/paper/service/start")
def start_paper_service(high_activity_test: bool = False, run_scan_now: bool = True):
    return paper_domain.start_paper_service(high_activity_test=high_activity_test, run_scan_now=run_scan_now)


@router.post("/api/paper/service/stop")
def stop_paper_service(disable_test_mode: bool = True):
    return paper_domain.stop_paper_service(disable_test_mode=disable_test_mode)


@router.get("/api/paper/sessions/{session_id}")
def get_paper_session(session_id: str):
    return paper_domain.get_paper_session(session_id)


@router.get("/api/paper/sessions/{session_id}/trades")
def get_paper_session_trades(session_id: str, limit: int = 50):
    return paper_domain.get_paper_session_trades(session_id, limit=limit)


@router.get("/api/paper/sessions/{session_id}/markers")
def get_paper_session_markers(
    session_id: str,
    limit: int = 500,
    include_generated: bool = False,
):
    return paper_domain.get_paper_session_markers(
        session_id,
        limit=limit,
        include_generated=include_generated,
    )


@router.get("/api/paper/sessions/{session_id}/indicators")
def get_paper_session_indicators(
    session_id: str,
    indicators: str | None = None,
    limit: int = 500,
    timeframe: str | None = None,
):
    return paper_domain.get_paper_session_indicators(
        session_id,
        indicators=indicators,
        limit=limit,
        timeframe=timeframe,
    )


@router.get("/api/paper/sessions/{session_id}/chart")
def get_paper_session_chart(
    session_id: str,
    limit: int = 2000,
    timeframe: str | None = None,
):
    """Single chart bundle: bars + real registry indicators + full-history triggers
    + actual trade markers + the open position's active stop/take-profit/trailing."""
    return paper_domain.get_paper_session_chart(
        session_id,
        limit=limit,
        timeframe=timeframe,
    )


@router.get("/api/paper/sessions/{session_id}/replay/bars")
def get_paper_session_replay_bars(
    session_id: str,
    limit: int = 500,
    timeframe: str | None = None,
):
    return paper_domain.get_paper_session_replay_bars(
        session_id,
        limit=limit,
        timeframe=timeframe,
    )


# --------------------------------------------------------------------------- #
# Manual position controls (operator-guarded via the router dependency above).
# Each returns the refreshed compat session; the domain layer raises HTTPException
# with a clear status on failure (paper-only; deployed/live sessions are rejected).
# --------------------------------------------------------------------------- #
@router.post("/api/paper/sessions/{session_id}/close-position", dependencies=[Depends(bind_review)])
def close_paper_position(session_id: str, body: core.PaperClosePositionBody):
    return paper_control_domain.close_paper_position(session_id, reason=body.reason)


@router.post("/api/paper/sessions/{session_id}/partial-close", dependencies=[Depends(bind_review)])
def partial_close_paper_position(session_id: str, body: core.PaperPartialCloseBody):
    return paper_control_domain.partial_close_paper_position(session_id, qty=body.qty, pct=body.pct)


@router.post("/api/paper/sessions/{session_id}/open-position", dependencies=[Depends(bind_review)])
def open_paper_position(
    session_id: str,
    body: core.PaperOpenPositionBody,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return paper_control_domain.open_manual_position(
        session_id,
        direction=body.direction,
        size=body.size,
        risk_pct=body.risk_pct,
        leverage=body.leverage,
        stop_loss_price=body.stop_loss_price,
        take_profit_price=body.take_profit_price,
        idempotency_key=idempotency_key,
    )


@router.post("/api/paper/sessions/{session_id}/position/stop-loss", dependencies=[Depends(bind_review)])
def adjust_paper_stop_loss(session_id: str, body: core.PaperAdjustLevelBody):
    return paper_control_domain.adjust_stop_loss(session_id, price=body.price)


@router.post("/api/paper/sessions/{session_id}/position/take-profit", dependencies=[Depends(bind_review)])
def adjust_paper_take_profit(session_id: str, body: core.PaperAdjustLevelBody):
    return paper_control_domain.adjust_take_profit(session_id, price=body.price)


@router.post("/api/paper/sessions/{session_id}/flip", dependencies=[Depends(bind_review)])
def flip_paper_position(session_id: str):
    return paper_control_domain.flip_position(session_id)


@router.post("/api/paper/sessions/{session_id}/position/auto-management", dependencies=[Depends(bind_review)])
def set_paper_auto_management(session_id: str, body: core.PaperAutoManagementBody):
    return paper_control_domain.set_manual_pause(session_id, paused=body.paused)


# --------------------------------------------------------------------------- #
# Paper-only Cross-Sectional Momentum book (XS-VolMom; never touches live).
# --------------------------------------------------------------------------- #
@router.get("/api/paper/xs-momentum")
def get_xs_momentum_paper(history_limit: int = 60) -> dict[str, Any]:
    from forven.xs_momentum_paper import get_xs_momentum_paper_status

    return get_xs_momentum_paper_status(history_limit=history_limit)


@router.post("/api/paper/xs-momentum/rebalance")
def trigger_xs_momentum_paper_rebalance(force: bool = False) -> dict[str, Any]:
    from forven.xs_momentum_paper import rebalance_xs_momentum_paper

    return rebalance_xs_momentum_paper(force=force)


@router.get("/api/paper/maker-shadow")
def get_paper_maker_shadow(
    days: int = Query(default=30, ge=1, le=365),
    offset_bps: float = Query(default=0.0, ge=0.0, le=50.0),
) -> dict[str, Any]:
    """Read-only shadow comparison of post-only maker vs taker fills on closed paper 4h trades."""
    from forven.maker_shadow import evaluate_maker_shadow

    return evaluate_maker_shadow(days=days, offset_bps=offset_bps)
