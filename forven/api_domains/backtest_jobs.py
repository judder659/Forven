"""Durable, bounded background submission for interactive backtests."""

import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from fastapi import HTTPException

from forven.api_models import BacktestSubmitBody
from forven.db import _now, get_db_immediate

log = logging.getLogger(__name__)
_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="manual-backtest")
_CAPACITY = threading.BoundedSemaphore(8)


def _update_job(
    result_id: str, *, expected_job: str | None = None, expected_status: str | None = None, **updates: object,
) -> bool:
    """Claim or refresh the same visible task, never a newer or completed job."""
    with get_db_immediate() as conn:
        row = conn.execute(
            """SELECT config_json FROM backtest_results b WHERE result_id=?
               AND NULLIF(TRIM(deleted_at), '') IS NULL
               AND NOT EXISTS (SELECT 1 FROM backtest_result_trash t WHERE t.result_id=b.result_id)""",
            (result_id,),
        ).fetchone()
        if not row:
            return False
        config = json.loads(row["config_json"] or "{}")
        if (not isinstance(config, dict) or config.get("status") not in {"queued", "running"}
                or (expected_job and config.get("job_id") != expected_job)
                or (expected_status and config.get("status") != expected_status)):
            return False
        config.update(updates)
        config["heartbeat_at"] = _now()
        conn.execute(
            "UPDATE backtest_results SET config_json = ? WHERE result_id = ?",
            (json.dumps(config), result_id),
        )
        return True


def _heartbeat(result_id: str, job_id: str, stopped: threading.Event) -> None:
    while not stopped.wait(30):
        try:
            if not _update_job(result_id, expected_job=job_id, expected_status="running"):
                return
        except Exception:
            log.exception("Backtest heartbeat failed for %s", result_id)


def _run_job(body: BacktestSubmitBody, job_id: str, result_id: str) -> None:
    from forven import api_core as core

    stopped = threading.Event()
    heartbeat = threading.Thread(
        target=_heartbeat, args=(result_id, job_id, stopped), daemon=True,
        name=f"heartbeat-{job_id}",
    )
    try:
        if not _update_job(
            result_id, expected_job=job_id, expected_status="queued",
            status="running", progress="Running backtest and saving results",
        ):
            return
        heartbeat.start()
        core.post_backtest_submit(body, job_id=job_id, result_id=result_id)
        if _update_job(result_id, expected_job=job_id, expected_status="running",
                       status="succeeded", completed_at=_now(), progress=None):
            from forven.backtest_api import publish_committed_result

            if not body.offline_example:
                publish_committed_result(str(body.strategy_id or body.lifecycle_id), result_id, job_id)
    except BaseException as exc:
        detail = str(exc.detail) if isinstance(exc, HTTPException) else str(exc) or type(exc).__name__
        _update_job(result_id, expected_job=job_id, expected_status="running",
                    status="failed", error=detail, completed_at=_now(), progress=None)
        if isinstance(exc, HTTPException) and 400 <= exc.status_code < 500:
            log.info("Background backtest %s stopped: %s", job_id, detail)
        else:
            log.exception("Background backtest %s failed", job_id)
    finally:
        stopped.set()
        if heartbeat.ident is not None:
            heartbeat.join(timeout=2)
        _CAPACITY.release()


def submit_backtest_job(body: BacktestSubmitBody) -> dict[str, str]:
    """Persist a pollable job before dispatch; calculation never holds HTTP open."""
    from forven import api_core as core
    from forven.gauntlet.worker import process_owner

    strategy_id = str(body.strategy_id or body.lifecycle_id or "").strip()
    if not strategy_id:
        raise HTTPException(status_code=400, detail="strategy_id is required")
    row = core._require_existing_strategy_row(strategy_id)
    strategy_id = str(row.get("id") or strategy_id)
    owner = process_owner()

    job_id = f"bt_{uuid4().hex[:12]}"
    result_id = f"{strategy_id}-manual-{uuid4().hex[:12]}"
    now = _now()
    # Store a frozen request for audit and return quickly, before runtime
    # discovery, data loading, signal generation or chart construction. An
    # omitted symbol/timeframe means the strategy's own market: freeze that too,
    # so the job row (kept for good if the job fails) names the market it runs.
    snapshot = body.model_copy(deep=True, update={
        "strategy_id": strategy_id,
        "symbol": body.symbol or row.get("symbol"),
        "timeframe": body.timeframe or row.get("timeframe"),
    })
    config = {
        **snapshot.model_dump(exclude_none=True), **owner, "strategy_id": strategy_id,
        "job_id": job_id, "status": "queued", "background_submit": True,
        "submitted_at": now, "heartbeat_at": now, "progress": "Waiting for a backtest worker",
    }
    if not _CAPACITY.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="Backtest queue is full; wait for an existing run to finish.")
    try:
        core._persist_backtest_result_row(
            result_id=result_id, strategy_id=strategy_id, result_type=snapshot.stored_result_type,
            symbol=snapshot.symbol, timeframe=snapshot.timeframe, start_date=body.start, end_date=body.end,
            metrics={"status": "queued"}, config=config, created_at=now,
        )
        _EXECUTOR.submit(_run_job, snapshot, job_id, result_id)
    except Exception as exc:
        try:
            _update_job(result_id, expected_job=job_id, expected_status="queued",
                        status="failed", error=str(exc), completed_at=_now(), progress=None)
        finally:
            _CAPACITY.release()
        raise
    return {"job_id": job_id, "result_id": result_id, "status": "queued"}
