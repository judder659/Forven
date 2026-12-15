"""Propr.xyz prop-firm integration API (PROPR-1).

Deliberately hidden: every route except GET /api/propr/status returns 404
while the hidden integration flag (forven.config.propr_enabled) is off, and
status itself reports only {"enabled": false} in that state — a casual caller
learns nothing. The flag is env/config-only (FORVEN_PROPR_ENABLED) and is NOT
in the settings manifest; OPENING a position additionally requires
FORVEN_ALLOW_PROPR_LIVE, while closes, protective legs and cancels need only
the integration flag (PROPR-PERM-2 — see forven/exchange/propr.py).
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from forven.api_security import require_operator_access
from forven.config import propr_enabled
from forven.control_plane.credentials import change_propr_key, propr_connection_info
from forven.control_plane.propr_review import ReviewedAccount, reviewed_account

router = APIRouter(tags=["propr"], dependencies=[Depends(require_operator_access)])


def _require_enabled() -> None:
    if not propr_enabled():
        # 404 (not 403): while the flag is off this surface does not exist.
        raise HTTPException(status_code=404, detail="Not Found")


def _propr():
    from forven.exchange import propr
    return propr


class ApiKeyRequest(BaseModel):
    api_key: str


class MirrorConfigRequest(BaseModel):
    enabled: bool | None = None
    strategies: list[str] | None = None
    mode: str | None = Field(default=None, pattern="^(manual|track_record)$")


class ClosePositionRequest(BaseModel):
    asset: str
    position_side: str = Field(pattern="^(long|short)$")
    quantity: float = Field(gt=0)
    confirm: bool = False
    review: ReviewedAccount | None = None


@router.get("/api/propr/status")
def propr_status(remote: bool = True) -> dict:
    if remote:
        from forven.control_plane.propr_overview import load_status

        return load_status(_propr())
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
    change_propr_key(key)
    return {"ok": True, "status": _propr().get_status(include_remote=False)}


@router.delete("/api/propr/api-key")
def propr_clear_api_key() -> dict:
    _require_enabled()
    change_propr_key(None)
    return {"ok": True}


@router.get("/api/propr/overview")
def propr_overview() -> dict:
    """Independent account sections under a single read deadline."""
    _require_enabled()
    from forven.control_plane.propr_overview import load_overview

    return load_overview(_propr())


@router.get("/api/propr/mirror")
def propr_get_mirror():
    """Mirror config + per-trade mirror state + strategies the picker offers.

    The mirror is an observer: it copies roster strategies' trades onto the
    Propr account and never touches live/paper execution itself.

    ``unmanaged`` (PROPR-RECONCILE-1) carries the last reconcile's ORPHANED venue
    positions — real leveraged exposure on the challenge account that no mirror
    state entry accounts for (a lost KV write, a hand-placed order). The mirror
    already detects and records them; without surfacing them here the page showed
    a tidy roster while the account carried positions nothing was watching.

    ``halt`` carries ``anchor_source`` / ``daily_rule_fully_enforced`` (PROPR-ANCHOR-1)
    so the challenge-rules panel can say "daily rule only PARTIALLY enforced today"
    on a day whose opening balance we never observed, instead of drawing a gauge
    that implies the venue's daily-loss rule is fully mirrored.
    """
    _require_enabled()
    from forven import propr_mirror

    halt = propr_mirror.get_halt_state()
    # SLICE-1: the challenge account is divided equally across the roster, so the
    # panel can answer "how big will each member trade?" instead of leaving it to
    # be inferred. Derived from the halt state's equity (the same figure the daily
    # rules are measured against) so the two can never disagree on screen.
    capital_slice = None
    try:
        equity = float((halt or {}).get("equity") or 0.0)
        if equity > 0:
            _slice, meta = propr_mirror.mirror_equity_slice(equity)
            # MIRROR-RISK-1: the RESOLVED risk setting, so the page shows the
            # number the next order will actually use (not a hardcoded caption).
            risk_frac = propr_mirror.mirror_risk_fraction()
            meta["risk_pct"] = round(risk_frac * 100.0, 4)
            if meta.get("slice_usd"):
                meta["risk_usd_per_trade"] = round(float(meta["slice_usd"]) * risk_frac, 2)
            capital_slice = meta
    except Exception:  # noqa: BLE001 — a display figure must never break the panel
        capital_slice = None

    return {
        "enabled": propr_mirror.mirror_enabled(),
        "mode": propr_mirror.roster_mode(),
        "strategies": propr_mirror.mirror_roster(),
        "candidates": propr_mirror.roster_candidates(),
        "state": propr_mirror.get_state(),
        "halt": halt,
        "unmanaged": propr_mirror.get_unmanaged_state(),
        "capital_slice": capital_slice,
    }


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
def propr_update_mirror(body: MirrorConfigRequest):
    _require_enabled()
    if body.enabled is None and body.strategies is None and body.mode is None:
        raise HTTPException(status_code=400, detail="nothing to update")
    if body.enabled and not _propr().get_api_key():
        raise HTTPException(status_code=400, detail="configure the Propr API key first")
    from forven import propr_mirror

    try:
        result = propr_mirror.set_mirror_config(
            enabled=body.enabled, strategy_ids=body.strategies, mode=body.mode
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    from forven.propr_scorecard import invalidate_scorecard

    invalidate_scorecard()
    return {"ok": True, **result}


@router.post("/api/propr/mirror/tick")
def propr_mirror_tick_now():
    """Force one observer pass (the scheduler runs it every 60s anyway)."""
    _require_enabled()
    from forven.propr_mirror import mirror_tick

    return {"ok": True, "result": mirror_tick()}


@router.post("/api/propr/positions/close")
def propr_close_position(body: ClosePositionRequest) -> dict:
    """Manual reduce-only close of a Propr position from the page.

    NOT gated by FORVEN_ALLOW_PROPR_LIVE. A close is risk-REDUCING, so it goes
    through the adapter's reduce lane (PROPR-PERM-2), which asks only for the
    integration flag — refusing an exit would strand the position this endpoint
    exists to unwind. Opens are the ones that need the opt-in.
    """
    _require_enabled()
    if not body.confirm:
        raise HTTPException(status_code=400, detail="confirm=true is required")
    side = "sell" if body.position_side == "long" else "buy"
    try:
        adapter = _propr()
        with reviewed_account(adapter, body.review):
            result = adapter.close_position(body.asset, body.quantity, side)
    except RuntimeError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    if isinstance(result, dict) and result.get("error"):
        raise HTTPException(status_code=502, detail=str(result["error"]))
    return {"ok": True, "result": result}


@router.post("/api/propr/orders/{order_id}/cancel")
def propr_cancel_order(order_id: str, review: ReviewedAccount | None = None) -> dict:
    _require_enabled()
    try:
        adapter = _propr()
        with reviewed_account(adapter, review):
            result = adapter.cancel_order("", order_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    if isinstance(result, dict) and result.get("error"):
        raise HTTPException(status_code=502, detail=str(result["error"]))
    return {"ok": True, "result": result}


@router.post("/api/propr/connection-test")
def propr_connection_test():
    """Read-only reachability probe: health, auth, attempts, positions."""
    _require_enabled()
    propr = _propr()
    report: dict = {"base_url": propr.get_base_url()}
    checks: list[dict] = []

    def _check(name: str, fn):
        try:
            value = fn()
            checks.append({"name": name, "ok": True, "detail": value})
        except Exception as exc:
            checks.append({"name": name, "ok": False, "detail": str(exc)})

    _check("user", lambda: propr.get_user())
    _check("attempts", lambda: propr.list_challenge_attempts())
    _check("account", lambda: propr.resolve_account(force_refresh=True))
    _check("positions", lambda: propr.raw_positions())
    report["checks"] = checks
    report["ok"] = all(c["ok"] for c in checks)
    return report
