"""Live probation (forven.probation): the manual twin of every automatic move."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from forven.api_security import require_operator_access

router = APIRouter(tags=["probation"], dependencies=[Depends(require_operator_access)])


class ProbationStartBody(BaseModel):
    confirm: str | None = None
    terms: str | None = None
    evidence_version: str | None = None
    bypass: bool = False
    reason: str = ""


class ProbationSizeBody(BaseModel):
    # None follows the ladder again; 100 graduates (needs GO LIVE).
    size_pct: float | None = None
    confirm: str | None = None


class ProbationCostsBody(BaseModel):
    evidence_version: str


class ProbationGraduateBody(BaseModel):
    confirm: str | None = None
    bypass: bool = False


class ProbationPauseBody(BaseModel):
    paused: bool = True


class ProbationDemoteBody(BaseModel):
    reason: str = ""


class ProbationAutomationBody(BaseModel):
    auto_entry: bool | None = None
    auto_graduate: bool | None = None
    auto_demote: bool | None = None
    confirm: str | None = None


class PaperPolicyBody(BaseModel):
    preset: str | None = None
    fast_pace_per_month: float | None = None
    fast_trades: int | None = None
    fast_days: int | None = None
    regular_pace_per_month: float | None = None
    regular_trades: int | None = None
    regular_days: int | None = None
    slow_trades: int | None = None
    slow_days: int | None = None
    first_live_cycles: int | None = None
    r_loss_holds_enabled: bool | None = None
    max_cumulative_r_loss: float | None = None
    max_peak_drawdown_r: float | None = None
    max_cost_overrun_streak: int | None = None
    adverse_stop_slip_pct: float | None = None
    enforce_adverse_stop_stress: bool | None = None


class PaperPolicyRollbackBody(BaseModel):
    version_id: str


class NormalSizeExceptionBody(BaseModel):
    terms: str
    account_scope: str
    strategy_version: str
    max_loss_usd: float
    ttl_hours: int = 72
    confirm: str


def _call(fn, *args, **kwargs):
    from forven.probation import ProbationError

    try:
        return fn(*args, **kwargs)
    except ProbationError as exc:
        raise HTTPException(
            status_code=400,
            detail={"message": str(exc), "checks": exc.checks, "needs_confirm": exc.needs_confirm},
        ) from None


@router.get("/api/probation")
def read_probation_overview():
    """Every strategy in probation, the ready list, the ladder and the automation switches."""
    from forven import probation

    return probation.overview()


@router.get("/api/probation/badges")
def read_probation_badges():
    """{strategy_id: {state, size_pct}} for strategies in probation (list badges)."""
    from forven import probation

    return probation.stage_badges()


@router.post("/api/probation/strategies/{strategy_id}/reconcile-costs")
def review_probation_costs(strategy_id: str, body: ProbationCostsBody) -> dict:
    """Match closed netted trades to the configured wallet's recorded history."""
    from forven import probation_costs

    return _call(probation_costs.review, strategy_id, body.evidence_version)


@router.get("/api/probation/strategies/{strategy_id}")
def read_strategy_probation(strategy_id: str):
    from forven import probation

    return _call(probation.status, strategy_id)


@router.post("/api/probation/strategies/{strategy_id}/start")
def start_strategy_probation(strategy_id: str, body: ProbationStartBody) -> dict:
    from forven import probation

    return _call(
        probation.start, strategy_id, actor="api", confirm=body.confirm, bypass=body.bypass, reason=body.reason,
        terms=body.terms, evidence_version=body.evidence_version,
    )


@router.post("/api/probation/strategies/{strategy_id}/size")
def set_strategy_probation_size(strategy_id: str, body: ProbationSizeBody):
    from forven import probation

    return _call(probation.set_size, strategy_id, body.size_pct, actor="api", confirm=body.confirm)


@router.post("/api/probation/strategies/{strategy_id}/graduate")
def graduate_strategy_probation(strategy_id: str, body: ProbationGraduateBody):
    from forven import probation

    return _call(probation.graduate, strategy_id, actor="api", confirm=body.confirm, bypass=body.bypass)


@router.post("/api/probation/strategies/{strategy_id}/pause")
def pause_strategy_probation(strategy_id: str, body: ProbationPauseBody):
    from forven import probation

    return _call(probation.pause, strategy_id, body.paused, actor="api")


