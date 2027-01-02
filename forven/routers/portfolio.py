"""Read-only portfolio evidence and isolated operator simulations."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from forven.api_security import require_operator_access
from forven.portfolio import ledger, read_model, rehearse, research, statements, trials
from forven.portfolio import pool_example, pool_operator, pool_preview, pool_signals, pool_status
from forven.portfolio.models import Key, Mode

router = APIRouter(
    prefix="/api/portfolio",
    tags=["portfolio"],
    dependencies=[Depends(require_operator_access)],
)
TimeQuery = Annotated[int | None, Query(ge=0, le=253402300799999)]


def _call(fn: Callable[..., dict], *args: Any, **kwargs: Any) -> dict:
    try:
        return fn(*args, **kwargs)
    except read_model.ExecutionSchemaUnavailable as exc:
        raise HTTPException(status_code=503, detail="portfolio_schema_incomplete") from exc
    except ledger.Conflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(
            status_code=404, detail="Portfolio record unavailable"
        ) from exc
    except (ValueError, ArithmeticError, OSError) as exc:
        raise HTTPException(
            status_code=422, detail="Invalid portfolio request or evidence"
        ) from exc
    except sqlite3.Error as exc:
        raise HTTPException(
            status_code=503, detail="Portfolio evidence unavailable"
        ) from exc


@router.get("/snapshot")
def snapshot() -> dict:
    return _call(read_model.snapshot)


@router.get("/decisions")
def decisions(
    mode: Mode = "observe",
    run_id: Key = "scanner",
    batch_id: Key | None = None,
    asset: Key | None = None,
    strategy_id: Key | None = None,
    family: Key | None = None,
    outcome: Key | None = None,
    reason: Key | None = None,
    side: Key | None = None,
    stage: Key | None = None,
    lot_check: read_model.LotFilter | None = None,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    as_of_ms: TimeQuery = None,
    since_ms: TimeQuery = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    scope_id: Key | None = None,
) -> dict:
    return _call(read_model.decisions, **locals())


@router.get("/decisions/{decision_id}")
def decision(decision_id: Key, run_id: Key | None = None) -> dict:
    return _call(read_model.decision, decision_id, run_id)


@router.get("/performance")
def performance(
    days: Annotated[int, Query(ge=1, le=366)] = 30, end_ms: TimeQuery = None
) -> dict:
    return _call(read_model.performance, days, end_ms)


@router.get("/reconciliations/example")
def statement_example() -> dict:
    return statements.example()


@router.post("/reconciliations")
def reconcile(body: statements.Statement) -> dict:
    return _call(statements.check, body)


@router.post("/previews")
def preview(body: read_model.Preview) -> dict:
    return _call(read_model.preview, body)


@router.get("/trials")
def trial_list() -> dict:
    return _call(research.trial_list)


@router.get("/trials/example")
def trial_example() -> dict:
    return _call(research.trial_example)


@router.get("/trials/{trial_id}")
def trial_manifest(trial_id: Key) -> dict:
    return _call(research.trial_manifest, trial_id)


@router.post("/trials")
def register_trial(body: trials.Plan) -> dict:
    return _call(research.register, body)


@router.get("/comparisons")
def comparisons(limit: Annotated[int, Query(ge=1, le=100)] = 20) -> dict:
    return _call(research.runs, limit)


@router.get("/comparisons/{run_id}")
def comparison(run_id: Key) -> dict:
    return _call(research.comparison, run_id)


@router.get("/replays/example")
def example() -> dict:
    return research.example()


@router.post("/replays", status_code=202)
def replay(body: research.Request) -> dict:
    return _call(research.enqueue, body)


@router.post("/rehearsals")
def rehearse_safety(body: rehearse.Request) -> dict:
    return _call(rehearse.report)


@router.get("/pool/status")
def pool_status_readback(response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store, private"
    return _call(pool_status.snapshot)


@router.get("/pool/account")
def pool_account_readback(response: Response) -> dict:
    from forven.portfolio.pool_account import snapshot as account_observation

    response.headers["Cache-Control"] = "no-store, private"
    return _call(account_observation)


@router.get("/pool/account/history")
def pool_account_history(response: Response) -> dict:
    from forven.portfolio.pool_continuity import snapshot as history

    response.headers["Cache-Control"] = "no-store, private"
    return _call(history)


@router.get("/pool/account/markets")
def pool_account_markets(response: Response) -> dict:
    from forven.portfolio.pool_markets import snapshot as settings

    response.headers["Cache-Control"] = "no-store, private"
    return _call(settings)


@router.get("/pool/snapshot")
def pool_snapshot(scope_id: Key | None = None) -> dict:
    return _call(pool_operator.snapshot, scope_id)


@router.get("/pool/signals")
def pool_signal_history(
    scope_id: Key,
    to_ms: Annotated[int, Query(ge=0, le=253402300799999)],
    version: Key,
    group: pool_signals.Category | None = None,
    search: Annotated[str, Query(max_length=80)] = "",
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 12,
) -> dict:
    return _call(pool_operator.signals, scope_id, to_ms, version, group, search, offset, limit)


@router.get("/pool/decisions/{batch_id}/{intent}")
def pool_detail(scope_id: Key, batch_id: Key, intent: Key) -> dict:
    return _call(pool_operator.detail, scope_id, batch_id, intent)


@router.post("/pool/preview")
def pool_preview_sizing(body: pool_preview.PreviewRequest) -> dict:
    return _call(pool_operator.preview, body)


@router.post("/pool/evaluate")
def pool_evaluate(body: pool_preview.ExactRequest) -> dict:
    return _call(pool_preview.exact, body)


@router.post("/pool/sandbox/commands")
def pool_change(body: pool_operator.Change) -> dict:
    return _call(pool_operator.change, body)


@router.get("/pool/replay-example")
def pool_replay_example(reservation: bool = False) -> dict:
    tape = pool_example.reservation_example() if reservation else pool_example.rehearsal()
    return tape.model_dump(mode="json")


@router.get("/pool/drill")
def pool_drill_example(long_first: bool = False) -> dict:
    from forven.portfolio.pool_drill import run

    return _call(run, long_first=long_first)


@router.get("/forward-evidence")
def forward_evidence(days: int = Query(default=90, ge=1, le=180)) -> dict:
    from forven.api_domains.forward_evidence import report

    return _call(report, days)


@router.get("/forward-evidence/funding/{trade_id}")
def funding_proposal(trade_id: Key) -> dict:
    from forven.api_domains.forward_evidence import retry

    return _call(retry, trade_id)
