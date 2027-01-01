"""Live netting engine (forven.live_netting): status, switch, settings, operator tools."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from forven import live_netting
from forven.api_security import require_operator_access

router = APIRouter(tags=["live-netting"], dependencies=[Depends(require_operator_access)])

DISABLE_CONFIRMATION = "ONE PER COIN"


class LiveNettingSwitchBody(BaseModel):
    enabled: bool
    confirm: str | None = None


class LiveNettingSettingsBody(BaseModel):
    slots_override: int | None = None
    slot_coverage_pct: float | None = None
    disaster_gap_pct: float | None = None


class LiveNettingResolveBody(BaseModel):
    coin: str
    action: str


class LiveNettingRetireBody(BaseModel):
    coin: str
    mark_price: float | None = None
    reason: str = "Emergency zero-net ledger retirement"
    confirm: str


class SharedPoolSettingsBody(BaseModel):
    sizing_share_pct: float | None = None
    sizing_anchor_usd: float | None = None
    max_total_risk_pct: float | None = None
    max_emergency_risk_pct: float | None = None
    max_coin_risk_pct: float | None = None
    max_outage_coin_risk_pct: float | None = None
    max_adverse_funding_bps: float | None = None


@router.get("/api/live/netting")
def read_live_netting() -> dict:
    return live_netting.status()


@router.post("/api/live/netting")
def switch_live_netting(body: LiveNettingSwitchBody) -> dict:
    # Off is the unusual state now: it brings back one-strategy-per-coin, so that
    # is the direction that asks for the typed word.
    if not body.enabled and str(body.confirm or "").strip().upper() != DISABLE_CONFIRMATION:
        raise HTTPException(
            status_code=400,
            detail=f"Type {DISABLE_CONFIRMATION} to turn shared coins off.",
        )
    try:
        return live_netting.set_enabled(body.enabled)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/live/netting/settings")
def update_live_netting_settings(body: LiveNettingSettingsBody) -> dict:
    try:
        return live_netting.update_settings(
            slots_override=body.slots_override,
            slot_coverage_pct=body.slot_coverage_pct,
            disaster_gap_pct=body.disaster_gap_pct,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/live/netting/check")
def check_live_netting() -> dict:
    """Run the books-versus-exchange check now instead of waiting for the next pass."""
    try:
        result = live_netting.sweep()
    except Exception as exc:  # noqa: BLE001 - surface an unreachable exchange to the operator
        raise HTTPException(status_code=502, detail=f"Could not check the exchange: {exc}") from exc
    return {"check": result, **live_netting.status()}


@router.post("/api/live/netting/resolve")
def resolve_live_netting(body: LiveNettingResolveBody) -> dict:
    try:
        result = live_netting.resolve_mismatch(body.coin, body.action)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Exchange call failed: {exc}") from exc
    return {"result": result, **live_netting.status()}


@router.post("/api/live/netting/retire-offsetting")
def retire_offsetting_live_legs(body: LiveNettingRetireBody) -> dict:
    """Sec 7a atomic ledger adjustment retiring exact equal opposing legs during a halt."""
    try:
        result = live_netting.retire_offsetting_legs(
            body.coin,
            mark_price=body.mark_price,
            reason=body.reason,
            actor="api",
            confirm=body.confirm,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"result": result, **live_netting.status()}


@router.post("/api/live/netting/pool-settings")
def update_shared_pool_settings(body: SharedPoolSettingsBody) -> dict:
    """Tune shared-capital pool sizing basis and risk caps safely within bounds."""
    from forven import shared_pool
    from forven.db import kv_get, kv_set, kv_write_scope

    bounds = {
        "sizing_share_pct": ("live_pool_sizing_share_pct", 1.0, 50.0),
        "sizing_anchor_usd": ("live_pool_sizing_anchor_usd", 0.0, 250.0),
        "max_total_risk_pct": ("live_pool_max_total_risk_pct", 0.5, shared_pool.POOL_DEFAULTS["live_pool_max_total_risk_pct"]),
        "max_emergency_risk_pct": ("live_pool_max_emergency_risk_pct", 2.0, shared_pool.POOL_DEFAULTS["live_pool_max_emergency_risk_pct"]),
        "max_coin_risk_pct": ("live_pool_max_coin_risk_pct", 0.25, shared_pool.POOL_DEFAULTS["live_pool_max_coin_risk_pct"]),
        "max_outage_coin_risk_pct": ("live_pool_max_outage_coin_risk_pct", 1.0, shared_pool.POOL_DEFAULTS["live_pool_max_outage_coin_risk_pct"]),
        "max_adverse_funding_bps": ("live_pool_max_adverse_funding_bps", 0.0, 20.0),
    }
    updates: dict[str, float] = {}
    for field, (kv_key, lo, hi) in bounds.items():
        val = getattr(body, field)
        if val is not None:
            if val < lo or val > hi:
                raise HTTPException(status_code=400, detail=f"{field} must be between {lo:g} and {hi:g}")
            updates[kv_key] = round(float(val), 4)
    if updates:
        # Wallet routing and pool limits share one settings record.
        with kv_write_scope():
            cfg = dict(kv_get("forven:settings", {}) or {})
            cfg.update(updates)
            if "live_pool_max_total_risk_pct" in updates:
                cfg["live_max_total_open_risk_pct"] = updates["live_pool_max_total_risk_pct"]
            kv_set("forven:settings", cfg)
    return {"updated": updates, **live_netting.status()}


class EngineReviewBody(BaseModel):
    review_id: str
    confirm: str


class EngineRetryBody(BaseModel):
    strategy_id: str
    attempt: str


@router.get("/api/live/netting/engine-review")
def get_engine_review() -> dict:
    from forven.portfolio.engine_review import overview

    return overview()


@router.post("/api/live/netting/engine-review/approve")
def approve_engine_review(body: EngineReviewBody) -> dict:
    from forven.portfolio.engine_review import approve

    try:
        return {"approved": approve(body.review_id, body.confirm)}
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/api/live/netting/engine-review/retry")
def retry_engine_review(body: EngineRetryBody) -> dict:
    from forven.portfolio.engine_replay import retry

    try:
        retry(body.strategy_id, body.attempt)
        return {"queued": True}
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