@router.post("/api/probation/strategies/{strategy_id}/demote")
def demote_strategy_probation(strategy_id: str, body: ProbationDemoteBody):
    from forven import probation

    return _call(probation.demote, strategy_id, actor="api", reason=body.reason.strip() or "Demoted by the operator")


@router.get("/api/probation/automation")
def read_probation_automation():
    from forven import probation

    return probation.get_automation()


@router.post("/api/probation/automation")
def set_probation_automation(body: ProbationAutomationBody):
    from forven import probation

    changes = body.model_dump(exclude={"confirm"})
    return _call(probation.set_automation, changes, actor="api", confirm=body.confirm)


@router.post("/api/probation/check")
def run_probation_check():
    """Run the probation watchdog now (it also runs hourly)."""
    from forven import probation

    return _call(probation.tick)


@router.get("/api/probation/paper-policy")
def read_paper_policy():
    """Current tunable paper-to-live policy, named presets, and rollback history."""
    from forven import paper_policy

    return {
        "policy": paper_policy.get_paper_policy(),
        "presets": paper_policy.PAPER_POLICY_PRESETS,
        "history": paper_policy.policy_history(),
    }


@router.post("/api/probation/paper-policy/preview")
def preview_paper_policy(body: PaperPolicyBody):
    """Dry-run impact preview: compare current vs candidate paper-to-live thresholds."""
    from forven import paper_policy

    patch = {k: v for k, v in body.model_dump().items() if v is not None}
    return paper_policy.preview_paper_policy(patch)


@router.post("/api/probation/paper-policy")
def save_paper_policy(body: PaperPolicyBody):
    """Persist a validated paper-to-live policy revision (versioned, rollbackable)."""
    from forven import paper_policy

    patch = {k: v for k, v in body.model_dump().items() if v is not None}
    saved = paper_policy.save_paper_policy(patch, actor="api")
    return {
        "policy": saved,
        "history": paper_policy.policy_history(),
    }


@router.post("/api/probation/paper-policy/rollback")
def rollback_paper_policy(body: PaperPolicyRollbackBody):
    """Rollback paper-to-live policy to a previous saved version."""
    from forven import paper_policy

    try:
        saved = paper_policy.rollback_paper_policy(body.version_id, actor="api")
    except ValueError as exc:
        raise HTTPException(status_code=404, detail={"message": str(exc)}) from None
    return {
        "policy": saved,
        "history": paper_policy.policy_history(),
    }


@router.get("/api/probation/evidence-audit")
def read_paper_evidence_audit():
    """Read-only Sec 8b breakdown of active paper strategies' validation evidence."""
    from forven import paper_policy

    return paper_policy.audit_paper_evidence()


@router.get("/api/probation/strategies/{strategy_id}/trial-fit")
def read_strategy_trial_fit(strategy_id: str) -> dict:
    from forven.db import get_db
    from forven.portfolio import pool_access as access

    try:
        with get_db() as conn:
            quote = access.offer(conn, strategy_id, refresh=True)
            active = access.exception(conn, strategy_id, quote) if quote.get("exception_id") else None
            return {**quote, "active_exception": active}
    except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
        raise HTTPException(status_code=409, detail={"message": str(exc)}) from None


@router.post("/api/probation/strategies/{strategy_id}/normal-size-exception")
def grant_strategy_normal_size_exception(strategy_id: str, body: NormalSizeExceptionBody):
    """Grant a bound, expiring one-cycle 'Choose normal size' exception (Sec 5)."""
    from forven import paper_policy

    try:
        rec = paper_policy.grant_normal_size_exception(
            strategy_id,
            terms=body.terms,
            account_scope=body.account_scope,
            strategy_version=body.strategy_version,
            max_loss_usd=body.max_loss_usd,
            ttl_hours=body.ttl_hours,
            actor="api",
            confirm=body.confirm,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"message": str(exc)}) from None
    return {"exception": rec, "trial": paper_policy.get_first_live_trial(strategy_id)}


@router.delete("/api/probation/strategies/{strategy_id}/normal-size-exception")
def revoke_strategy_normal_size_exception(strategy_id: str):
    """Revoke an active 'Choose normal size' exception."""
    from forven import paper_policy

    rec = paper_policy.revoke_normal_size_exception(strategy_id, actor="api")
    return {"revoked": rec, "trial": paper_policy.get_first_live_trial(strategy_id)}
