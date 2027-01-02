"""Robustness engine — the domain logic behind the validation suite.

Walk-forward, Monte Carlo, parameter-jitter, cost-stress and regime-split
analysis; artifact validation; the composite robustness score; verdict
reconciliation; and the inline/submit result runners that persist every
artifact the paper gate reads.

ARCH-03: all of this used to live inside ``forven.routers.robustness``. The
consequence was that the autonomous gauntlet — the thing that decides whether a
strategy reaches paper — could only invoke its own validation suite by importing
the web layer and calling a decorated FastAPI endpoint. The endpoints now sit on
top of this module and add nothing but routing, so an HTTP call and a gauntlet
call run byte-identical code.

IMPORT-TIME SIDE EFFECTS ARE FORBIDDEN HERE (JOB-SWEEP-1). This module is
imported by every spawn-context pool worker that unpickles
``_monte_carlo_bootstrap_worker`` / ``_regime_classify_trades_worker``, so
anything that runs at import runs once per pool spawn against the LIVE database.
``_cleanup_orphaned_running_jobs`` is called from the API startup hook only.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from concurrent.futures import Future, ThreadPoolExecutor
from uuid import uuid4

import numpy as np
import pandas as pd
from fastapi import HTTPException
from pydantic import BaseModel

from forven.robustness.models import (
    CostStressBody,
    MonteCarloBody,
    ParamJitterBody,
    RegimeSplitBody,
    WalkForwardBody,
)

# The logger CHANNEL is deliberately unchanged by the ARCH-03 split.
# ``_log_robustness_finalized`` emits a shape-stable single-line record that
# downstream grep/SIEM rules pin to, and those rules match the channel as well as
# the message — renaming it would silently break them with no test failure.
log = logging.getLogger("forven.routers.robustness")

VALIDATION_RESULT_TYPES = {
    "walk_forward",
    "monte_carlo",
    "param_jitter",
    "cost_stress",
    "regime_split",
}

_TERMINAL_SUCCESS_STATUSES = {
    "succeeded",
    "success",
    "pass",
    "passed",
    "done",
    "completed",
    "complete",
    "ok",
}
_TERMINAL_FAILURE_STATUSES = {
    "fail",
    "failed",
    "failure",
    "error",
    "errored",
    "cancelled",
    "canceled",
    "blocked",
    "rejected",
}
_SUCCESS_VERDICTS = {"pass", "passed", "success", "succeeded", "ok"}
_FAILURE_VERDICTS = {"fail", "failed", "failure", "error", "errored", "reject", "rejected"}


def _robustness_executor_workers() -> int:
    raw = str(os.environ.get("FORVEN_ROBUSTNESS_MAX_WORKERS", "5") or "").strip()
    try:
        parsed = int(raw)
    except Exception:
        parsed = 5
    return max(1, min(parsed, 8))


def _robustness_timeout_seconds() -> int:
    raw = str(os.environ.get("FORVEN_ROBUSTNESS_TIMEOUT_SECS", "600") or "").strip()
    try:
        parsed = int(raw)
    except Exception:
        parsed = 600
    return max(60, parsed)


_ROBUSTNESS_EXECUTOR = ThreadPoolExecutor(
    max_workers=_robustness_executor_workers(),
    thread_name_prefix="robust",
)

# Track how many system vs user jobs are currently running so we can
# reserve capacity for user-initiated work.
_robustness_system_running = 0
_robustness_user_running = 0
_robustness_lock = threading.Lock()
_ROBUSTNESS_USER_RESERVED_SLOTS = 2  # keep two free for user work where capacity permits
_late_workers: dict[threading.Thread, tuple[str, str]] = {}

# Hard ceiling for parallel reruns within a single robustness step (e.g.
# parameter jitter's ~30 backtests). The reruns are independent and DB-free and
# parallelise near-linearly (benchmarked 4.84x at 4 workers, 8.13x at 8) — BUT in
# production each backtest_strategy call runs in its OWN isolation subprocess
# (FORVEN_BACKTEST_PROCESS_ISOLATION defaults ON outside pytest), so N concurrent
# reruns = N child processes, each re-importing forven and holding its own candles.
#
# Parallel reruns were originally DEFAULT-OFF because the per-step bounds STACKED
# (jitter workers x _ROBUSTNESS_EXECUTOR jobs x gauntlet drain) with no global
# ceiling, and this host (documented memory-pressure-restart history) hit an
# OOM-style supervisor restart under the added concurrent-subprocess load. That
# PROCESS-WIDE budget now exists (strategies/concurrency.py): every isolated
# backtest queues on it, so reruns default ON bounded by that budget. Explicit
# `robustness_thresholds.param_jitter_workers` still wins (1 = serial), and this
# per-step ceiling still applies even when configured higher.
_ROBUSTNESS_RERUN_MAX_WORKERS = 4

# Parameter-jitter sweep sizing. A NON-VECTORIZABLE strategy runs the slow per-bar
# backtest path (~0.011 s/bar once process-isolation spawn + OHLCV pickle overhead is
# added), so the old flat 240s deadline truncated the 30-rerun sweep to ~10 reruns and
# then judged the required `param_jitter` verdict on that weak partial sample — a
# false-negative that silently blocked promotion ("missing required verdict tests:
# param_jitter"). We size the sweep to the per-backtest cost so the FULL sample
# COMPLETES (a complete smaller sample beats a truncated one), keeping a statistical
# floor. No verdict threshold is touched.
# Planning floor: never SIZE a sweep below this. The evidence floor, the fewest
# finished reruns a verdict may rest on, is gauntlet.legitimacy.PARAM_JITTER_MIN_RERUNS
# (10); the gap absorbs a deadline that trims a sized sweep.
_PARAM_JITTER_MIN_ITERATIONS = 15
_PARAM_JITTER_TARGET_SECONDS = 10 * 60  # wall-clock the full sweep should finish within
_PARAM_JITTER_DEADLINE_CEILING = 18 * 60  # hard cap so a genuinely stuck rerun can't wedge the step
# The graceful inner deadline ("verdict from completed reruns") MUST fire before
# the OUTER hard kill that bounds this call, leaving room for the final in-flight
# rerun + verdict computation + persistence. Otherwise the worker is hard-killed
# with NO verdict — and the submit path has no partial persistence, so the verdict
# is LOST and promotion blocks with "missing required verdict tests: param_jitter"
# (the exact false-negative this sizing was meant to remove). So the sizing target
# and the deadline are both capped at (outer_budget - est_rerun - margin). Outer
# budgets: the submit path's _robustness_timeout_seconds() (600s default), and for
# an inline sweep whatever is left of the caller's work budget (see
# _param_jitter_outer_budget_s).
_PARAM_JITTER_DEADLINE_MARGIN_S = 90.0
_PARAM_JITTER_INLINE_BUDGET_S = 300.0  # inline sweep with no work budget (the HTTP endpoint)


def _param_jitter_outer_budget_s() -> float:
    """Hard budget bounding an INLINE param-jitter sweep.

    The gauntlet runs this step in its background worker, which gives each step
    ``STEP_BUDGET_SECONDS`` through ``forven.work_budget``. Size the sweep to what
    is left of that. The fixed 300s is only for a caller with no work budget.
    Sizing every gauntlet sweep to 300s capped the graceful deadline near 108s and
    overrode the configured param_jitter_deadline_seconds: a slow strategy got one
    chunk of reruns, and S10869 reached paper on 4 of 15.
    """
    from forven.work_budget import remaining_time

    remaining = remaining_time(float("inf"))  # raises once the budget is spent
    return float(remaining) if np.isfinite(remaining) else _PARAM_JITTER_INLINE_BUDGET_S


def _param_jitter_deadline_cap_s(outer_budget_s: float, est_rerun_s: float) -> float:
    """Largest graceful param-jitter deadline that still finishes before an OUTER
    hard kill of ``outer_budget_s``. _run_backtests_chunked_parallel only STOPS a
    serial sweep AFTER a rerun crosses the deadline, so the actual run can overrun
    the deadline by ~one rerun (``est_rerun_s``); on top of that the verdict must be
    computed and persisted (``_PARAM_JITTER_DEADLINE_MARGIN_S``). Floored at 60s."""
    return max(
        60.0,
        float(outer_budget_s) - float(est_rerun_s) - _PARAM_JITTER_DEADLINE_MARGIN_S,
    )


def _estimate_rerun_seconds(strategy_type: object, n_bars: int) -> float:
    """Estimate wall-clock for ONE isolated rerun backtest — sizing only, never affects results.

    Non-vectorizable strategies use the per-bar slow path and are ~10x slower; the
    per-bar constant already folds in process-isolation spawn/pickle overhead.
    """
    try:
        from forven.strategies.backtest import _VECTORIZABLE_TYPES
    except Exception:
        _VECTORIZABLE_TYPES = frozenset()
    per_bar = 0.0012 if str(strategy_type or "") in _VECTORIZABLE_TYPES else 0.011
    try:
        bars = max(0, int(n_bars))
    except (TypeError, ValueError):
        bars = 0
    return max(2.0, bars * per_bar) + 6.0  # + a spawn-overhead floor


def _resolve_robustness_workers(configured: object, *, n_tasks: int) -> int:
    """Thread-pool width for fanning out one robustness step's independent reruns.

    Default: min(``_ROBUSTNESS_RERUN_MAX_WORKERS``, the process-wide subprocess
    budget) — each rerun's subprocess queues on that budget, so fanning out here
    can no longer stack unbounded with the other parallel levers (the memory
    pressure that used to keep this serial). Explicit
    ``robustness_thresholds.param_jitter_workers`` wins (1 = the serial fast-path,
    behaviourally identical to the old loop) but is still hard-capped at the
    per-step ceiling. Under pytest the default is serial for determinism. Never
    exceeds the task count, never below 1.
    """
    try:
        cfg = int(configured or 0)
    except (TypeError, ValueError):
        cfg = 0
    if cfg > 0:
        workers = cfg
    elif "PYTEST_CURRENT_TEST" in os.environ:
        workers = 1
    else:
        from forven.strategies.concurrency import backtest_subprocess_budget

        workers = min(_ROBUSTNESS_RERUN_MAX_WORKERS, backtest_subprocess_budget())
    workers = min(max(1, workers), _ROBUSTNESS_RERUN_MAX_WORKERS)  # hard ceiling, even for explicit config
    return max(1, min(workers, max(1, int(n_tasks))))


def _run_backtests_chunked_parallel(thunks: list, *, workers: int, deadline_s: float = 0.0):
    """Run independent, DB-free backtest thunks concurrently in chunks of
    ``workers``, preserving input order, stopping once an optional wall-clock
    deadline passes.

    Only new CHUNKS are gated by the deadline; the in-flight chunk always finishes,
    so overrun is bounded to one chunk — roughly a single backtest's wall time,
    since a chunk runs in parallel. This mirrors the legacy serial loop's
    "stop-early, verdict-from-completed" contract while collapsing wall-clock by
    ~``workers``x. Returns ``(results, deadline_hit)`` with one entry per LAUNCHED
    thunk (``len(results) <= len(thunks)`` when the deadline cut it short).

    Safety: callers wrap ``backtest_strategy`` with persist/sync disabled over a
    shared read-only candles frame — proven thread-safe (identical inputs yield
    identical metrics across workers, zero cross-talk). The pool only reorders
    *completion*; choosing WHICH inputs run is the caller's job (generate them
    serially first) and results come back in input order. A thunk that raises
    propagates (same as the old loop), aborting the step for the outer handler.
    """
    total = len(thunks)
    if total == 0:
        return [], False
    width = max(1, int(workers))
    results: list = []
    start = time.monotonic()
    if width <= 1:
        for fn in thunks:  # serial fast-path == legacy deadline semantics
            if deadline_s > 0 and results and (time.monotonic() - start) > deadline_s:
                return results, True
            results.append(fn())
        return results, False
    with ThreadPoolExecutor(max_workers=width, thread_name_prefix="robust-rerun") as ex:
        for base in range(0, total, width):
            if deadline_s > 0 and results and (time.monotonic() - start) > deadline_s:
                return results, True
            for fut in [ex.submit(fn) for fn in thunks[base : base + width]]:
                results.append(fut.result())
    return results, False


def _cleanup_orphaned_running_jobs() -> None:
    """Mark any robustness/optimization/backtest jobs stuck in 'running' as failed on startup.

    This handles the case where the server was restarted while background
    tasks were still executing — those threads are gone but the DB rows
    still say 'running'. Optimization (and backtest) placeholder rows are
    included so orphaned jobs don't linger as ghost "Active Processes".

    ONLY the main API process may run this, exactly once at startup (the
    api_core._on_startup hook). It used to fire at module import, and this
    module is imported by every spawn-context pool worker that pickles
    _monte_carlo_bootstrap_worker / the regime-split worker — so every such
    spawn swept the LIVE job table and marked genuinely-running jobs as
    "Server restarted while job was running" mid-flight (the UI then showed
    that error on every long run while the job actually completed fine).
    """
    try:
        import multiprocessing

        if multiprocessing.parent_process() is not None:
            return  # a pool/sandbox child must never sweep the live job table
    except Exception:
        pass
    try:
        from forven.db import get_db
        from forven.gauntlet.worker import owner_is_alive
        import json as _json

        with get_db() as conn:
            rows = conn.execute(
                "SELECT result_id, config_json, metrics_json FROM backtest_results "
                "WHERE result_type IN ('walk_forward','monte_carlo','param_jitter','cost_stress','regime_split','optimization','backtest','example','holdout') "
                "AND (config_json LIKE '%\"status\":%\"running\"%' "
                "OR (result_type IN ('backtest','example') AND config_json LIKE '%\"status\":%\"queued\"%'))",
            ).fetchall()
            for row in rows:
                try:
                    cfg = _json.loads(row["config_json"] or "{}")
                except (TypeError, ValueError):
                    continue  # a single malformed historical row must not strand the whole queue
                if not isinstance(cfg, dict):
                    continue
                manual_queue = cfg.get("status") == "queued" and cfg.get("background_submit")
                if (cfg.get("status") != "running" and not manual_queue) or owner_is_alive(cfg):
                    continue
                cfg["status"] = "failed"
                cfg["error"] = "Server restarted while job was running"
                cfg["completed_at"] = str(pd.Timestamp.now(tz="UTC").isoformat())
                changed = conn.execute(
                    """UPDATE backtest_results SET config_json = ?, metrics_json = ?
                       WHERE result_id = ? AND config_json IS ? AND metrics_json IS ?
                         AND NULLIF(TRIM(deleted_at), '') IS NULL
                         AND NOT EXISTS (SELECT 1 FROM backtest_result_trash t WHERE t.result_id=backtest_results.result_id)""",
                    (_json.dumps(cfg), _json.dumps({"error": cfg["error"]}), row["result_id"],
                     row["config_json"], row["metrics_json"]),
                )
                if changed.rowcount:
                    log.info("Cleaned up orphaned running job: %s", row["result_id"])
    except Exception as exc:
        log.debug("Orphaned job cleanup skipped: %s", exc)


def _model_to_dict(model: BaseModel) -> dict:
    if hasattr(model, "model_dump"):
        return model.model_dump()
    return model.dict()


def _parse_json_blob(value: object, default: object):
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str):
        return default
    text = value.strip()
    if not text:
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


def _coerce_float(value: object, default: float = 0.0) -> float:
    try:
        parsed = float(value)
    except Exception:
        return float(default)
    if not np.isfinite(parsed):
        return float(default)
    return float(parsed)


def _coerce_trade_rows(value: object) -> list[dict]:
    if not isinstance(value, list):
        return []
    return [row for row in value if isinstance(row, dict)]


def _coerce_trade_return_ratio(trade: dict) -> float | None:
    # The kernel's net portfolio return already reflects leverage, sizing,
    # fees and funding. Only the result viewer's return_pct is in points.
    key = next((k for k in ("pnl_pct_raw", "return_pct", "pnl_pct", "return") if trade.get(k) not in (None, "")), None)
    if key is None or isinstance(trade[key], bool):
        return None
    try:
        value = float(trade[key])
    except (TypeError, ValueError, OverflowError):
        return None
    if not np.isfinite(value):
        return None
    if key == "return_pct":
        value = value / 100.0
    return max(value, -0.999)


def _measured_trade_return(trade: dict, default_notional: float) -> float | None:
    """Use dollar PnL only for legacy records with no return field at all."""
    if trade.get("return_estimated"):
        return None
    if any(trade.get(k) not in (None, "") for k in ("pnl_pct_raw", "return_pct", "pnl_pct", "return")):
        return _coerce_trade_return_ratio(trade)
    raw = trade.get("pnl", trade.get("pnl_usd"))
    pnl = _coerce_float(raw, float("nan"))
    capital = _coerce_float(trade.get("equity_at_entry", default_notional), float("nan"))
    if isinstance(raw, bool) or not math.isfinite(pnl) or not capital > 0:
        return None
    return max(pnl / capital, -0.999)


def _finite_array(values: list[float]) -> np.ndarray:
    arr = np.asarray(values, dtype=float)
    return arr[np.isfinite(arr)]


def _make_histogram(arr: np.ndarray, n_bins: int = 30, decimals: int = 2) -> dict:
    finite = arr[np.isfinite(arr)]
    if finite.size == 0:
        return {"bins": [], "counts": []}
    bins = min(n_bins, max(1, finite.size))
    counts, bin_edges = np.histogram(finite, bins=bins)
    return {
        "bins": [round(float(b), decimals) for b in bin_edges[:-1]],
        "counts": [int(c) for c in counts],
    }


def _percentile_distribution(arr: np.ndarray, decimals: int = 2) -> dict:
    finite = arr[np.isfinite(arr)]
    if finite.size == 0:
        return {"p5": 0.0, "p25": 0.0, "p50": 0.0, "p75": 0.0, "p95": 0.0}
    return {
        "p5": round(float(np.percentile(finite, 5)), decimals),
        "p25": round(float(np.percentile(finite, 25)), decimals),
        "p50": round(float(np.percentile(finite, 50)), decimals),
        "p75": round(float(np.percentile(finite, 75)), decimals),
        "p95": round(float(np.percentile(finite, 95)), decimals),
    }


def _jitter_histogram(arr: np.ndarray, n_bins: int = 25) -> dict:
    finite = arr[np.isfinite(arr)]
    if finite.size == 0:
        return {"bins": [], "counts": []}
    counts, bin_edges = np.histogram(finite, bins=min(n_bins, max(1, finite.size)))
    return {
        "bins": [round(float(b), 3) for b in bin_edges[:-1]],
        "counts": [int(c) for c in counts],
    }


def _coerce_trade_timestamp(trade: dict) -> pd.Timestamp | None:
    raw_value = (
        trade.get("entry_time")
        or trade.get("opened_at")
        or trade.get("open_time")
        or trade.get("entry_ts")
    )
    if raw_value in (None, ""):
        return None
    ts = pd.to_datetime(raw_value, utc=True, errors="coerce")
    if pd.isna(ts):
        return None
    return ts


def _coerce_trade_pnl(trade: dict, default_notional: float = 10_000.0) -> float:
    raw_pnl = trade.get("pnl")
    if raw_pnl in (None, ""):
        raw_pnl = trade.get("pnl_usd")
    pnl = _coerce_float(raw_pnl, default=0.0)
    if pnl != 0.0:
        return pnl
    ret = _coerce_trade_return_ratio(trade)
    if ret is None:
        return 0.0
    return float(ret * default_notional)


def _coerce_result_status(config: dict, metrics: dict) -> str:
    raw = str(config.get("status") or metrics.get("status") or "pending").strip().lower()
    if raw in {"running", "queued", "pending", "succeeded", "failed", "cancelled"}:
        return raw
    if raw in {"done", "completed", "complete", "success"}:
        return "succeeded"
    if raw in {"error", "errored"}:
        return "failed"
    return "pending"


def _resolve_strategy_id_from_result(result_id: str) -> str | None:
    from forven.db import get_db

    with get_db() as conn:
        row = conn.execute(
            "SELECT strategy_id FROM backtest_results WHERE result_id = ?",
            (result_id,),
        ).fetchone()
    return str(row["strategy_id"]) if row else None


def _load_result_row(result_id: str):
    from forven.db import get_db

    with get_db() as conn:
        row = conn.execute(
            """
            SELECT result_id, strategy_id, result_type, symbol, timeframe,
                   start_date, end_date, metrics_json, config_json, created_at, deleted_at
            FROM backtest_results
            WHERE result_id = ?
            LIMIT 1
            """,
            (result_id,),
        ).fetchone()
    return row


def _load_strategy_row(strategy_id: str):
    from forven.db import get_db

    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM strategies WHERE id = ?",
            (strategy_id,),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Strategy not found")
    return row


def _extract_strategy_info(row) -> tuple[str, dict]:
    strategy_type: str = ""
    try:
        explicit = row["strategy_type"]
    except (IndexError, KeyError):
        explicit = None
    if explicit:
        strategy_type = str(explicit)
    else:
        # Single source of truth for the executable type: imported/dropzone rows
        # run under their namespaced runtime_type (the bare `type` has no source
        # in custom/ and resolves to the orphan guard).
        from forven.api_core import resolve_execution_strategy_type

        strategy_type = resolve_execution_strategy_type(row) or ""

    raw_params: str | dict = "{}"
    for col in ("params", "params_json", "definition_json"):
        try:
            value = row[col]
            if value:
                raw_params = value
                break
        except (IndexError, KeyError):
            continue

    params = _parse_json_blob(raw_params, {})
    return strategy_type, dict(params) if isinstance(params, dict) else {}


def _write_payload_artifact(result_id: str, job_id: str, payload: object) -> None:
    from forven.api_core import _ensure_result_data_dir, _safe_result_artifact_key

    target_dir = _ensure_result_data_dir()
    serialized = json.dumps(payload, separators=(",", ":"), default=str)
    for key in (result_id, job_id):
        safe_key = _safe_result_artifact_key(key)
        path = os.path.join(target_dir, f"{safe_key}_payload.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(serialized)


def _load_payload_artifact(result_id: str, config: dict, result_type: str):
    from forven.api_core import _load_result_json_artifact

    payload, _path = _load_result_json_artifact(result_id, config, result_type, "payload")
    return payload


def _persist_placeholder_result(
    *,
    result_id: str,
    strategy_id: str,
    result_type: str,
    symbol: str,
    timeframe: str,
    start_date: str | None,
    end_date: str | None,
    config: dict,
) -> None:
    from forven.api_core import _persist_backtest_result_row

    _persist_backtest_result_row(
        result_id=result_id,
        strategy_id=strategy_id,
        result_type=result_type,
        symbol=symbol,
        timeframe=timeframe,
        start_date=start_date,
        end_date=end_date,
        metrics={"status": "running"},
        config=config,
    )


def _update_result_row(
    *,
    result_id: str,
    job_id: str,
    status: str,
    metrics: dict | None,
    config_updates: dict | None,
) -> bool:
    """Finish an owned, visible running job once, before exposing any side effects."""
    from forven.db import get_db_immediate
    from forven.gauntlet.worker import attempt_is_current

    # Large result serialization belongs outside the writer lock.
    metrics_json = json.dumps({**(metrics or {}), "status": status}, separators=(",", ":"), default=str)
    with get_db_immediate() as conn:
        row = conn.execute(
            """SELECT b.strategy_id, b.config_json, b.metrics_json, b.start_date, b.end_date, b.result_type, s.params
               FROM backtest_results b JOIN strategies s ON s.id=b.strategy_id
               WHERE b.result_id=? AND NULLIF(TRIM(b.deleted_at), '') IS NULL
                 AND NOT EXISTS (SELECT 1 FROM backtest_result_trash t WHERE t.result_id=b.result_id)""",
            (result_id,),
        ).fetchone()
        if not row:
            return False
        config = _parse_json_blob(row["config_json"], {})
        if (not isinstance(config, dict) or config.get("status") != "running" or config.get("job_id") != job_id
                or _parse_json_blob(row["metrics_json"], {}) != {"status": "running"}):
            return False

        reason = None
        if status == "succeeded":
            claim = config.get("gauntlet_attempt")
            if claim and not attempt_is_current(conn, claim, row["strategy_id"]):
                reason = "Gauntlet validation was cancelled or superseded. Review the current workflow."
            elif config.get("params_hash") != _validation_params_hash(row["params"], row["result_type"]):
                reason = "Strategy parameters changed during validation. Re-run validation for the current strategy."
            elif row["result_type"] == "walk_forward" and config.get("baseline_result_id"):
                execution = (metrics or {}).get("execution_contract")
                measured = execution.get("execution_identity") if isinstance(execution, dict) else None
                captured = config.get("execution_identity")
                if not measured or (captured and captured != measured):
                    reason = "Strategy source changed during walk-forward validation."
                else:
                    # A cold registry can have no identity at submission.
                    # The worker checked the loaded source against the confirmation.
                    config["execution_identity"] = measured

        config.update(config_updates or {})
        config["status"] = status
        if reason:
            if row["result_type"] == "holdout":
                config["holdout_spent"] = True
            config.update(status="failed", error=reason)
            metrics_json = json.dumps({"status": "failed", "error": reason})
        conn.execute(
            """UPDATE backtest_results SET metrics_json=?, config_json=?, start_date=?, end_date=?
               WHERE result_id=?""",
            (
                metrics_json,
                json.dumps(config, separators=(",", ":"), default=str),
                str(config.get("start_date") or row["start_date"] or "").strip() or None,
                str(config.get("end_date") or row["end_date"] or "").strip() or None,
                result_id,
            ),
        )
    return reason is None


def _make_job_id(result_type: str) -> str:
    return f"rob_{result_type}_{uuid4().hex[:12]}"


def _make_result_id(result_type: str) -> str:
    return f"rob_{result_type}_{uuid4().hex[:12]}"


def _compact_result_for_storage(result_type: str, result: dict) -> dict:
    compact = dict(result or {})
    if result_type == "monte_carlo":
        compact.pop("equity_paths", None)
    if result_type == "param_jitter":
        compact.pop("iterations", None)
        compact.pop("sharpe_values", None)
    return compact


def _result_context_from_detail(result_id: str) -> dict:
    from forven.api_core import get_backtest_result
    from forven.engine_provenance import artifact_engine_version
    from forven.transition_evidence import is_nonresult_validation_row

    detail = get_backtest_result(result_id, remote_skip=True)
    if not isinstance(detail, dict):
        raise HTTPException(404, "Backtest result not found")

    config = detail.get("config") if isinstance(detail.get("config"), dict) else {}
    metrics = detail.get("metrics") if isinstance(detail.get("metrics"), dict) else {}
    if (
        str(detail.get("result_type") or "backtest").strip().lower() != "backtest"
        or config.get("offline_example") or config.get("what_if")
        or is_nonresult_validation_row(metrics, config)
        or is_nonresult_validation_row(detail, {})
    ):
        raise HTTPException(409, "Select a completed strategy baseline backtest for robustness analysis.")
    contract = config.get("execution_contract")
    contract = contract if isinstance(contract, dict) else {}

    def _cost_bps(key: str) -> float | None:
        # The submission only stores explicit overrides. The execution contract
        # records the costs actually charged, including defaults at the time.
        raw = contract.get(key, config.get(key))
        if raw is None and key not in contract:
            return None
        cost = _coerce_float(raw, float("nan"))
        if isinstance(raw, bool) or not math.isfinite(cost) or cost < 0:
            raise HTTPException(409, f"Baseline has invalid {key}. Check its execution settings.")
        return cost

    trades = _coerce_trade_rows(detail.get("trades"))
    start_date = str(detail.get("start") or config.get("start") or "").strip() or None
    end_date = str(detail.get("end") or config.get("end") or "").strip() or None

    if not start_date and trades:
        timestamps = [ts for ts in (_coerce_trade_timestamp(trade) for trade in trades) if ts is not None]
        if timestamps:
            start_date = min(timestamps).isoformat()
    if not end_date and trades:
        exit_times = [
            pd.to_datetime(
                trade.get("exit_time")
                or trade.get("closed_at")
                or trade.get("close_time")
                or trade.get("entry_time"),
                utc=True,
                errors="coerce",
            )
            for trade in trades
            if isinstance(trade, dict)
        ]
        exit_times = [ts for ts in exit_times if not pd.isna(ts)]
        if exit_times:
            end_date = max(exit_times).isoformat()

    strategy_id = str(detail.get("strategy_id") or config.get("strategy_id") or "").strip()
    if not strategy_id:
        strategy_id = str(_resolve_strategy_id_from_result(result_id) or "").strip()

    symbol = str(detail.get("symbol") or config.get("symbol") or config.get("asset") or "").strip()
    timeframe = str(detail.get("timeframe") or config.get("timeframe") or "1h").strip() or "1h"
    primary_metrics = _extract_primary_backtest_metrics(detail)
    raw_count = primary_metrics.get("total_trades", primary_metrics.get("trades", 0))
    trade_count = _coerce_float(raw_count, float("nan"))
    if isinstance(raw_count, bool) or not trade_count.is_integer() or trade_count < 0:
        raise HTTPException(409, "Baseline has an invalid trade count.")

    return {
        "detail": detail,
        "config": config,
        "metrics": metrics,
        "trades": trades,
        "trade_count": int(trade_count),
        "strategy_id": strategy_id,
        "symbol": symbol,
        "timeframe": timeframe,
        "start_date": start_date,
        "end_date": end_date,
        "fee_bps": _cost_bps("fee_bps"),
        "slippage_bps": _cost_bps("slippage_bps"),
        "contract": contract,
        "data_venue": config.get("data_venue"),
        "as_of": config.get("as_of"),
        # Engine 13 started storing the first scored bar. Older baselines
        # store the first loaded bar, with the indicator history included.
        "scored_start": (artifact_engine_version(config) or 0) >= 13,
        "params": config.get("params") if isinstance(config.get("params"), dict) else {},
        "definition_json": config.get("definition_json") if isinstance(config.get("definition_json"), dict) else None,
        # A whole-window baseline (the gauntlet's holdout confirmation) is
        # rerun the same way so its reruns score the bars it scored.
        "whole_window": bool(config.get("whole_window")),
    }


def _rerun_options(
    context: dict,
    body: ParamJitterBody | CostStressBody | WalkForwardBody,
    strategy_type: str,
    params: dict,
) -> dict:
    """Keep the replay on the selected baseline's market, parameters and execution."""
    from forven.api_core import get_settings
    from forven.strategies.execution_contract import parameter_identity
    from forven.symbols import normalize_symbol

    if context["strategy_id"] != body.strategy_id:
        raise HTTPException(409, "The selected baseline belongs to a different strategy.")
    if isinstance(body, (CostStressBody, WalkForwardBody)) and (
        normalize_symbol(body.symbol).symbol != normalize_symbol(context["symbol"]).symbol
        or body.timeframe != context["timeframe"]
    ):
        study = "cost-stress" if isinstance(body, CostStressBody) else "walk-forward"
        raise HTTPException(409, f"The {study} market or timeframe differs from the selected baseline.")

    config = context["config"]
    contract = context["contract"]
    # The engine reads this switch directly from settings, so a replay
    # cannot reconstruct an earlier funding policy by supplying kwargs.
    if "include_funding" in contract and (
        contract["include_funding"] is not bool(get_settings().get("backtest_include_funding", True))
    ):
        raise HTTPException(409, "Funding settings have changed since the selected baseline.")
    baseline_params = contract.get("params", config.get("params"))
    if baseline_params is not None and (
        not isinstance(baseline_params, dict)
        or parameter_identity(strategy_type, baseline_params) != parameter_identity(strategy_type, params)
    ):
        # The result is stamped with the current strategy's parameter hash.
        # A different baseline cannot supply evidence for that configuration.
        raise HTTPException(409, "Strategy parameters have changed since the selected baseline.")
    as_of = context["as_of"]
    if as_of and body.as_of and as_of != body.as_of and (
        pd.to_datetime(as_of, utc=True, errors="coerce") != pd.to_datetime(body.as_of, utc=True, errors="coerce")
    ):
        raise HTTPException(409, "The requested data snapshot differs from the selected baseline.")
    options = {
        "as_of": as_of or body.as_of,
        "data_venue": context["data_venue"],
        "regime_gate": contract.get("regime_gate", False),
    }
    for key in ("leverage", "initial_capital", "trade_mode", "execution_controls"):
        value = contract.get(key, config.get(key))
        if value is not None:
            options[key] = value
    return options


def _extract_primary_backtest_metrics(run: dict) -> dict:
    metrics = run.get("metrics") if isinstance(run.get("metrics"), dict) else {}
    target = metrics.get("out_of_sample") if isinstance(metrics.get("out_of_sample"), dict) else metrics
    if isinstance(target, dict) and isinstance(target.get("metrics"), dict):
        target = target.get("metrics")
    return dict(target) if isinstance(target, dict) else {}


def _snapshot_from_metrics(metrics_blob: dict) -> dict:
    raw = metrics_blob.get("sharpe", metrics_blob.get("sharpe_ratio"))
    sharpe = _coerce_float(raw, float("nan"))
    if isinstance(raw, bool) or not math.isfinite(sharpe):
        raise HTTPException(500, "Cost-stress rerun did not report a finite Sharpe.")
    count = metrics_blob.get("total_trades", metrics_blob.get("trades"))
    trades = _coerce_float(count, float("nan"))
    if isinstance(count, bool) or not trades.is_integer() or trades < 0:
        raise HTTPException(500, "Cost-stress rerun did not report a valid trade count.")
    return {
        "sharpe": sharpe,
        "total_return": round(_coerce_float(metrics_blob.get("total_return_pct", metrics_blob.get("total_return"))), 5),
        "max_drawdown": round(_coerce_float(metrics_blob.get("max_drawdown_pct", metrics_blob.get("max_drawdown"))), 5),
        "total_trades": int(trades),
        "win_rate": round(_coerce_float(metrics_blob.get("win_rate", metrics_blob.get("win_rate_pct"))), 5),
        "profit_factor": round(_coerce_float(metrics_blob.get("profit_factor")), 5),
    }


def _raise_zero_trade_prerequisite(label: str) -> None:
    raise HTTPException(
        400,
        f"{label} produced zero trades in the selected window. Robustness tests require a trade-producing strategy/window before they can run.",
    )


# DEFAULT upper bound on bars loaded for a robustness RERUN, used only when a caller
# passes no max_bars. param_jitter overrides it with its own configurable cap
# (robustness_thresholds.param_jitter_max_bars); cost_stress replays the baseline's
# window whole and caps only a requested window or a rerun with no window (see
# _run_cost_stress_analysis). ~1 year of hourly data: large enough to capture trades
# for low-frequency 1h/4h strategies (the old fixed 720-bar ~30-day window
# false-failed strategies that don't trade in the most recent month), and below the
# non-vectorized matrix cap (10k).
_RERUN_MAX_BARS = 8760

# Ceiling for a rerun over a window a caller asked for: the same bound a dated
# backtest's bar estimate has (api_core._estimate_backtest_bars).
_REQUESTED_WINDOW_MAX_BARS = 100_000


def _load_rerun_candles(
    symbol: str,
    timeframe: str,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    max_bars: int | None = _RERUN_MAX_BARS,
    as_of: str | None = None,
    warmup_bars: int = 210,
    data_venue: str | None = None,
) -> pd.DataFrame:
    """Load candles for a robustness rerun over the strategy's ACTUAL window.

    Prefers the baseline backtest's (or an explicitly requested) date range so the
    rerun trades like the baseline did, instead of a fixed recent slice that can
    legitimately contain zero trades. Caps at ``max_bars`` (keeping the most
    recent bars) so sub-hourly windows can't blow up compute. Only undated
    requests can use recent bars. An unavailable dated window stays empty.
    """
    from forven.strategies.backtest import load_backtest_candles

    candles = None
    if start_date or end_date:
        candles = load_backtest_candles(
            asset=symbol,
            timeframe=timeframe,
            start_date=start_date,
            end_date=end_date,
            as_of=as_of,
            warmup_bars=warmup_bars,
            data_venue=data_venue,
            **({"bars": max_bars} if max_bars and not (start_date and end_date) else {}),
        )
        if candles is not None and not candles.empty and max_bars is not None and len(candles) > max_bars:
            candles = candles.tail(max_bars)
    elif max_bars is not None:
        candles = load_backtest_candles(
            asset=symbol,
            timeframe=timeframe,
            bars=max_bars,
            as_of=as_of,
            data_venue=data_venue,
        )
    return candles if candles is not None else pd.DataFrame()


def _raise_missing_trade_artifacts(test_label: str) -> None:
    raise HTTPException(
        400,
        (
            f"{test_label} needs trade-level artifacts on the selected baseline backtest, "
            "but this result only has summary metrics. Run a fresh baseline backtest for "
            "this strategy/window so trade rows are persisted, then rerun the robustness test."
        ),
    )


def _baseline_trade_rows(context: dict, test_label: str) -> list[dict]:
    count = int(context.get("trade_count") or 0)
    if count <= 0:
        _raise_zero_trade_prerequisite("Baseline backtest")
    trades = context["trades"]
    if not trades:
        _raise_missing_trade_artifacts(test_label)
    if len(trades) != count:
        raise HTTPException(
            400, f"{test_label} found {len(trades)} trade rows for {count} baseline trades. "
            "The complete trade record is required.",
        )
    return trades


def _jitter_pass_rate(sharpes_arr, original_sharpe: float, allowed_degradation: float) -> float:
    """Fraction of parameter-jitter reruns that count as robust.

    Positive baseline: a run passes only if it retains at least
    ``(1 - allowed_degradation)`` of the baseline Sharpe (a strategy whose edge
    collapses under perturbation is fragile even if still > 0).

    Non-positive baseline: there is no edge level to degrade from, so the OLD code
    granted the EASIER bar ("any run > 0 counts") — meaning the weakest baselines
    passed most readily (inverted incentive). Now require the perturbed cloud to be
    robustly positive (median > 0) before granting any credit; a coin-flip spread of
    Sharpes around zero scores 0.
    """
    if original_sharpe > 0:
        floor = max(0.0, float(original_sharpe) * (1.0 - float(allowed_degradation)))
        return float(np.mean(sharpes_arr >= floor))
    if float(np.median(sharpes_arr)) > 0:
        return float(np.mean(sharpes_arr > 0))
    return 0.0


_PAPER_RECHECK = ContextVar("paper_recheck_dimensions", default=False)


@contextmanager
def replay_search_dimensions() -> Iterator[None]:
    """Limit recorded-grid handling to the offline paper recheck process."""
    token = _PAPER_RECHECK.set(True)
    try:
        yield
    finally:
        _PAPER_RECHECK.reset(token)


def _jitter_keys(params: dict, contract: dict) -> list[str]:
    """Perturb the numeric search dimensions recorded by the baseline.

    Some imported strategies also persist fixed implementation constants
    (e.g. an ATR window with a fixed minimum sample count). Never infer a
    narrower search from an edited, empty or partial description. An invalid
    declaration cannot turn an otherwise measurable test into N/A.
    """
    numeric = [k for k, v in params.items() if type(v) in (int, float)]
    if not _PAPER_RECHECK.get():
        return numeric
    original = contract.get("params")
    space = params.get("_parameter_space")
    if (not isinstance(original, dict) or not isinstance(space, dict) or not space
            or original.get("_parameter_space") != space
            or any(key not in original or original[key] != params[key] for key in numeric)):
        return numeric
    keys = []
    for key, spec in space.items():
        if key not in params or not isinstance(spec, dict):
            return numeric
        values = spec.get("values")
        if not isinstance(values, list) or not values or params[key] not in values:
            return numeric
        if key in numeric:
            if not all(type(v) in (int, float) and math.isfinite(v) for v in values):
                return numeric
            if len(set(values)) >= 2:
                keys.append(key)
    return sorted(keys) if keys and any(params[k] != 0 for k in keys) else numeric


def _jitter_param_value(value: object, factor: float) -> object:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    jittered = float(value) * float(factor)
    if isinstance(value, int) and not isinstance(value, bool):
        if value == 0:
            # 0 * factor is 0, as for a float 0.0. An int zero is often a flag or
            # an "off" switch; stepping it to 1 would test a different strategy.
            return 0
        rounded = int(round(jittered))
        if rounded == value and factor != 1.0:
            # A small integer param (e.g. <= 4) rounds back to itself under a ±10%
            # jitter, making the rerun byte-identical to the baseline and trivially
            # "stable" — which inflates the jitter pass-rate. Force at least a ±1 step in
            # the draw's direction so the perturbation actually bites.
            grow = factor > 1.0
            rounded = value + (1 if grow else -1) if value > 0 else value - (1 if grow else -1)
        # Keep the sign: a negative int (an offset, a short-side threshold) used to
        # be clamped to 0 on every draw.
        return max(1, rounded) if value > 0 else min(-1, rounded)
    return float(jittered)


def _prepare_walk_forward_context(body: WalkForwardBody) -> dict:
    return {
        "strategy_id": body.strategy_id,
        "symbol": body.symbol,
        "timeframe": body.timeframe,
        "start_date": body.start_date,
        "end_date": body.end_date,
        "baseline_result_id": body.baseline_result_id,
    }


def _prepare_monte_carlo_context(body: MonteCarloBody) -> dict:
    context = _result_context_from_detail(body.result_id)
    if not context["strategy_id"]:
        raise HTTPException(400, "Baseline backtest result is missing strategy ownership")
    return {
        "strategy_id": context["strategy_id"],
        "symbol": context["symbol"],
        "timeframe": context["timeframe"],
        "start_date": context["start_date"],
        "end_date": context["end_date"],
        "baseline_result_id": body.result_id,
    }


def _prepare_param_jitter_context(body: ParamJitterBody) -> dict:
    context = _result_context_from_detail(body.result_id)
    return {
        "strategy_id": body.strategy_id,
        "symbol": context["symbol"],
        "timeframe": context["timeframe"],
        "start_date": context["start_date"],
        "end_date": context["end_date"],
        "baseline_result_id": body.result_id,
    }


def _prepare_cost_stress_context(body: CostStressBody) -> dict:
    return {
        "strategy_id": body.strategy_id,
        "symbol": body.symbol,
        "timeframe": body.timeframe,
        "start_date": body.start_date,
        "end_date": body.end_date,
        "baseline_result_id": body.baseline_result_id,
    }


def _prepare_regime_split_context(body: RegimeSplitBody) -> dict:
    context = _result_context_from_detail(body.result_id)
    if not context["strategy_id"]:
        raise HTTPException(400, "Baseline backtest result is missing strategy ownership")
    return {
        "strategy_id": context["strategy_id"],
        "symbol": context["symbol"],
        "timeframe": context["timeframe"],
        "start_date": context["start_date"],
        "end_date": context["end_date"],
        "baseline_result_id": body.result_id,
    }


def _run_walk_forward_analysis(body: WalkForwardBody) -> dict:
    from forven.policy import load_pipeline_config
    from forven.strategies.backtest import walk_forward
    from forven.strategies.registry import discover
    from forven.transition_evidence import walk_forward_matches_confirmation

    discover()
    row = _load_strategy_row(body.strategy_id)
    strategy_type, params = _extract_strategy_info(row)
    options = {"as_of": body.as_of}
    symbol = body.symbol
    if body.baseline_result_id:
        from forven.data_provenance import is_stale_data_artifact
        from forven.db import get_db
        from forven.strategies.execution_contract import contract_error
        from forven.transition_evidence import walk_forward_plan

        context = _result_context_from_detail(body.baseline_result_id)
        options = _rerun_options(context, body, strategy_type, params)
        contract = context["contract"]
        if error := contract_error(dict(row), contract):
            raise HTTPException(409, error)
        if is_stale_data_artifact(context["config"], context["symbol"], context["timeframe"]):
            raise HTTPException(409, "Market data semantics have changed since the confirmation.")
        if options.pop("data_venue") not in (None, "", "canonical") or options.pop("regime_gate"):
            raise HTTPException(409, "The walk-forward cannot reproduce this venue or regime gate.")
        # A first/last trade timestamp is not the edge of a scored candle window.
        context.update(result_id=context["detail"].get("result_id"), start_date=context["detail"].get("start"),
                       end_date=context["detail"].get("end"))
        request = body.model_dump(mode="json")
        with get_db() as conn:
            plan = walk_forward_plan(conn, body.strategy_id, body.baseline_result_id)
        if not walk_forward_matches_confirmation(context, context["config"], request, plan=plan):
            raise HTTPException(409, "Walk-forward requires the confirmation's full dated holdout and data snapshot.")
        symbol = contract["asset"]
        walk_forward_params = dict(contract["params"])
        options.update(
            timeframe=body.timeframe, fee_bps=context["fee_bps"], slippage_bps=context["slippage_bps"],
            confirmation_contract=contract,
        )
    else:
        walk_forward_params = {**params, "timeframe": body.timeframe}
    result = walk_forward(
        strategy_id=body.strategy_id,
        asset=symbol,
        strategy_type=strategy_type,
        params=walk_forward_params,
        n_splits=body.n_splits,
        in_sample_pct=body.train_ratio,
        start_date=body.start_date,
        end_date=body.end_date,
        oos_start=body.oos_start,
        **options,
    )
    if not isinstance(result, dict):
        raise HTTPException(500, "Walk-forward analysis returned an invalid payload")
    error_detail = str(result.get("error") or "").strip()
    if error_detail:
        raise HTTPException(409 if result.get("confirmation_mismatch") else 400, error_detail)
    if body.baseline_result_id and not walk_forward_matches_confirmation(context, context["config"], request, result):
        raise HTTPException(409, "Measured walk-forward dates or execution differ from the confirmation.")
    aggregate_oos = result.get("aggregate_oos") if isinstance(result.get("aggregate_oos"), dict) else {}
    aggregate_trade_count = int(
        _coerce_float(aggregate_oos.get("total_trades", aggregate_oos.get("trades")), 0.0) or 0
    )
    if aggregate_trade_count <= 0:
        _raise_zero_trade_prerequisite("Walk-forward analysis")
    result.setdefault("method", "walk_forward_rerun")

    # Compute and gate IS→OOS degradation against the policy threshold.
    # Degradation = 1 - (avg_oos_sharpe / avg_is_sharpe) when IS>0;
    # positive values indicate OOS performance worse than IS (overfitting signature).
    gauntlet_cfg = load_pipeline_config().get("gauntlet", {})
    max_degradation = float(gauntlet_cfg.get("wfa_max_degradation", 0.35))
    min_oos_sharpe = float(gauntlet_cfg.get("wfa_min_oos_sharpe", 0.3))
    min_folds = int(gauntlet_cfg.get("wfa_min_folds", 2))

    splits = result.get("splits") if isinstance(result.get("splits"), list) else []
    is_sharpes: list[float] = []
    oos_sharpes: list[float] = []
    for split in splits:
        if not isinstance(split, dict):
            continue
        is_block = split.get("in_sample") if isinstance(split.get("in_sample"), dict) else {}
        oos_block = split.get("out_of_sample") if isinstance(split.get("out_of_sample"), dict) else {}
        is_sh = _coerce_float(is_block.get("sharpe"), 0.0) if is_block else 0.0
        oos_sh = _coerce_float(oos_block.get("sharpe"), 0.0) if oos_block else 0.0
        if np.isfinite(is_sh):
            is_sharpes.append(float(is_sh))
        if np.isfinite(oos_sh):
            oos_sharpes.append(float(oos_sh))

    avg_is = float(np.mean(is_sharpes)) if is_sharpes else float(
        _coerce_float(result.get("avg_is_sharpe"), 0.0)
    )
    avg_oos = float(np.mean(oos_sharpes)) if oos_sharpes else float(
        _coerce_float(result.get("avg_oos_sharpe"), 0.0)
    )
    non_positive_is = avg_is <= 0
    if avg_is > 0:
        degradation = 1.0 - (avg_oos / avg_is)
    else:
        # Non-positive in-sample Sharpe: the IS->OOS ratio is meaningless and a lucky
        # positive OOS slice must not earn a free PASS (the old code set degradation=0.0
        # when avg_oos>0). Treat as full degradation; an explicit failure reason is added
        # below so the verdict reflects "inconclusive", not "robust".
        degradation = 1.0
    result["avg_is_sharpe"] = round(avg_is, 5)
    result["avg_oos_sharpe"] = round(avg_oos, 5)
    result["degradation"] = round(float(degradation), 5)

    fold_count = len(splits)
    failures: list[str] = []
    if non_positive_is:
        failures.append(
            f"in-sample Sharpe non-positive (avg_is={avg_is:.2f}); walk-forward inconclusive"
        )
    if fold_count < min_folds:
        failures.append(f"folds {fold_count} < {min_folds} required")
    if degradation > max_degradation:
        failures.append(
            f"IS→OOS degradation {degradation:.2%} > {max_degradation:.0%} policy cap"
        )
    if avg_oos < min_oos_sharpe:
        failures.append(
            f"avg OOS Sharpe {avg_oos:.2f} < {min_oos_sharpe:.2f} floor"
        )

    result["verdict"] = "FAIL" if failures else "PASS"
    # walk_forward() sets `robust` from its own looser rule; keep it in lockstep with
    # the policy verdict so a persisted payload can't carry robust:true + verdict:FAIL.
    result["robust"] = not failures
    # Baseline hurdle: stamp its classification on the payload for the UI and the
    # gates. Deliberately NOT part of the WFA verdict — a FAIL here would drain the
    # workflow to failed_gate (auto-archive) on a statistic whose standard error is
    # large; the policy gates decide per stage what a failed hurdle blocks.
    if isinstance(result.get("baseline_hurdle"), dict):
        from forven.baseline_hurdle import evaluate_baseline_hurdle

        result["baseline_hurdle"] = evaluate_baseline_hurdle(result["baseline_hurdle"], gauntlet_cfg)
    result["verdict_reasons"] = failures
    result["verdict_thresholds"] = {
        "max_degradation": max_degradation,
        "min_oos_sharpe": min_oos_sharpe,
        "min_folds": min_folds,
    }
    return result


def _monte_carlo_bootstrap_worker(
    returns: list[float],
    *,
    original_sharpe: float,
    original_return: float,
    n_simulations: int,
    initial_capital: float,
    mc_profitable_min: float,
    max_dd_p95_limit_pct: float,
) -> dict:
    """Pure numpy bootstrap of realized trade returns — the Monte Carlo compute core.

    This is the GIL-bound hotspot of the MC step: ``n_simulations`` (default 1000)
    seeded resamples over the realized trade returns, each doing cumprod / drawdown /
    percentile numpy work. It touches NO database, lake, or global state, and all of
    its inputs are plain floats/lists, so it is offloaded to an isolated subprocess by
    ``_run_monte_carlo_analysis`` (mirroring the isolated backtest workers). It is a
    MODULE-LEVEL function precisely so spawn-based ProcessPoolExecutor can pickle it on
    Windows. The RNG is seeded (42) inside the function, so the result is bit-identical
    whether it runs in-thread or in a child process.
    """
    rng = np.random.default_rng(42)
    returns_arr = _finite_array(returns)
    n_trades = len(returns)
    if not n_trades or returns_arr.size != n_trades:
        raise ValueError("Monte Carlo needs finite returns for all baseline trades")
    n_simulations = int(n_simulations)
    initial_capital = float(initial_capital)
    if n_simulations <= 0 or not math.isfinite(initial_capital) or initial_capital <= 0:
        raise ValueError("Monte Carlo needs a positive simulation count and starting capital")
    final_returns: list[float] = []
    max_drawdowns: list[float] = []
    sharpes: list[float] = []
    equity_paths: list[list[float]] = []
    max_paths = 50

    for sim_idx in range(n_simulations):
        sampled = rng.choice(returns_arr, size=n_trades, replace=True)
        equity_factors = np.cumprod(1.0 + sampled)
        equity = equity_factors * initial_capital
        final_return_pct = ((equity[-1] - initial_capital) / initial_capital) * 100.0
        final_returns.append(float(final_return_pct))

        # Include the pre-trade starting balance in the peak path. Otherwise a loss
        # on the first sampled trade becomes the initial peak and its drawdown vanishes.
        equity_with_initial = np.concatenate(([initial_capital], equity))
        peak = np.maximum.accumulate(equity_with_initial)
        drawdown_pct = np.where(
            peak > 0,
            (peak - equity_with_initial) / peak * 100.0,
            0.0,
        )
        max_drawdowns.append(float(np.nanmax(drawdown_pct)) if drawdown_pct.size else 0.0)

        # A tolerance, not > 0: the std of identical returns comes out as rounding
        # noise (~1e-18), which made a ~1e15 "Sharpe" and crashed the histogram.
        if len(sampled) > 1 and np.std(sampled) > 1e-12:
            # Per-TRADE Sharpe of the bootstrapped path. (Was * sqrt(252), which
            # annualizes as if these were daily returns — they are per-trade returns at
            # an arbitrary frequency, so the 252 factor was a meaningless scale. This is
            # a diagnostic only; the MC verdict uses prob_profitable + the drawdown cap.)
            sharpes.append(float(np.mean(sampled) / np.std(sampled)))
        else:
            sharpes.append(0.0)

        if n_simulations <= max_paths or sim_idx % max(1, n_simulations // max_paths) == 0:
            if len(equity_paths) < max_paths:
                equity_paths.append([initial_capital] + equity.tolist())

    final_returns_arr = _finite_array(final_returns)
    max_drawdowns_arr = _finite_array(max_drawdowns)
    if final_returns_arr.size != n_simulations or max_drawdowns_arr.size != n_simulations:
        raise ValueError("Monte Carlo could not measure every simulated path")
    sharpes_arr = _finite_array(sharpes)
    percentile_rank = (
        float(np.mean(final_returns_arr <= original_return) * 100.0)
        if final_returns_arr.size
        else 0.0
    )
    max_dd_percentiles = _percentile_distribution(max_drawdowns_arr)
    # Rounded distribution summaries are for charts. A drawdown of 40.004%
    # must still breach a 40% cap even when both display as 40.00%.
    profitable_ratio = float(np.mean(final_returns_arr > 0))
    prob_profitable = profitable_ratio * 100.0
    max_dd_p95 = float(np.percentile(max_drawdowns_arr, 95))
    verdict_reasons: list[str] = []
    if prob_profitable < mc_profitable_min:
        verdict_reasons.append(
            f"probability profitable {prob_profitable:.1f}% below {mc_profitable_min:.1f}% threshold"
        )
    if max_dd_p95 > max_dd_p95_limit_pct:
        verdict_reasons.append(
            f"95th percentile drawdown {max_dd_p95:.1f}% exceeds {max_dd_p95_limit_pct:.1f}% limit"
        )

    return {
        "method": "trade_bootstrap",
        # Interpretation guard (issue #19): this test bootstraps the trades the
        # baseline ALREADY produced, so a PASS certifies sequencing/tail-risk
        # stability of that trade set — it is not evidence the edge is real.
        "scope_note": (
            "Bootstrap of realized trade returns: tests stability of the trade "
            "sequence and bounds tail risk. It does not test whether the "
            "underlying edge is real — walk-forward and regime-split do that."
        ),
        "original_sharpe": round(original_sharpe, 3),
        "original_return": round(original_return, 2),
        "n_simulations": int(n_simulations),
        "n_trades": n_trades,
        "percentile_rank": round(percentile_rank, 1),
        "percentile_score": profitable_ratio,
        "return_distribution": _percentile_distribution(final_returns_arr),
        "drawdown_distribution": max_dd_percentiles,
        "sharpe_distribution": _percentile_distribution(sharpes_arr),
        "prob_profitable": prob_profitable,
        "prob_loss_gt_10": round(float(np.mean(final_returns_arr < -10) * 100.0), 1) if final_returns_arr.size else 0.0,
        "verdict": "FAIL" if verdict_reasons else "PASS",
        "verdict_reasons": verdict_reasons,
        "verdict_threshold": round(mc_profitable_min, 1),
        "verdict_thresholds": {
            "min_prob_profitable": round(mc_profitable_min, 1),
            "max_dd_p95": round(max_dd_p95_limit_pct, 1),
        },
        "equity_paths": equity_paths,
        "return_histogram": _make_histogram(final_returns_arr),
        "drawdown_histogram": _make_histogram(max_drawdowns_arr),
        "sharpe_histogram": _make_histogram(sharpes_arr),
        "max_dd_p95_ratio": max_dd_p95 / 100.0,
    }


# Wall-clock ceiling for the offloaded Monte Carlo bootstrap subprocess. The compute
# is bounded by n_simulations (default 1000) x n_trades numpy ops — seconds in
# practice — so this is a leak/hang backstop, not a normal-path limit.
_MONTE_CARLO_ISOLATION_TIMEOUT = 300


def _run_monte_carlo_bootstrap(
    returns: list[float],
    *,
    original_sharpe: float,
    original_return: float,
    n_simulations: int,
    initial_capital: float,
    mc_profitable_min: float,
    max_dd_p95_limit_pct: float,
) -> dict:
    """Run the Monte Carlo bootstrap, offloaded to an isolated subprocess.

    The bootstrap is a self-contained, DB-free numpy hotspot (see
    ``_monte_carlo_bootstrap_worker``) that otherwise burns the GIL on an API worker
    thread for the duration of ``n_simulations`` resamples — one of the multi-second
    event-loop stalls attributed to gauntlet/validation compute. It queues on the
    process-wide subprocess budget (``strategies/concurrency.py``) exactly like every
    isolated backtest, so peak child-process memory stays bounded no matter how the
    parallel levers stack. Falls back to running inline (identical result — the RNG is
    seeded inside the worker) under pytest, when isolation is disabled, or if the child
    process cannot be spawned; a subprocess timeout/crash is a real failure and raised.
    """
    kwargs = {
        "original_sharpe": original_sharpe,
        "original_return": original_return,
        "n_simulations": n_simulations,
        "initial_capital": initial_capital,
        "mc_profitable_min": mc_profitable_min,
        "max_dd_p95_limit_pct": max_dd_p95_limit_pct,
    }

    from forven.strategies.backtest import _should_use_process_isolation

    if not _should_use_process_isolation():
        return _monte_carlo_bootstrap_worker(returns, **kwargs)

    import concurrent.futures
    import multiprocessing

    from forven.strategies.backtest import _kill_executor_processes
    from forven.strategies.concurrency import backtest_subprocess_slot, init_research_worker

    try:
        with backtest_subprocess_slot("monte_carlo"), concurrent.futures.ProcessPoolExecutor(
            max_workers=1,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=init_research_worker,
        ) as executor:
            future = executor.submit(_monte_carlo_bootstrap_worker, returns, **kwargs)
            try:
                return future.result(timeout=_MONTE_CARLO_ISOLATION_TIMEOUT)
            except concurrent.futures.TimeoutError:
                log.error(
                    "ISOLATION: Monte Carlo bootstrap timed out after %ds (%d simulations, %d returns)",
                    _MONTE_CARLO_ISOLATION_TIMEOUT, int(n_simulations), len(returns),
                )
                _kill_executor_processes(executor)
                raise HTTPException(
                    500,
                    f"Monte Carlo bootstrap timed out after {_MONTE_CARLO_ISOLATION_TIMEOUT}s.",
                )
    except (OSError, concurrent.futures.BrokenExecutor) as exc:
        # The child process could not be spawned (fork/exec failure, broken pool):
        # degrade to inline compute rather than fail the required test. The result is
        # identical — the RNG is seeded inside the worker.
        log.warning("Monte Carlo isolation unavailable (%s) — running inline", exc)
        return _monte_carlo_bootstrap_worker(returns, **kwargs)


def _run_monte_carlo_analysis(body: MonteCarloBody) -> dict:
    context = _result_context_from_detail(body.result_id)
    trades = _baseline_trade_rows(context, "Monte Carlo")
    if body.n_simulations <= 0 or not math.isfinite(body.initial_capital) or body.initial_capital <= 0:
        raise HTTPException(400, "Monte Carlo needs a positive simulation count and starting capital.")

    capital = context.get("contract", {}).get("initial_capital", body.initial_capital)
    returns: list[float] = []
    for trade in trades:
        ret = _measured_trade_return(trade, capital)
        if ret is None or not np.isfinite(ret):
            raise HTTPException(400, "Monte Carlo requires measured returns for all baseline trade rows.")
        returns.append(ret)

    metrics = _extract_primary_backtest_metrics(context["detail"])
    original_sharpe = _coerce_float(metrics.get("sharpe_ratio", metrics.get("sharpe")), 0.0)
    original_return = _coerce_float(metrics.get("total_return", metrics.get("total_return_pct")), 0.0)
    if abs(original_return) <= 1.0:
        original_return *= 100.0

    from forven.policy import load_pipeline_config

    pipeline_config = load_pipeline_config()
    robustness_cfg = pipeline_config.get("robustness_thresholds", {})
    gauntlet_cfg = pipeline_config.get("gauntlet", {})
    mc_profitable_min = float(robustness_cfg.get("monte_carlo_percentile_min", 0.65)) * 100.0
    max_dd_p95_limit_raw = float(gauntlet_cfg.get("mc_max_dd_p95", 0.40))
    max_dd_p95_limit_pct = max_dd_p95_limit_raw * 100.0 if abs(max_dd_p95_limit_raw) <= 1.0 else max_dd_p95_limit_raw

    # The bootstrap itself is a DB-free numpy hotspot: offload it to an isolated
    # subprocess (queued on the process-wide budget) so it no longer holds the GIL on
    # an API worker thread. All the DB/config reads above stay in-thread.
    return _run_monte_carlo_bootstrap(
        returns,
        original_sharpe=original_sharpe,
        original_return=original_return,
        n_simulations=int(body.n_simulations),
        initial_capital=float(body.initial_capital),
        mc_profitable_min=mc_profitable_min,
        max_dd_p95_limit_pct=max_dd_p95_limit_pct,
    )


class JitterConfigurationError(HTTPException):
    """A saved rerun budget prevents a meaningful sweep until the operator edits it."""


def _run_param_jitter_analysis(body: ParamJitterBody, *, outer_budget_s: float | None = None) -> dict:
    from forven.gauntlet.legitimacy import PARAM_JITTER_MIN_RERUNS
    from forven.gauntlet.settings import PARAM_JITTER_MIN_BARS, jitter_max_iterations
    from forven.strategies.backtest import backtest_strategy
    from forven.strategies.execution_contract import EXECUTION_WARMUP

    baseline_context = _result_context_from_detail(body.result_id)
    if not baseline_context["symbol"] or not baseline_context["timeframe"]:
        raise HTTPException(400, "Baseline backtest is missing symbol/timeframe metadata.")
    # Fast-fail BEFORE loading candles or running any of the ~50 jitter reruns when
    # the baseline produced too few trades to measure parameter sensitivity (a
    # degenerate 1-trade ORB baseline otherwise churns the full sweep and hits the
    # 600s timeout — wasted compute and a contributor to memory-pressure restarts).
    from forven.policy import load_pipeline_config

    robustness_cfg = load_pipeline_config().get("robustness_thresholds", {})
    jitter_min_trades = max(1, int(robustness_cfg.get("param_jitter_min_trades", 10) or 10))
    # Compute bounds for the sweep — the heaviest robustness step (N full-window
    # backtests). Each rerun spans the baseline's actual window (capped), so these
    # keep the sweep under the step timeout instead of wedging the gauntlet at
    # param_jitter. All three are wired settings (Settings > Lab).
    iteration_cap = jitter_max_iterations(robustness_cfg)
    n_iters = min(max(int(body.n_iterations), 1), iteration_cap)
    jitter_max_bars = max(PARAM_JITTER_MIN_BARS, int(robustness_cfg.get("param_jitter_max_bars", 4380) or 4380))
    jitter_deadline_s = max(0.0, float(robustness_cfg.get("param_jitter_deadline_seconds", 240) or 0.0))
    baseline_trades = int(baseline_context.get("trade_count") or 0)
    if baseline_trades <= 0:
        _raise_zero_trade_prerequisite("Baseline backtest")
    if baseline_trades < jitter_min_trades:
        raise HTTPException(
            400,
            f"Baseline backtest produced only {baseline_trades} trade(s) "
            f"(< {jitter_min_trades} required for parameter jitter). Too few trades "
            f"to measure parameter sensitivity meaningfully.",
        )

    row = _load_strategy_row(body.strategy_id)
    strategy_type, base_params = _extract_strategy_info(row)
    options = _rerun_options(baseline_context, body, strategy_type, base_params)
    baseline_metrics = _extract_primary_backtest_metrics(baseline_context["detail"])
    original_sharpe = _coerce_float(baseline_metrics.get("sharpe_ratio", baseline_metrics.get("sharpe")), 0.0)
    original_return = _coerce_float(
        baseline_metrics.get("total_return", baseline_metrics.get("total_return_pct")),
        0.0,
    )
    if abs(original_return) <= 1.0:
        original_return *= 100.0

    numeric_keys = _jitter_keys(base_params, baseline_context.get("contract") or {})
    if not numeric_keys:
        # No tunable numeric params (composites, fixed-logic strategies): every
        # "perturbation" is byte-identical to the baseline, so the sweep measures
        # nothing about parameter stability — it just burns n_iters backtests and
        # the pass rate degenerates to the sign of the rerun-window Sharpe (a
        # guaranteed P25-4 reject whenever that window is negative). A strategy
        # with no fitted parameters cannot be parameter-overfit, so record an
        # explicit NOT_APPLICABLE verdict. pass_rate/stable_pct are deliberately
        # ABSENT, so the P25-4 paper gate skips its rate check; the gauntlet step
        # and _validation_row_passed pass the test on `not_applicable`.
        return {
            "method": "rerun_parameter_jitter",
            "strategy_type": strategy_type,
            "original_sharpe": round(original_sharpe, 3),
            "original_return": round(original_return, 3),
            "n_variants": 0,
            "verdict": "NOT_APPLICABLE",
            "not_applicable": True,
            "verdict_reason": "strategy exposes no numeric parameters to jitter",
            "iterations": [],
        }

    if not math.isfinite(body.jitter_pct) or body.jitter_pct <= 0:
        raise HTTPException(400, "Parameter jitter requires a positive, finite perturbation.")
    if not any(base_params[key] != 0 for key in numeric_keys):
        raise HTTPException(400, "A percentage perturbation cannot vary zero-valued parameters.")
    if iteration_cap < PARAM_JITTER_MIN_RERUNS:
        raise JitterConfigurationError(
            422,
            f"Parameter jitter is limited to {iteration_cap} reruns. In Settings, raise Max reruns "
            f"to at least {PARAM_JITTER_MIN_RERUNS}, then retry parameter jitter.",
        )

    # Rerun over the baseline's ACTUAL window (capped) so jitter sees the same
    # trades the baseline produced. The old fixed 720-bar (~30-day) recent window
    # produced zero trades for low-frequency strategies that didn't trade in the
    # most recent month (e.g. range-bound regimes), false-failing a required test.
    scored_start = baseline_context["scored_start"] and baseline_context.get("start_date")
    if scored_start:
        # backtest_strategy separates context from scored bars when given
        # dates, including when it receives preloaded candles.
        options.update(start_date=scored_start, end_date=baseline_context.get("end_date"))
    candles = _load_rerun_candles(
        baseline_context["symbol"],
        baseline_context["timeframe"],
        start_date=baseline_context.get("start_date"),
        end_date=baseline_context.get("end_date"),
        max_bars=jitter_max_bars,
        as_of=options["as_of"],
        data_venue=options["data_venue"],
        warmup_bars=EXECUTION_WARMUP if scored_start else 0,
    )
    if candles.empty:
        raise HTTPException(400, "No candle data available for parameter jitter reruns.")

    rng = np.random.default_rng(42)
    iterations: list[dict] = []
    sharpes: list[float] = []

    # Pre-generate ALL perturbations serially so the seeded-RNG draws (and thus
    # exactly WHICH params get tested, in what order) are byte-identical to the old
    # serial loop. Only the EXECUTION of these independent, DB-free reruns is then
    # parallelised: each backtest_strategy call uses persist/sync=False over a
    # shared read-only candles frame, a path proven thread-safe (identical inputs
    # -> identical metrics across workers), so fan-out reorders completion, not
    # results. Net effect: the ~30-rerun sweep that used to truncate at its
    # wall-clock deadline (e.g. 10/30 reruns) now finishes the full sample in a
    # fraction of the time, giving the verdict its intended statistical power.
    # Size the sweep to this strategy's per-backtest cost so the FULL sample completes
    # (vs the old uncontrolled truncation at a flat deadline that produced a weak verdict
    # on ~10/30 reruns). Cap iterations to what finishes within the target wall-clock,
    # keeping a statistical floor; size the deadline to actually finish that sample.
    jitter_workers = _resolve_robustness_workers(
        robustness_cfg.get("param_jitter_workers"), n_tasks=n_iters
    )
    _est_rerun_s = _estimate_rerun_seconds(strategy_type, len(candles))
    # Cap the sizing target AND the graceful deadline below the OUTER hard kill so
    # the "verdict from completed reruns" path fires before the worker is killed
    # (see _PARAM_JITTER_DEADLINE_MARGIN_S). Defaults to the submit-path budget.
    _outer_budget_s = (
        float(outer_budget_s)
        if (outer_budget_s and outer_budget_s > 0)
        else float(_robustness_timeout_seconds())
    )
    _deadline_cap_s = _param_jitter_deadline_cap_s(_outer_budget_s, _est_rerun_s)
    _sizing_target_s = min(float(_PARAM_JITTER_TARGET_SECONDS), _deadline_cap_s)
    _feasible_iters = max(
        _PARAM_JITTER_MIN_ITERATIONS,
        int(_sizing_target_s * jitter_workers / _est_rerun_s),
    )
    if _feasible_iters < n_iters:
        log.info(
            "param_jitter %s: sizing reruns %d->%d for slow backtest (~%.0fs each, %d workers) "
            "so the full sample completes for a clean verdict",
            body.strategy_id, n_iters, _feasible_iters, _est_rerun_s, jitter_workers,
        )
        n_iters = _feasible_iters
        jitter_workers = _resolve_robustness_workers(
            robustness_cfg.get("param_jitter_workers"), n_tasks=n_iters
        )

    perturbations: list[dict] = []
    for _ in range(n_iters):
        # A draw can clamp back to the baseline (e.g. an integer period
        # of one). It cannot supply evidence that the edge survived a change.
        for _attempt in range(32):
            perturbed_params = dict(base_params)
            for key in numeric_keys:
                factor = 1.0 + rng.uniform(-body.jitter_pct / 100.0, body.jitter_pct / 100.0)
                perturbed_params[key] = _jitter_param_value(base_params[key], factor)
            if perturbed_params != base_params:
                perturbations.append(perturbed_params)
                break
        else:
            raise HTTPException(400, "Parameter jitter could not generate a changed parameter set.")

    def _rerun(perturbed_params: dict) -> dict:
        return backtest_strategy(
            strategy_id=body.strategy_id,
            asset=baseline_context["symbol"],
            strategy_type=strategy_type,
            params=perturbed_params,
            bars=len(candles),
            timeframe=baseline_context["timeframe"],
            fee_bps=baseline_context["fee_bps"],
            slippage_bps=baseline_context["slippage_bps"],
            persist_legacy_run=False,
            candles_df=candles,
            sync_strategy_state=False,  # perturbed params must never overwrite stored metrics or auto-promote
            whole_window=bool(baseline_context.get("whole_window")),
            **options,
        )

    def _reference() -> dict:
        # Keep the reference inside the sweep's deadline. Its failure must
        # stop the sweep before we grade reruns against the wrong window.
        result = _rerun(dict(base_params))
        if result.get("error"):
            raise HTTPException(500, f"Parameter-jitter reference failed: {result['error']}")
        metrics = _extract_primary_backtest_metrics(result)
        raw = metrics.get("sharpe", metrics.get("sharpe_ratio"))
        trades = metrics.get("total_trades", metrics.get("trades"))
        count = _coerce_float(trades, float("nan"))
        if (isinstance(raw, bool) or not math.isfinite(_coerce_float(raw, float("nan")))
                or isinstance(trades, bool) or not count.is_integer() or count <= 0):
            raise HTTPException(500, "Parameter-jitter reference needs a measured Sharpe and trade evidence.")
        return result

    # Deadline generous enough to COMPLETE the (now feasibly-sized) sample at the estimated
    # per-rerun cost; honour a larger operator-configured deadline, and hard-cap so a
    # genuinely stuck rerun can't wedge the gauntlet.
    adaptive_deadline_s = min(
        float(_PARAM_JITTER_DEADLINE_CEILING),
        _deadline_cap_s,  # never let the graceful deadline exceed the outer hard kill
        max(jitter_deadline_s, _est_rerun_s * (n_iters + 1) / max(jitter_workers, 1) * 1.4 + 30.0),
    )
    runs, deadline_hit = _run_backtests_chunked_parallel(
        [_reference] + [(lambda p=p: _rerun(p)) for p in perturbations],
        workers=jitter_workers,
        deadline_s=adaptive_deadline_s,
    )
    reference_run, runs = runs[0], runs[1:]
    if deadline_hit:
        log.warning(
            "param_jitter: deadline %.0fs hit after %d/%d reruns for %s (%d workers) — "
            "computing verdict from completed reruns",
            adaptive_deadline_s, len(runs), n_iters, body.strategy_id, jitter_workers,
        )

    for iteration_idx, run in enumerate(runs):
        perturbed_params = perturbations[iteration_idx]
        error_detail = str(run.get("error") or "").strip()
        if error_detail:
            iterations.append({"iteration": iteration_idx + 1, "params": perturbed_params, "error": error_detail})
            continue

        metrics = _extract_primary_backtest_metrics(run)
        raw = metrics.get("sharpe", metrics.get("sharpe_ratio"))
        measured = _coerce_float(raw, float("nan"))
        if isinstance(raw, bool) or not np.isfinite(measured):
            iterations.append({"iteration": iteration_idx + 1, "params": perturbed_params, "error": "Missing Sharpe"})
            continue
        sharpe = round(measured, 5)
        sharpes.append(measured)
        iterations.append(
            {
                "iteration": iteration_idx + 1,
                "params": perturbed_params,
                "sharpe": sharpe,
                "total_return": round(_coerce_float(metrics.get("total_return_pct", metrics.get("total_return")), 0.0), 5),
                "max_drawdown": round(_coerce_float(metrics.get("max_drawdown_pct", metrics.get("max_drawdown")), 0.0), 5),
                "win_rate": round(_coerce_float(metrics.get("win_rate", metrics.get("win_rate_pct")), 0.0), 5),
                "total_trades": int(_coerce_float(metrics.get("total_trades", metrics.get("trades")), 0.0) or 0),
            }
        )

    if not sharpes:
        raise HTTPException(400, "All parameter-jitter reruns failed.")
    if not any(int(iteration.get("total_trades") or 0) > 0 for iteration in iterations):
        _raise_zero_trade_prerequisite("Parameter-jitter reruns")

    jitter_pass_rate_min = float(robustness_cfg.get("param_jitter_pass_rate_min", 0.70))

    sharpes_arr = _finite_array(sharpes)
    # A sweep that fell short of its planned sample and below the evidence floor has
    # no verdict. Raising stores an errored row, which every reader skips, and the
    # gauntlet retries the step. A verdict here was a pass rate over as few as 4
    # reruns, which the evidence check (reading the planned count) then accepted.
    n_measured = int(sharpes_arr.size)
    needed = min(PARAM_JITTER_MIN_RERUNS, n_iters)
    if n_measured < needed:
        why = "the time budget ran out" if deadline_hit else "the other reruns failed"
        raise HTTPException(
            500,
            f"Parameter jitter measured only {n_measured} of {n_iters} reruns ({why}); "
            f"at least {needed} are needed for a verdict.",
        )
    # Degradation-aware pass rate. Merely staying Sharpe-positive is NOT robustness:
    # a strategy whose Sharpe collapses 3.0 -> 0.05 under every perturbation has 100%
    # positive runs yet is fragile/overfit, and the old `mean(sharpes > 0)` verdict let
    # exactly that class PASS. A jittered run now "passes" only if its Sharpe stays
    # within `allowed_degradation` of the original. Fall back to the positive rate only
    # when the baseline Sharpe is non-positive (no meaningful level to degrade from).
    allowed_degradation = float(robustness_cfg.get("param_jitter_max_degradation", 0.5))
    # Reference Sharpe for the degradation test = an UNPERTURBED rerun over the SAME
    # (capped) window the jitter reruns used — NOT the persisted full-window
    # original_sharpe. When the baseline window exceeds the rerun cap, comparing jittered
    # reruns (short window) against the full-window Sharpe confounds window-sensitivity
    # with parameter-sensitivity. cost_stress already anchors to a same-window baseline;
    # this gives param_jitter the same apples-to-apples reference.
    reference_metrics = _extract_primary_backtest_metrics(reference_run)
    reference_sharpe = float(reference_metrics.get("sharpe", reference_metrics.get("sharpe_ratio")))
    jitter_pass_rate = _jitter_pass_rate(sharpes_arr, reference_sharpe, allowed_degradation)
    # A small manual probe may report its observations, but it cannot issue a
    # quality verdict below the same evidence floor enforced on promotion.
    verdict = "PASS" if jitter_pass_rate >= jitter_pass_rate_min else "FAIL"
    if n_measured < PARAM_JITTER_MIN_RERUNS:
        verdict = "INSUFFICIENT"
    return {
        "perturbed_parameters": numeric_keys,
        "method": "rerun_parameter_jitter",
        "strategy_type": strategy_type,
        "original_sharpe": round(original_sharpe, 3),
        "reference_sharpe": round(reference_sharpe, 3),
        "original_return": round(original_return, 3),
        "n_iterations": n_iters,
        "iterations_completed": len(iterations),
        "n_measured": n_measured,  # reruns that produced a Sharpe: the evidence count
        "deadline_hit": deadline_hit,
        "jitter_pct": body.jitter_pct,
        "mean_sharpe": round(float(np.mean(sharpes_arr)), 3),
        "std_sharpe": round(float(np.std(sharpes_arr)), 3),
        "min_sharpe": round(float(np.min(sharpes_arr)), 3),
        "max_sharpe": round(float(np.max(sharpes_arr)), 3),
        "pct_positive_sharpe": round(float(np.mean(sharpes_arr > 0) * 100.0), 1),
        "pct_above_original": round(float(np.mean(sharpes_arr >= original_sharpe) * 100.0), 1),
        "sharpe_distribution": {
            "p5": round(float(np.percentile(sharpes_arr, 5)), 3),
            "p25": round(float(np.percentile(sharpes_arr, 25)), 3),
            "p50": round(float(np.percentile(sharpes_arr, 50)), 3),
            "p75": round(float(np.percentile(sharpes_arr, 75)), 3),
            "p95": round(float(np.percentile(sharpes_arr, 95)), 3),
        },
        "pass_rate": jitter_pass_rate,
        "allowed_degradation": round(allowed_degradation, 4),
        "verdict": verdict,
        "verdict_threshold": round(jitter_pass_rate_min, 3),
        "sharpe_values": [round(float(value), 3) for value in sharpes_arr.tolist()],
        "sharpe_histogram": _jitter_histogram(sharpes_arr),
        "iterations": iterations,
    }


def _run_cost_stress_analysis(body: CostStressBody) -> dict:
    from forven.api_core import get_settings
    from forven.strategies.backtest import backtest_strategy
    from forven.strategies.execution_contract import EXECUTION_WARMUP

    row = _load_strategy_row(body.strategy_id)
    strategy_type, params = _extract_strategy_info(row)
    settings = get_settings()
    # Prefer the baseline backtest's actual fees if available, so cost stress
    # measures *multiplicative* impact vs. the strategy's real cost assumptions
    # — not a synthetic stress from the global default fee.
    base_fee = float(settings.get("backtest_fee_bps", 4.5))
    base_slippage = float(settings.get("backtest_slippage_bps", 2.0))
    baseline_fee_source = "settings_default"
    baseline_ctx = None
    options = {"regime_gate": False, "as_of": body.as_of, "data_venue": None}
    if body.baseline_result_id:
        baseline_ctx = _result_context_from_detail(body.baseline_result_id)
        options = _rerun_options(baseline_ctx, body, strategy_type, params)
        if baseline_ctx["fee_bps"] is not None:
            base_fee = baseline_ctx["fee_bps"]
            baseline_fee_source = "baseline_result"
        if baseline_ctx["slippage_bps"] is not None:
            base_slippage = baseline_ctx["slippage_bps"]

    stressed_fee = base_fee * body.fee_multiplier
    stressed_slippage = base_slippage * body.slippage_multiplier
    if (
        not all(math.isfinite(cost) and cost >= 0 for cost in (base_fee, base_slippage, stressed_fee, stressed_slippage))
        or min(body.fee_multiplier, body.slippage_multiplier) < 1
        or (stressed_fee == base_fee and stressed_slippage == base_slippage)
    ):
        raise HTTPException(400, "Cost stress must increase fees or slippage without reducing either.")

    # Rerun over the strategy's ACTUAL window (capped) so the rerun produces the
    # same trades the baseline did. Prefer an explicit requested window (UI date
    # picker, previously ignored), else the baseline backtest's window. The old
    # fixed 720-bar (~30-day) recent window produced zero trades for strategies
    # that didn't trade in the most recent month (e.g. range-bound regimes),
    # false-failing this required test and blocking otherwise-valid strategies.
    win_start = (str(getattr(body, "start_date", "") or "").strip()) or None
    win_end = (str(getattr(body, "end_date", "") or "").strip()) or None
    requested_window = bool(win_start or win_end)
    scored_start = bool(win_start or (baseline_ctx and baseline_ctx["scored_start"]))
    if (not win_start or not win_end) and baseline_ctx is not None:
        win_start = win_start or baseline_ctx.get("start_date")
        win_end = win_end or baseline_ctx.get("end_date")
    if win_start and scored_start:
        options.update(start_date=win_start, end_date=win_end)
    # Judge the costs on the evidence the strategy was validated on. The baseline's
    # window is replayed whole: the baseline already ran that exact frame, so it is
    # computable, and only the costs differ between the two reruns and the baseline.
    # This rerun used to be capped at the cost_stress stage horizon (730 days) while
    # gauntlet baselines span 1.5-5 years, so 41 of 44 verdicts in Sept 2026 judged a
    # different, shorter slice than the baseline: S10016 passed on 24 trades against
    # a 0-trade baseline, S09866 on 20 recent trades against a losing 188.
    # A requested window keeps the dated-backtest ceiling, and a rerun with no window
    # at all is sized by the stage horizon, bounded at the walk-forward ceiling.
    if win_start and win_end and not requested_window:
        cost_stress_max_bars: int | None = None
    elif win_start and win_end:
        cost_stress_max_bars = _REQUESTED_WINDOW_MAX_BARS
    else:
        try:
            from forven.api_core import _estimate_backtest_bars, stage_backtest_duration_days

            cost_stress_days = stage_backtest_duration_days("cost_stress")
            cost_stress_max_bars = min(
                _estimate_backtest_bars(None, None, body.timeframe, duration_days_override=cost_stress_days),
                50_000,
            )
        except Exception:
            cost_stress_max_bars = _RERUN_MAX_BARS
    candles = _load_rerun_candles(
        body.symbol,
        body.timeframe,
        start_date=win_start,
        end_date=win_end,
        max_bars=cost_stress_max_bars,
        as_of=options["as_of"],
        data_venue=options["data_venue"],
        warmup_bars=EXECUTION_WARMUP if win_start and scored_start else 0,
    )
    if candles.empty:
        raise HTTPException(400, "No candle data available for cost-stress reruns.")
    # Replaying the baseline's own window: score it as the baseline did.
    whole_window = bool(not requested_window and baseline_ctx is not None and baseline_ctx.get("whole_window"))

    baseline_run = backtest_strategy(
        strategy_id=body.strategy_id,
        asset=body.symbol,
        strategy_type=strategy_type,
        params=params,
        bars=len(candles),
        timeframe=body.timeframe,
        fee_bps=base_fee,
        slippage_bps=base_slippage,
        persist_legacy_run=False,
        candles_df=candles,
        # Canonical params, but a rerun (possibly over a different window, with
        # non-default fees) — its metrics must not refresh the strategy row.
        sync_strategy_state=False,
        whole_window=whole_window,
        **options,
    )
    baseline_error = str(baseline_run.get("error") or "").strip()
    if baseline_error:
        raise HTTPException(400, baseline_error)

    stressed_run = backtest_strategy(
        strategy_id=body.strategy_id,
        asset=body.symbol,
        strategy_type=strategy_type,
        params=params,
        bars=len(candles),
        timeframe=body.timeframe,
        fee_bps=stressed_fee,
        slippage_bps=stressed_slippage,
        persist_legacy_run=False,
        candles_df=candles,
        sync_strategy_state=False,  # stressed costs must never overwrite stored metrics or auto-promote
        whole_window=whole_window,
        **options,
    )
    stressed_error = str(stressed_run.get("error") or "").strip()
    if stressed_error:
        raise HTTPException(400, stressed_error)

    baseline_metrics = _snapshot_from_metrics(_extract_primary_backtest_metrics(baseline_run))
    stressed_metrics = _snapshot_from_metrics(_extract_primary_backtest_metrics(stressed_run))
    if int(baseline_metrics.get("total_trades") or 0) <= 0:
        _raise_zero_trade_prerequisite("Cost-stress baseline rerun")
    if int(stressed_metrics.get("total_trades") or 0) <= 0:
        _raise_zero_trade_prerequisite("Cost-stress stressed rerun")
    degradation_pct = None
    if baseline_metrics["sharpe"] > 0:
        degradation_pct = (1.0 - stressed_metrics["sharpe"] / baseline_metrics["sharpe"]) * 100.0

    from forven.policy import load_pipeline_config

    robustness_cfg = load_pipeline_config().get("robustness_thresholds", {})
    cost_stress_min_sharpe = float(robustness_cfg.get("cost_stress_min_sharpe", 0.3))

    return {
        "method": "rerun_cost_stress",
        "start_date": baseline_run.get("start_date") or win_start,
        "end_date": baseline_run.get("end_date") or win_end,
        "fee_multiplier": body.fee_multiplier,
        "slippage_multiplier": body.slippage_multiplier,
        "base_fee_bps": base_fee,
        "base_slippage_bps": base_slippage,
        "baseline_fee_source": baseline_fee_source,
        "original": baseline_metrics,
        "stressed": stressed_metrics,
        "degradation_pct": degradation_pct,
        "verdict": "PASS" if stressed_metrics["sharpe"] >= cost_stress_min_sharpe else "FAIL",
        "verdict_threshold": round(cost_stress_min_sharpe, 3),
    }


def _regime_classify_trades_worker(candles: "pd.DataFrame", trades: list[dict]) -> dict:
    """Classify trades using the regime known when each order was signalled.

    Modern artifacts carry the kernel's signal-bar label. Legacy artifacts
    need RSI/ADX/EMA computed over the prefix strictly before the fill.
    It touches no database and its inputs (a candles frame + plain
    trade dicts) are picklable, so ``_run_regime_split_analysis`` offloads it to an
    isolated subprocess (mirroring the isolated backtest workers). MODULE-LEVEL so
    spawn-based ProcessPoolExecutor can pickle it on Windows. Deterministic — same
    inputs yield the same buckets in either process.

    Returns the by-regime return/PnL buckets and the unresolved tally; the (light)
    per-regime aggregation + verdict stay in the caller so its logic is unchanged.
    """
    from forven.strategies.backtest import REGIME_KEYS, _detect_entry_regime
    from forven.strategies.execution_contract import EXECUTION_WARMUP

    by_regime_returns: dict[str, list[float]] = defaultdict(list)
    by_regime_pnl: dict[str, list[float]] = defaultdict(list)
    unresolved_trades = 0
    unresolved_reasons: dict[str, int] = defaultdict(int)

    for trade in trades:
        entry_ts = _coerce_trade_timestamp(trade)
        if entry_ts is None:
            unresolved_trades += 1
            unresolved_reasons["missing_entry_time"] += 1
            continue
        regime = str(trade.get("regime") or "").strip().upper()
        if regime not in REGIME_KEYS:
            idx = int(candles.index.searchsorted(entry_ts, side="left"))
            if idx >= len(candles) or candles.index[idx] != entry_ts:
                unresolved_trades += 1
                unresolved_reasons["missing_fill_bar"] += 1
                continue
            if idx < EXECUTION_WARMUP:
                unresolved_trades += 1
                unresolved_reasons["insufficient_history"] += 1
                continue
            # The order fills at the next bar's open. Its final high,
            # low and close are still in the future at that point.
            regime = str(_detect_entry_regime(candles.iloc[:idx]) or "").strip()
        if regime not in REGIME_KEYS:
            unresolved_trades += 1
            unresolved_reasons["unclassified"] += 1
            continue
        ret_ratio = _measured_trade_return(trade, 10_000.0)
        if ret_ratio is None:
            unresolved_trades += 1
            unresolved_reasons["missing_return"] += 1
            continue
        by_regime_returns[regime].append(float(ret_ratio))
        by_regime_pnl[regime].append(_coerce_trade_pnl(trade))

    return {
        "by_regime_returns": {k: list(v) for k, v in by_regime_returns.items()},
        "by_regime_pnl": {k: list(v) for k, v in by_regime_pnl.items()},
        "unresolved_trades": unresolved_trades,
        "unresolved_reasons": dict(unresolved_reasons),
    }


# Wall-clock ceiling for the offloaded regime classification subprocess. Bounded by
# n_trades x per-trade RSI/ADX/EMA over the (≤720-bar) window — a leak/hang backstop.
_REGIME_SPLIT_ISOLATION_TIMEOUT = 300


def _run_regime_classification(candles: "pd.DataFrame", trades: list[dict]) -> dict:
    """Run the per-trade regime classification, offloaded to an isolated subprocess.

    The classification loop is a self-contained, DB-free pandas/numpy hotspot (see
    ``_regime_classify_trades_worker``) that otherwise burns the GIL on an API worker
    thread for the duration of the per-trade RSI/ADX/EMA passes. It queues on the
    process-wide subprocess budget (``strategies/concurrency.py``) exactly like every
    isolated backtest. Falls back to running inline (identical result — the compute is
    deterministic) under pytest, when isolation is disabled, or if the child process
    cannot be spawned; a subprocess timeout/crash is a real failure and raised.
    """
    from forven.strategies.backtest import _should_use_process_isolation

    if not _should_use_process_isolation():
        return _regime_classify_trades_worker(candles, trades)

    import concurrent.futures
    import multiprocessing

    from forven.strategies.backtest import _kill_executor_processes
    from forven.strategies.concurrency import backtest_subprocess_slot, init_research_worker

    try:
        with backtest_subprocess_slot("regime_split"), concurrent.futures.ProcessPoolExecutor(
            max_workers=1,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=init_research_worker,
        ) as executor:
            future = executor.submit(_regime_classify_trades_worker, candles, trades)
            try:
                return future.result(timeout=_REGIME_SPLIT_ISOLATION_TIMEOUT)
            except concurrent.futures.TimeoutError:
                log.error(
                    "ISOLATION: Regime classification timed out after %ds (%d trades, %d bars)",
                    _REGIME_SPLIT_ISOLATION_TIMEOUT, len(trades), len(candles),
                )
                _kill_executor_processes(executor)
                raise HTTPException(
                    500,
                    f"Regime classification timed out after {_REGIME_SPLIT_ISOLATION_TIMEOUT}s.",
                )
    except (OSError, concurrent.futures.BrokenExecutor) as exc:
        log.warning("Regime-split isolation unavailable (%s) — running inline", exc)
        return _regime_classify_trades_worker(candles, trades)


def _run_regime_split_analysis(body: RegimeSplitBody) -> dict:
    from forven.strategies.backtest import REGIME_KEYS, load_backtest_candles

    context = _result_context_from_detail(body.result_id)
    trades = _baseline_trade_rows(context, "Regime split")
    if not context["symbol"] or not context["timeframe"]:
        raise HTTPException(400, "Baseline backtest is missing symbol/timeframe metadata.")

    if all(str(trade.get("regime") or "").strip().upper() in REGIME_KEYS for trade in trades):
        # Kernel labels came from the exact baseline window. No lake read
        # or indicator computation is needed for a fully labelled artifact.
        classified = _regime_classify_trades_worker(pd.DataFrame(), trades)
    else:
        entry_times = [ts for ts in (_coerce_trade_timestamp(trade) for trade in trades) if ts is not None]
        if not entry_times:
            raise HTTPException(400, "Regime split requires trade entry timestamps.")
        candles = load_backtest_candles(
            asset=context["symbol"],
            timeframe=context["timeframe"],
            bars=720,
            start_date=(min(entry_times) - pd.Timedelta(days=60)).isoformat(),
            end_date=context["end_date"] or max(entry_times).isoformat(),
            as_of=context.get("as_of"),
            data_venue=context.get("data_venue"),
        )
        if candles.empty:
            raise HTTPException(400, "No candle data available for regime classification.")
        classified = _run_regime_classification(candles, trades)

    # Bucket trades by regime using *return* (dimensionless, position-size-invariant)
    # rather than absolute PnL dollars. Absolute PnL double-counts position sizing
    # decisions and is misleading when comparing regime profitability. The per-trade
    # classification (the RSI/ADX/EMA hotspot) is offloaded to an isolated subprocess;
    # the light aggregation + verdict below stay in-thread.
    by_regime_returns: dict[str, list[float]] = defaultdict(list, classified["by_regime_returns"])
    by_regime_pnl: dict[str, list[float]] = defaultdict(list, classified["by_regime_pnl"])
    unresolved_trades = int(classified["unresolved_trades"])
    unresolved_reasons: dict[str, int] = defaultdict(int, classified["unresolved_reasons"])

    if not by_regime_returns:
        raise HTTPException(
            400,
            "Regime labeling is unavailable for this result window; no trades could be classified.",
        )
    if unresolved_trades:
        raise HTTPException(
            400, f"Regime split could not classify {unresolved_trades} of {len(trades)} baseline trades "
            f"({', '.join(sorted(unresolved_reasons))}). Check the dataset and trade rows.",
        )

    regimes: list[dict] = []
    for name in sorted(by_regime_returns.keys()):
        rets = by_regime_returns[name]
        pnls = by_regime_pnl[name]
        rets_arr = np.asarray(rets, dtype=float)
        pnl_arr = np.asarray(pnls, dtype=float)
        wins = int(np.sum(rets_arr > 0))
        count = len(rets)
        regimes.append(
            {
                "name": name,
                "trade_count": count,
                "win_rate": round(float(wins / count * 100.0), 1) if count else 0.0,
                # Return-based stats (primary for verdict):
                "avg_return_pct": round(float(np.mean(rets_arr) * 100.0), 3) if count else 0.0,
                "total_return_pct": round(float(np.sum(rets_arr) * 100.0), 3) if count else 0.0,
                "best_return_pct": round(float(np.max(rets_arr) * 100.0), 3) if count else 0.0,
                "worst_return_pct": round(float(np.min(rets_arr) * 100.0), 3) if count else 0.0,
                # PnL-based stats (kept for display compatibility only):
                "avg_pnl": round(float(np.mean(pnl_arr)), 2) if count else 0.0,
                "total_pnl": round(float(np.sum(pnl_arr)), 2) if count else 0.0,
                "best_trade": round(float(np.max(pnl_arr)), 2) if count else 0.0,
                "worst_trade": round(float(np.min(pnl_arr)), 2) if count else 0.0,
            }
        )

    regimes.sort(key=lambda item: item["trade_count"], reverse=True)

    from forven.policy import load_pipeline_config

    robustness_cfg = load_pipeline_config().get("robustness_thresholds", {})
    profitable_min = float(robustness_cfg.get("regime_split_profitable_min", 0.50))
    min_trades_per_regime = max(int(robustness_cfg.get("regime_split_min_trades_per_regime", 5) or 0), 1)

    # Only regimes with enough trades count toward the diversity verdict. A regime
    # holding a single (statistically meaningless) trade must NOT satisfy the ≥2-regime
    # gate or dilute the profitable-share — that let a near-single-regime strategy pass.
    # Under-populated regimes are surfaced for display but not counted.
    scored_regimes = [r for r in regimes if r["trade_count"] >= min_trades_per_regime]
    dropped_regimes = [r["name"] for r in regimes if r["trade_count"] < min_trades_per_regime]

    # Profitable measured in return space, over the QUALIFYING regimes only.
    profitable_regimes = sum(math.fsum(by_regime_returns[item["name"]]) > 0 for item in scored_regimes)
    dominant_regime = max(regimes, key=lambda item: item["trade_count"])["name"] if regimes else "UNKNOWN"
    _weakest_pool = scored_regimes or regimes
    weakest_regime = min(_weakest_pool, key=lambda item: item["win_rate"])["name"] if _weakest_pool else "UNKNOWN"

    n_classified = int(sum(item["trade_count"] for item in regimes))
    classified_ratio = n_classified / len(trades) if trades else 0.0

    # Verdict: require BOTH
    #   (a) at least `profitable_min` share of QUALIFYING regimes profitable, AND
    #   (b) ≥2 QUALIFYING regimes (single-regime strategies cannot claim diversity).
    profitable_share = (profitable_regimes / len(scored_regimes)) if scored_regimes else 0.0
    verdict_reasons: list[str] = []
    if len(scored_regimes) < 2:
        verdict_reasons.append(
            f"only {len(scored_regimes)} regime(s) with ≥{min_trades_per_regime} trades; "
            "need ≥2 to claim regime diversity"
        )
    if profitable_share < profitable_min:
        verdict_reasons.append(
            f"profitable regime share {profitable_share:.0%} < {profitable_min:.0%} policy floor"
        )
    verdict = "FAIL" if verdict_reasons else "PASS"

    return {
        "method": "entry_time_regime_classification",
        "n_trades": len(trades),
        "n_classified_trades": n_classified,
        "unresolved_trades": unresolved_trades,
        "unresolved_reasons": dict(unresolved_reasons),
        "classified_ratio": round(classified_ratio, 3),
        "n_regimes": len(scored_regimes),
        "n_regimes_observed": len(regimes),
        "dropped_low_trade_regimes": dropped_regimes,
        "regime_min_trades": min_trades_per_regime,
        "regimes": regimes,
        "dominant_regime": dominant_regime,
        "weakest_regime": weakest_regime,
        "profitable_regime_share": profitable_share,
        "verdict": verdict,
        "verdict_reasons": verdict_reasons,
        "verdict_threshold": round(profitable_min, 3),
    }


def _log_robustness_finalized(
    *,
    strategy_id: str,
    result_type: str,
    result_id: str,
    result: dict,
    elapsed_ms: float | None = None,
) -> None:
    """Emit a single-line structured log capturing the final verdict + key math.

    Shape is stable so downstream grep/SIEM rules can pin to it. Fields vary
    slightly per test type (WFA has fold_count/degradation, MC has percentile_rank,
    etc.) but `verdict`, `strategy_id`, `result_id`, `result_type` are always present.
    """
    try:
        verdict = str(result.get("verdict") or "UNKNOWN").upper()
        payload: dict = {
            "event": "robustness_finalized",
            "strategy_id": strategy_id,
            "result_id": result_id,
            "result_type": result_type,
            "verdict": verdict,
        }
        if elapsed_ms is not None:
            payload["elapsed_ms"] = round(float(elapsed_ms), 1)

        reasons = result.get("verdict_reasons") or result.get("failures")
        if isinstance(reasons, list) and reasons:
            payload["reasons"] = [str(r)[:200] for r in reasons[:5]]

        if result_type == "walk_forward":
            if isinstance(result.get("splits"), list):
                payload["fold_count"] = len(result["splits"])
            for k in ("avg_is_sharpe", "avg_oos_sharpe", "degradation", "verdict_threshold"):
                if k in result and result[k] is not None:
                    payload[k] = result[k]
        elif result_type == "monte_carlo":
            for k in ("percentile_rank", "prob_profitable", "verdict_threshold", "n_simulations"):
                if k in result and result[k] is not None:
                    payload[k] = result[k]
        elif result_type == "param_jitter":
            for k in ("pass_rate", "verdict_threshold", "n_iterations", "n_measured", "n_variants"):
                if k in result and result[k] is not None:
                    payload[k] = result[k]
        elif result_type == "cost_stress":
            # The stressed rerun's metrics live under "stressed" (_snapshot_from_metrics
            # keys); the log keeps the field names it always documented.
            metrics = result.get("stressed") or {}
            if isinstance(metrics, dict):
                for src, k in (("sharpe", "sharpe"), ("total_return", "total_return_pct"), ("max_drawdown", "max_drawdown_pct")):
                    if metrics.get(src) is not None:
                        payload[f"stressed_{k}"] = metrics[src]
            if result.get("verdict_threshold") is not None:
                payload["verdict_threshold"] = result["verdict_threshold"]
        elif result_type == "regime_split":
            for k in ("n_regimes", "profitable_regime_share", "unresolved_trades", "verdict_threshold"):
                if k in result and result[k] is not None:
                    payload[k] = result[k]

        log.info("robustness_finalized %s", json.dumps(payload, default=str))
    except Exception as exc:
        log.warning(
            "Failed to emit structured robustness log for %s (%s): %s",
            strategy_id, result_type, exc,
        )


def _parse_json_object(value: object) -> dict:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _status_successful(value: object) -> bool:
    return str(value or "").strip().lower() in _TERMINAL_SUCCESS_STATUSES


def _status_failed(value: object) -> bool:
    return str(value or "").strip().lower() in _TERMINAL_FAILURE_STATUSES


def _verdict_successful(value: object) -> bool:
    return str(value or "").strip().lower() in _SUCCESS_VERDICTS


def _verdict_failed(value: object) -> bool:
    return str(value or "").strip().lower() in _FAILURE_VERDICTS


def _explicit_false(value: object) -> bool:
    if isinstance(value, bool):
        return not value
    return str(value).strip().lower() in {"false", "0", "no", "n", "fail", "failed"}


def _explicit_true(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"true", "1", "yes", "y", "pass", "passed", "success", "succeeded"}


def _validation_payload_for_legitimacy(
    result_type: str,
    metrics: dict,
    config: dict,
    min_trades: int,
) -> dict:
    payload = dict(config)
    payload.update(metrics)
    if result_type == "monte_carlo" and "min_trades" not in payload and "_min_trades" not in payload:
        payload["min_trades"] = int(min_trades)
    return payload


def _validation_row_passed(
    result_type: str,
    metrics: dict,
    config: dict,
    *,
    min_trades: int,
) -> tuple[bool, str]:
    rt = _canonicalize_required_validation_type(result_type)
    if rt not in VALIDATION_RESULT_TYPES:
        return False, f"unsupported validation result type: {result_type}"

    if rt in {"monte_carlo", "cost_stress", "param_jitter", "regime_split"} and not (
        str(metrics.get("verdict") or "").strip().upper() in {"PASS", "FAIL"}
        or (rt == "param_jitter" and metrics.get("not_applicable") is True)
    ):
        return False, "missing validation grade"

    for blob_name, blob in (("metrics", metrics), ("config", config)):
        if blob.get("error"):
            return False, f"{blob_name} error: {blob.get('error')}"

    statuses = [config.get("status"), metrics.get("status")]
    failed_statuses = [str(status).strip().lower() for status in statuses if _status_failed(status)]
    if failed_statuses:
        return False, f"terminal failure status: {failed_statuses[0]}"

    verdicts = [metrics.get("verdict"), config.get("verdict")]
    explicit_verdicts = [verdict for verdict in verdicts if str(verdict or "").strip()]
    if rt == "param_jitter" and metrics.get("not_applicable") is True:
        # No numeric parameters to jitter. The gauntlet step and the paper gate both
        # pass that; this reader (the composite score and the post-validation
        # promotion check) used to call it an unknown verdict and count a failure.
        explicit_verdicts = [v for v in explicit_verdicts if str(v).strip().upper() != "NOT_APPLICABLE"]
    if any(_verdict_failed(verdict) for verdict in explicit_verdicts):
        return False, "validation verdict failed"
    if explicit_verdicts and not any(_verdict_successful(verdict) for verdict in explicit_verdicts):
        return False, f"unknown validation verdict: {explicit_verdicts[0]}"

    for flag_name in ("passed", "ok", "robust"):
        if flag_name in metrics and _explicit_false(metrics.get(flag_name)):
            return False, f"validation flag {flag_name}=false"
        if flag_name in config and _explicit_false(config.get(flag_name)):
            return False, f"validation flag {flag_name}=false"

    success_signal = (
        any(_status_successful(status) for status in statuses)
        or any(_verdict_successful(verdict) for verdict in explicit_verdicts)
        or any(_explicit_true(metrics.get(name)) or _explicit_true(config.get(name)) for name in ("passed", "ok", "robust"))
    )
    if not success_signal:
        return False, "no successful validation status or verdict"

    from forven.gauntlet.legitimacy import validate_robustness_payload

    legitimacy = validate_robustness_payload(
        rt,
        _validation_payload_for_legitimacy(rt, metrics, config, min_trades),
    )
    if not legitimacy.get("ok"):
        return False, str(legitimacy.get("reason") or "validation payload is not legitimate")

    return True, "passed"


def _optimization_artifact_valid(metrics: dict, config: dict) -> bool:
    for blob in (metrics, config):
        if blob.get("error") or _status_failed(blob.get("status")):
            return False

    for key in ("validated", "validation_passed", "wfa_passed", "walk_forward_passed"):
        values = [metrics.get(key), config.get(key)]
        if any(_explicit_false(value) for value in values if value is not None):
            return False

    for key in ("wfa_verdict", "walk_forward_verdict", "validation_verdict"):
        values = [metrics.get(key), config.get(key)]
        if any(_verdict_failed(value) for value in values):
            return False
        if any(_verdict_successful(value) for value in values):
            return True

    return any(
        _explicit_true(metrics.get(key)) or _explicit_true(config.get(key))
        for key in ("validated", "validation_passed", "wfa_passed", "walk_forward_passed")
    )


def _test_pass_margin(result_type: str, metrics: dict, config: dict) -> float:
    """Return how far a PASSED robustness test cleared its threshold, in [0, 1].

    0.0 = barely passed (at the threshold); 1.0 = crushed it. Used only to rank
    *already-passing* strategies above marginal ones — it never decides pass/fail.
    Unknown/missing metrics return a neutral 0.5 so a strategy is neither rewarded
    nor penalized for absent telemetry. Each branch reads a few tolerant key
    aliases because the persisted metric blobs vary by writer.
    """

    def _num(*keys: str, default: float | None = None) -> float | None:
        for src in (metrics, config):
            if not isinstance(src, dict):
                continue
            for k in keys:
                if k in src and src[k] is not None:
                    try:
                        return float(src[k])
                    except (TypeError, ValueError):
                        continue
        return default

    def _clamp01(x: float) -> float:
        return 0.0 if x < 0 else 1.0 if x > 1 else x

    rt = str(result_type or "").strip().lower()
    try:
        from forven.policy import load_pipeline_config

        cfg = load_pipeline_config()
        rcfg = cfg.get("robustness_thresholds", {})
        gcfg = cfg.get("gauntlet", {})
    except Exception:
        rcfg, gcfg = {}, {}

    try:
        if rt in ("walk_forward", "walkforward"):
            thr = float(gcfg.get("wfa_min_oos_sharpe", 0.3) or 0.3)
            v = _num("avg_oos_sharpe", "oos_sharpe", "mean_oos_sharpe")
            if v is None or thr <= 0:
                return 0.5
            # full margin at 2x the floor
            return _clamp01((v - thr) / thr)

        if rt in ("monte_carlo", "montecarlo"):
            thr = float(rcfg.get("monte_carlo_percentile_min", 0.65) or 0.65) * 100.0
            v = _num("prob_profitable", "probability_profitable", "percentile_rank")
            if v is None:
                return 0.5
            denom = max(100.0 - thr, 1.0)
            return _clamp01((v - thr) / denom)

        if rt in ("param_jitter", "parameter_jitter"):
            from forven.gauntlet.legitimacy import jitter_retention_rate

            thr = float(rcfg.get("param_jitter_pass_rate_min", 0.70) or 0.70)
            v = jitter_retention_rate(metrics)
            if v is None:
                return 0.5
            denom = max(1.0 - thr, 0.01)
            return _clamp01((v - thr) / denom)

        if rt in ("cost_stress", "coststress"):
            # Prefer retained-performance ratio; else invert degradation.
            ratio = _num("stressed_sharpe_ratio", "sharpe_retention", "stressed_ratio")
            if ratio is not None:
                return _clamp01(ratio)
            # degradation_pct is always percent points (0.5 = half a percent); the
            # old "> 1 means percent" guess read a 0.5% loss as 50%.
            degr_pct = _num("degradation_pct")
            if degr_pct is not None:
                return _clamp01(1.0 - degr_pct / 100.0)
            degr = _num("degradation")
            if degr is not None:
                return _clamp01(1.0 - degr)
            return 0.5

        if rt in ("regime_split", "regimesplit"):
            # profitable_regime_share is what the test emits; the rest are legacy.
            frac = _num("profitable_regime_share", "profitable_regime_pct", "profitable_pct", "profitable_regime_fraction")
            if frac is None:
                return 0.5
            frac = frac / 100.0 if frac > 1 else frac
            thr = float(rcfg.get("regime_split_profitable_min", 0.5) or 0.5)
            return _clamp01((frac - thr) / max(1.0 - thr, 0.01))
    except Exception:
        return 0.5

    return 0.5


def compute_composite_robustness_score(strategy_id: str) -> dict | None:
    """Margin-weighted composite over the latest GENUINE artifact per test type.

    The single scorer: the metrics-sync recalc below AND the gauntlet-status
    readout both use it, so the status panel shows the LIVE score even for
    paper/live strategies whose stored metrics are frozen — the frozen stamp
    otherwise pins the panel at its pre-promotion value forever while the
    per-test chips read the live artifacts. Returns ``None`` when the strategy
    has no artifact rows at all; otherwise
    ``{score, passed, canonical_total, avg_margin, measured_total, tests}``.
    """
    from forven.db import get_db
    from forven.transition_evidence import is_nonresult_validation_row, result_object, validation_artifacts

    current_hash = _current_params_hash(strategy_id)
    with get_db() as conn:
        rows = validation_artifacts(conn, strategy_id, current_hash)

    if not rows:
        return None

    from forven.policy import is_nonresult_wfa_row, load_pipeline_config, validation_staleness

    gauntlet_cfg = load_pipeline_config().get("gauntlet", {})
    min_trades = int(gauntlet_cfg.get("min_trades", 10) or 10)

    # Deduplicate by result_type (keep the latest GENUINE verdict). A pending or
    # errored/timed-out row is a NON-RESULT: skip it without claiming the type so
    # an older genuine verdict can still surface — mirroring the paper gate's
    # extractor. Counting an infra failure as `passed=False` here dragged
    # composite_robustness_score/robustness_tests_passed and the brain then
    # archived on a phantom merit fail (2026-07-11).
    seen = set()
    tests: list[dict] = []
    for row, config in rows:
        rt = _canonicalize_required_validation_type(row["result_type"])
        if rt in seen:
            continue
        metrics = result_object(row["metrics_json"])
        if metrics is None or is_nonresult_validation_row(metrics, config):
            continue
        # A completed 0-fold/0-trade walk_forward measured nothing — same
        # rule as the paper-gate extractor (policy.is_nonresult_wfa_row).
        if rt == "walk_forward" and is_nonresult_wfa_row(metrics):
            continue
        seen.add(rt)
        # A stale verdict claims its type but cannot contribute a measurement
        # or let an older, more favourable result take its place.
        if any(validation_staleness(row, config).values()):
            continue
        passed_result, reason = _validation_row_passed(
            rt,
            metrics,
            config,
            min_trades=min_trades,
        )
        margin = _test_pass_margin(rt, metrics, config) if passed_result else 0.0
        tests.append({"type": rt, "passed": passed_result, "reason": reason, "margin": margin})

    # NOTE: no early return when tests is empty — if every persisted row is a
    # non-result the score below computes to 0 and OVERWRITES whatever stale
    # composite was last written (matching the pre-fix net effect for the
    # all-errored case; leaving a stale 100 standing would let the brain keep
    # reading robustness no surviving evidence supports).

    # Denominator = the canonical REQUIRED test set, NOT just the tests that happen
    # to have a row. Counting only measured tests means a single passing test of N
    # scores 100 (a partial run looks perfect and clears the floor). Using the
    # required set (or all 5 when "enforce all" / required_tests is empty) makes
    # unmeasured/failed required tests correctly pull the score down.
    from forven.gauntlet.models import normalize_step_key
    from forven.gauntlet.settings import required_steps

    canonical = set(required_steps(gauntlet_cfg))
    canonical_tests = [t for t in tests if normalize_step_key(str(t["type"])) in canonical]
    passed = sum(1 for t in canonical_tests if t["passed"])
    canonical_total = len(canonical)
    total = len(tests)  # measured count, kept for logging only
    # Margin-weighted, gate-safe composite: base = (passed/canonical_total)*100; a
    # bounded bonus (capped just under one band step) then ranks already-passing
    # strategies WITHIN their band without ever crossing into the next pass-count
    # band. avg_margin is over PASSED canonical tests only.
    if canonical_total > 0:
        base = (passed / canonical_total) * 100.0
        passed_margins = [float(t.get("margin") or 0.0) for t in canonical_tests if t["passed"]]
        avg_margin = sum(passed_margins) / len(passed_margins) if passed_margins else 0.0
        band_step = 100.0 / canonical_total
        bonus = avg_margin * max(band_step - 0.1, 0.0)
        score = round(min(base + bonus, 100.0), 2)
    else:
        avg_margin = 0.0
        score = 0.0

    return {
        "score": score,
        "passed": passed,
        "canonical_total": canonical_total,
        "avg_margin": avg_margin,
        "measured_total": total,
        "tests": tests,
    }


def _score_owner(conn: sqlite3.Connection, strategy_id: str) -> str | None:
    """Only the current workflow attempt or an unclaimed candidate can publish a score."""
    from forven.candidate_review import fallback_promotion_token, review, REVIEW_COLUMNS
    from forven.gauntlet.worker import attempt_is_current, current_attempt
    from forven.util import normalize_stage

    row = conn.execute(
        f"SELECT {REVIEW_COLUMNS} FROM strategies s WHERE s.id=?", (strategy_id,),
    ).fetchone()
    if not row:
        return None
    if claim := current_attempt():
        return review(row)["digest"] if attempt_is_current(conn, claim, strategy_id) else None
    return fallback_promotion_token(conn, strategy_id, normalize_stage(row["stage"] or row["status"]))


def _recalculate_robustness_score(strategy_id: str) -> None:
    """Recalculate composite robustness score from all test results and sync to strategy record."""
    try:
        from forven.db import get_db, get_db_immediate

        with get_db() as conn:
            conn.execute("BEGIN")
            owner = _score_owner(conn, strategy_id)
        if not owner:
            return
        computed = compute_composite_robustness_score(strategy_id)
        if computed is None:
            return
        score = computed["score"]
        passed = computed["passed"]
        canonical_total = computed["canonical_total"]
        avg_margin = computed["avg_margin"]
        total = computed["measured_total"]

        # Compute without a writer. A cancellation, review, re-entry or
        # concurrent edit must win over a late composite calculation.
        with get_db_immediate() as conn:
            if owner != _score_owner(conn, strategy_id):
                return
            existing = conn.execute("SELECT metrics FROM strategies WHERE id=?", (strategy_id,)).fetchone()
            if existing:
                try:
                    metrics = json.loads(existing["metrics"] or "{}")
                except Exception:
                    metrics = {}
                # MCP/dropzone-registered strategies can reach the gauntlet with a
                # robustness-only metrics blob: registration never stamps performance
                # metrics, and the artifact-driven quick_screen->gauntlet fast-path
                # (_reconcile_stage_after_validation) skips the sweep that would.
                # The paper gate then fails closed with "no trade-count metric"
                # despite every artifact being green (S07680/S07681/S07689/S07678,
                # 2026-07-17). Mirror the confirmation-step backfill
                # (gauntlet.tasks.run_confirmation_backtest): promote the latest
                # plain-backtest metrics as the performance base, existing keys
                # winning so validation bookkeeping is never erased.
                from forven.policy import _resolve_full_sample_trade_count

                if _resolve_full_sample_trade_count(metrics) is None:
                    backfill = _latest_plain_backtest_metrics(conn, strategy_id)
                    if backfill:
                        merged = dict(backfill)
                        merged.update(metrics)
                        metrics = merged
                metrics["composite_robustness_score"] = score
                metrics["robustness_tests_passed"] = passed
                metrics["robustness_tests_total"] = canonical_total
                metrics["robustness_avg_margin"] = round(avg_margin, 4)
                # Keep the legacy 0-1 / 0-100 forms in lockstep with the authoritative
                # composite so the promotion gate's fallback `or`-chain can never
                # resurrect a stale value from a prior (better) run.
                metrics["robustness_score"] = score
                metrics["robustness"] = round(score / 100.0, 4)
                conn.execute("UPDATE strategies SET metrics=? WHERE id=?", (json.dumps(metrics), strategy_id))
                log.info(
                    "Robustness score updated for %s: %d/%d tests passed = %.1f/100",
                    strategy_id, passed, total, score,
                )
    except Exception as exc:
        log.warning("Failed to recalculate robustness score for %s: %s", strategy_id, exc)


def _latest_plain_backtest_metrics(conn, strategy_id: str) -> dict:
    """Latest plain-backtest metrics blob that carries a usable trade count.

    Prefers rows on the strategy's stored timeframe (a probing run at another
    TF must not become the canonical sample), falling back to any timeframe.
    Returns {} when no candidate row has a trade-count signal.
    """
    from forven.policy import _resolve_full_sample_trade_count
    from forven.transition_evidence import VISIBLE_BASELINE_SQL, is_nonresult_validation_row, result_object

    strat = conn.execute(
        "SELECT timeframe FROM strategies WHERE id = ?", (strategy_id,)
    ).fetchone()
    strat_tf = str((strat["timeframe"] if strat else "") or "").strip().lower()

    rows = conn.execute(
        f"""SELECT metrics_json, config_json, timeframe FROM backtest_results br
            WHERE br.strategy_id=? AND {VISIBLE_BASELINE_SQL}
            ORDER BY julianday(created_at) DESC, created_at DESC, br.rowid DESC""",
        (strategy_id,),
    )
    fallback: dict = {}
    for row in rows:
        candidate = result_object(row["metrics_json"])
        config = result_object(row["config_json"])
        if not candidate or config is None or is_nonresult_validation_row(candidate, config):
            continue
        if _resolve_full_sample_trade_count(candidate) is None:
            continue
        row_tf = str(row["timeframe"] or "").strip().lower()
        if strat_tf and row_tf == strat_tf:
            return candidate
        if not fallback:
            fallback = candidate
    return fallback


def _canonicalize_required_validation_type(name: object) -> str:
    from forven.policy import _canonicalize_gauntlet_verdict_test

    return _canonicalize_gauntlet_verdict_test(name)


def _collect_succeeded_validation_types(strategy_id: str) -> set[str]:
    from forven.db import get_db
    from forven.policy import load_pipeline_config
    from forven.transition_evidence import is_nonresult_validation_row, result_object, validation_artifacts

    current_hash = _current_params_hash(strategy_id)
    with get_db() as conn:
        rows = validation_artifacts(conn, strategy_id, current_hash)
    from forven.policy import is_nonresult_wfa_row, validation_staleness

    gauntlet_cfg = load_pipeline_config().get("gauntlet", {})
    min_trades = int(gauntlet_cfg.get("min_trades", 10) or 10)
    seen: set[str] = set()
    passed_types: set[str] = set()
    for row, config in rows:
        rt = _canonicalize_required_validation_type(row["result_type"])
        if not rt or rt in seen:
            continue
        metrics = result_object(row["metrics_json"])
        if metrics is None:
            continue
        # Non-result rows must not CLAIM the type: a newer errored/0-fold re-run
        # would otherwise hide an older genuine PASS from the auto-promotion
        # reconcile (same skip semantics as the paper-gate extractor).
        if is_nonresult_validation_row(metrics, config):
            continue
        if rt == "walk_forward" and is_nonresult_wfa_row(metrics):
            continue
        seen.add(rt)
        if any(validation_staleness(row, config).values()):
            continue
        passed_result, _reason = _validation_row_passed(
            rt,
            metrics,
            config,
            min_trades=min_trades,
        )
        if passed_result:
            passed_types.add(rt)
    return passed_types


def _has_paper_readiness_artifacts(strategy_id: str) -> bool:
    from forven.db import get_db
    from forven.policy import load_pipeline_config
    from forven.transition_evidence import VISIBLE_EVIDENCE_SQL, is_nonresult_validation_row, result_object

    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT result_type, metrics_json, config_json
            FROM backtest_results br
            WHERE strategy_id = ?
              AND {VISIBLE_EVIDENCE_SQL}
              AND LOWER(TRIM(COALESCE(result_type, ''))) IN ('optimization', 'walk_forward')
            ORDER BY julianday(created_at) DESC, created_at DESC, br.rowid DESC
            """,
            (strategy_id,),
        ).fetchall()
    if not rows:
        return False

    from forven.policy import is_nonresult_wfa_row

    gauntlet_cfg = load_pipeline_config().get("gauntlet", {})
    min_trades = int(gauntlet_cfg.get("min_trades", 10) or 10)
    seen: set[str] = set()
    for row in rows:
        rt = _canonicalize_required_validation_type(row["result_type"])
        if rt in seen:
            continue
        metrics = result_object(row["metrics_json"])
        config = result_object(row["config_json"])
        if metrics is None or config is None:
            continue
        # Same skip-don't-claim rule as the paper-gate extractor: an errored or
        # 0-fold re-run must not hide an older genuine artifact.
        if is_nonresult_validation_row(metrics, config):
            continue
        if rt == "walk_forward" and is_nonresult_wfa_row(metrics):
            continue
        seen.add(rt)
        if rt == "walk_forward":
            passed_result, _reason = _validation_row_passed(
                rt,
                metrics,
                config,
                min_trades=min_trades,
            )
            if passed_result:
                return True
        elif rt == "optimization" and _optimization_artifact_valid(metrics, config):
            return True
    return False


def _reconcile_stage_after_validation(strategy_id: str) -> None:
    from forven.brain import transition_stage
    from forven.db import get_db
    from forven.candidate_review import fallback_promotion_token
    from forven.policy import _required_battery, load_pipeline_config
    from forven.util import normalize_stage

    def candidate(stage: str) -> dict | None:
        with get_db() as conn:
            conn.execute("BEGIN")
            token = fallback_promotion_token(conn, strategy_id, stage)
        return {"expected_stage": stage, "fallback_promotion": token} if token else None

    if evidence := candidate("quick_screen"):
        transition = transition_stage(
            strategy_id=strategy_id,
            target_stage="gauntlet",
            reason="Robustness artifacts persisted; re-checking gauntlet entry",
            actor="validation_reconciliation",
            evidence=evidence,
        )
        if (normalize_stage(transition.get("to")) != "gauntlet" or transition.get("blocked_reason")
                or transition.get("reason_code") == "concurrent_idempotent"):
            return

    evidence = candidate("gauntlet")
    if not evidence:
        return

    if not _has_paper_readiness_artifacts(strategy_id):
        return

    pipeline_config = load_pipeline_config()
    gauntlet_cfg = pipeline_config.get("gauntlet", {})
    required_tests = _required_battery(gauntlet_cfg)
    available_tests = _collect_succeeded_validation_types(strategy_id)
    if required_tests and not required_tests.issubset(available_tests):
        return

    # The lifecycle rechecks the token before the gate (which can spend a
    # held-back test) and again under the writer lock. Never run it twice.
    transition_stage(
        strategy_id=strategy_id,
        target_stage="paper",
        reason="Robustness artifacts persisted; re-checking paper readiness",
        actor="validation_reconciliation",
        evidence=evidence,
    )


def _validation_params_hash(raw: object, result_type: str) -> str | None:
    """A built-in with no overrides has the same one-shot identity as an empty object."""
    from forven.util import params_fingerprint

    if result_type == "holdout":
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            raw = {}
        elif isinstance(raw, str):
            raw = _parse_json_blob(raw, None)
        if not isinstance(raw, dict):
            return None  # Malformed input is not an implicit default.
    return params_fingerprint(raw)


def _current_params_hash(strategy_id: object, *, result_type: str = "") -> str | None:
    """Fingerprint of the strategy's CURRENT default params.

    Stamped into each validation row's config at submission — the moment the
    runners read the params they validate — so the gauntlet status can flag a
    result as STALE once those params change.
    """
    clean = str(strategy_id or "").strip()
    if not clean:
        return None
    try:
        from forven.db import get_db

        with get_db() as conn:
            row = conn.execute("SELECT params FROM strategies WHERE id = ?", (clean,)).fetchone()
        if not row:
            return None
        return _validation_params_hash(row["params"], result_type)
    except Exception:
        return None


def _run_inline_result(
    *,
    result_type: str,
    context: dict,
    request_payload: dict,
    runner,
    source: str = "user",
) -> dict:
    from forven.api_core import _now
    from forven.gauntlet.worker import process_owner
    from forven.strategies.identity import strategy_source_identity

    if source == "user":
        try:
            from forven.db import set_user_active
            set_user_active()
        except Exception:
            pass

    result_id = _make_result_id(result_type)
    job_id = _make_job_id(result_type)
    submitted_at = _now()
    config = {
        "job_id": job_id,
        "status": "running",
        "source": source,
        **process_owner(),
        "baseline_result_id": context.get("baseline_result_id"),
        "request": request_payload,
        "submitted_at": submitted_at,
        "completed_at": None,
        "error": None,
        "start_date": context.get("start_date"),
        "end_date": context.get("end_date"),
        "params_hash": _current_params_hash(context.get("strategy_id"), result_type=result_type),
        "execution_identity": strategy_source_identity(str(context.get("strategy_id") or "")),
    }
    if source == "gauntlet":
        from forven.gauntlet.worker import current_attempt

        config["gauntlet_attempt"] = current_attempt()
    _persist_placeholder_result(
        result_id=result_id,
        strategy_id=context["strategy_id"],
        result_type=result_type,
        symbol=str(context.get("symbol") or ""),
        timeframe=str(context.get("timeframe") or "1h"),
        start_date=context.get("start_date"),
        end_date=context.get("end_date"),
        config=config,
    )

    started_perf = time.perf_counter()
    try:
        result = runner()
        completed_at = _now()
        elapsed_ms = (time.perf_counter() - started_perf) * 1000.0
        accepted = _update_result_row(
            result_id=result_id, job_id=job_id,
            status="succeeded",
            metrics=_compact_result_for_storage(result_type, result),
            config_updates={
                "completed_at": completed_at,
                "error": None,
                "start_date": result.get("start_date") or context.get("start_date"),
                "end_date": result.get("end_date") or context.get("end_date"),
            },
        )
        if not accepted:
            raise HTTPException(409, "Validation was cancelled or superseded. Review the current evidence before retrying.")
        _write_payload_artifact(result_id, job_id, result)
        _log_robustness_finalized(
            strategy_id=context["strategy_id"],
            result_type=result_type,
            result_id=result_id,
            result=result if isinstance(result, dict) else {},
            elapsed_ms=elapsed_ms,
        )
        _recalculate_robustness_score(context["strategy_id"])
        if source != "gauntlet":
            _reconcile_stage_after_validation(context["strategy_id"])
        from forven.util import sanitize_json_floats
        response = dict(result)
        response["persisted_result_id"] = result_id
        response["job_id"] = job_id
        return sanitize_json_floats(response)
    except HTTPException as exc:
        completed_at = _now()
        _update_result_row(
            result_id=result_id, job_id=job_id,
            status="failed",
            metrics={"error": str(exc.detail)},
            config_updates={"completed_at": completed_at, "error": str(exc.detail)},
        )
        raise
    except Exception as exc:
        completed_at = _now()
        _update_result_row(
            result_id=result_id, job_id=job_id,
            status="failed",
            metrics={"error": str(exc)},
            config_updates={"completed_at": completed_at, "error": str(exc)},
        )
        raise HTTPException(500, f"{result_type} analysis failed: {exc}") from exc


def _has_late_validation(strategy_id: str, kind: str, workers: int) -> bool:
    """Called under _robustness_lock at reservation and before queued work starts."""
    for thread in tuple(_late_workers):
        if not thread.is_alive():
            del _late_workers[thread]
    return len(_late_workers) >= workers or (strategy_id, kind) in _late_workers.values()


def _reserve_validation(source: str, strategy_id: str, kind: str) -> Callable[[], None]:
    """Reserve before creating a result. No database writes run under the admission lock."""
    global _robustness_system_running, _robustness_user_running

    is_user = source == "user"
    workers = _robustness_executor_workers()
    with _robustness_lock:
        if _has_late_validation(strategy_id, kind, workers):
            raise HTTPException(503, "A timed-out validation is still stopping. Wait before retrying.")
        # Keep at least one slot usable by one-shot holdouts on small installs.
        if not is_user and _robustness_system_running >= max(1, workers - _ROBUSTNESS_USER_RESERVED_SLOTS):
            raise HTTPException(503, "Robustness executor busy. Wait for the current validation to finish.")
        if is_user:
            _robustness_user_running += 1
        else:
            _robustness_system_running += 1
    released = False

    def release() -> None:
        global _robustness_system_running, _robustness_user_running
        nonlocal released
        with _robustness_lock:
            if released:
                return
            released = True
            if is_user:
                _robustness_user_running -= 1
            else:
                _robustness_system_running -= 1

    return release


def _submit_result(
    *,
    result_type: str,
    context: dict,
    request_payload: dict,
    runner: Callable[[], dict],
    source: str = "user",
) -> dict:
    release = _reserve_validation(source, context["strategy_id"], result_type)
    try:
        return _enqueue_result(
            result_type=result_type, context=context, request_payload=request_payload,
            runner=runner, source=source, release=release,
        )
    except Exception:
        release()
        raise


def _enqueue_result(
    *,
    result_type: str,
    context: dict,
    request_payload: dict,
    runner: Callable[[], dict],
    source: str,
    release: Callable[[], None],
) -> dict:
    from forven.api_core import _now
    from forven.gauntlet.worker import process_owner
    from forven.strategies.identity import strategy_source_identity

    result_id = _make_result_id(result_type)
    job_id = _make_job_id(result_type)
    submitted_at = _now()
    config = {
        "job_id": job_id,
        "status": "running",
        "source": source,
        **process_owner(),
        "baseline_result_id": context.get("baseline_result_id"),
        "request": request_payload,
        "submitted_at": submitted_at,
        "completed_at": None,
        "error": None,
        "start_date": context.get("start_date"),
        "end_date": context.get("end_date"),
        "strategy_id": context.get("strategy_id"),
        "symbol": context.get("symbol"),
        "timeframe": context.get("timeframe"),
        "params_hash": _current_params_hash(context.get("strategy_id"), result_type=result_type),
        "execution_identity": strategy_source_identity(str(context.get("strategy_id") or "")),
    }
    _persist_placeholder_result(
        result_id=result_id,
        strategy_id=context["strategy_id"],
        result_type=result_type,
        symbol=str(context.get("symbol") or ""),
        timeframe=str(context.get("timeframe") or "1h"),
        start_date=context.get("start_date"),
        end_date=context.get("end_date"),
        config=config,
    )

    def _background() -> None:
        from forven.api_core import _now

        timeout_secs = _robustness_timeout_seconds()
        result_holder: list = []
        error_holder: list = []
        started_perf = time.perf_counter()

        def _run_with_timeout() -> None:
            from forven.work_budget import work_budget

            try:
                started = time.monotonic()
                deadline = started + timeout_secs
                # Keep the cooperative deadline within the executor's join budget
                # even when the addition rounds up and the clock hasn't ticked.
                if deadline - started > timeout_secs:
                    deadline = math.nextafter(deadline, started)
                with work_budget(deadline):
                    result_holder.append(runner())
            except Exception as exc:
                error_holder.append(exc)

        worker = threading.Thread(target=_run_with_timeout, daemon=True)
        worker.start()
        worker.join(timeout=timeout_secs)

        if worker.is_alive():
            log.error(
                "Robustness %s timed out after %ds for %s",
                result_type, timeout_secs, context.get("strategy_id"),
            )
            try:
                _update_result_row(
                    result_id=result_id, job_id=job_id,
                    status="failed",
                    metrics={"error": f"Timed out after {timeout_secs}s"},
                    config_updates={"completed_at": _now(), "error": f"Timed out after {timeout_secs}s"},
                )
            except Exception as update_exc:
                log.exception("Failed to update timed-out result %s: %s", result_id, update_exc)
            # A Python thread cannot be killed safely. It has no publication
            # path. Never leave an executor thread blocked on an unbounded join,
            # and keep a late runner from being duplicated while it winds down.
            with _robustness_lock:
                _late_workers[worker] = (context["strategy_id"], result_type)
            return

        if error_holder:
            exc = error_holder[0]
            try:
                if isinstance(exc, HTTPException):
                    _update_result_row(
                        result_id=result_id, job_id=job_id,
                        status="failed",
                        metrics={"error": str(exc.detail)},
                        config_updates={"completed_at": _now(), "error": str(exc.detail)},
                    )
                else:
                    log.exception("Robustness %s failed for %s: %s", result_type, context.get("strategy_id"), exc)
                    _update_result_row(
                        result_id=result_id, job_id=job_id,
                        status="failed",
                        metrics={"error": str(exc)},
                        config_updates={"completed_at": _now(), "error": str(exc)},
                    )
            except Exception as update_exc:
                log.exception("Failed to update errored result %s: %s", result_id, update_exc)
            return

        if not result_holder:
            try:
                _update_result_row(
                    result_id=result_id, job_id=job_id,
                    status="failed",
                    metrics={"error": "Runner returned no result"},
                    config_updates={"completed_at": _now(), "error": "Runner returned no result"},
                )
            except Exception as update_exc:
                log.exception("Failed to update empty result %s: %s", result_id, update_exc)
            return

        try:
            result = result_holder[0]
            elapsed_ms = (time.perf_counter() - started_perf) * 1000.0
            accepted = _update_result_row(
                result_id=result_id, job_id=job_id,
                status="succeeded",
                metrics=_compact_result_for_storage(result_type, result),
                config_updates={
                    "completed_at": _now(),
                    "error": None,
                    "start_date": result.get("start_date") or context.get("start_date"),
                    "end_date": result.get("end_date") or context.get("end_date"),
                },
            )
            if not accepted:
                return
            _write_payload_artifact(result_id, job_id, result)
            _log_robustness_finalized(
                strategy_id=context["strategy_id"],
                result_type=result_type,
                result_id=result_id,
                result=result if isinstance(result, dict) else {},
                elapsed_ms=elapsed_ms,
            )
            _recalculate_robustness_score(context["strategy_id"])
            _reconcile_stage_after_validation(context["strategy_id"])
        except Exception as exc:
            log.exception("Robustness %s post-processing failed: %s", result_type, exc)
            _update_result_row(
                result_id=result_id, job_id=job_id,
                status="failed",
                metrics={"error": str(exc)},
                config_updates={"completed_at": _now(), "error": str(exc)},
            )

    def _close_unstarted(message: str, *, status: str = "failed") -> None:
        _update_result_row(
            result_id=result_id, job_id=job_id, status=status, metrics={"error": message},
            config_updates={"completed_at": _now(), "error": message},
        )

    def _tracked_background() -> None:
        try:
            workers = _robustness_executor_workers()
            with _robustness_lock:
                late = _has_late_validation(context["strategy_id"], result_type, workers)
            if late:
                _close_unstarted("robustness executor waiting for a timed-out validation to stop")
                return
            _background()
        except Exception as exc:
            log.exception("Robustness worker failed for %s", result_id)
            _close_unstarted(f"robustness executor failed to start: {exc}")
        finally:
            release()

    def _cancelled(future: Future[None]) -> None:
        if future.cancelled():
            release()
            _close_unstarted("robustness executor cancelled before execution", status="cancelled")

    try:
        future = _ROBUSTNESS_EXECUTOR.submit(_tracked_background)
    except Exception as exc:
        _close_unstarted(f"robustness executor unavailable: {exc}")
        raise HTTPException(status_code=503, detail="Robustness executor unavailable. Retry shortly.") from exc
    if callable(getattr(future, "add_done_callback", None)):
        future.add_done_callback(_cancelled)

    if source == "user":
        try:
            from forven.db import set_user_active
            set_user_active()
        except Exception:
            pass

    return {"job_id": job_id, "status": "running", "result_id": result_id}


# ---------------------------------------------------------------------------
# Public entry points — the ONLY thing callers outside this module should use.
#
# ARCH-03: before the split, running the validation suite meant importing
# forven.routers.robustness and calling a decorated FastAPI endpoint, so the
# gauntlet (gauntlet/tasks.py) and the evolution loop both depended on the web
# layer. The HTTP endpoints now delegate straight to these and add nothing, so
# an HTTP request and an autonomous gauntlet step run the same code path.
#
# Each accepts either the typed body from forven.robustness.models or plain
# keyword arguments, so a caller that would rather not touch pydantic doesn't
# have to.
#
# ``*_inline`` runs the analysis on the calling thread and returns the result.
# ``*_submit`` hands it to the background executor and returns a job handle.
# ---------------------------------------------------------------------------


def run_walk_forward_inline(body: WalkForwardBody | None = None, *, source: str = "user", **kwargs) -> dict:
    """Run walk-forward analysis now; persist the artifact; return the result."""
    body = body if body is not None else WalkForwardBody(**kwargs)
    return _run_inline_result(
        source=source,
        result_type="walk_forward",
        context=_prepare_walk_forward_context(body),
        request_payload=_model_to_dict(body),
        runner=lambda: _run_walk_forward_analysis(body),
    )


def run_walk_forward_submit(body: WalkForwardBody | None = None, **kwargs) -> dict:
    """Queue walk-forward analysis on the background executor."""
    body = body if body is not None else WalkForwardBody(**kwargs)
    return _submit_result(
        result_type="walk_forward",
        context=_prepare_walk_forward_context(body),
        request_payload=_model_to_dict(body),
        runner=lambda: _run_walk_forward_analysis(body),
    )


def run_monte_carlo_inline(body: MonteCarloBody | None = None, *, source: str = "user", **kwargs) -> dict:
    """Run the Monte Carlo bootstrap now; persist the artifact; return the result."""
    body = body if body is not None else MonteCarloBody(**kwargs)
    return _run_inline_result(
        source=source,
        result_type="monte_carlo",
        context=_prepare_monte_carlo_context(body),
        request_payload=_model_to_dict(body),
        runner=lambda: _run_monte_carlo_analysis(body),
    )


def run_monte_carlo_submit(body: MonteCarloBody | None = None, **kwargs) -> dict:
    """Queue the Monte Carlo bootstrap on the background executor."""
    body = body if body is not None else MonteCarloBody(**kwargs)
    return _submit_result(
        result_type="monte_carlo",
        context=_prepare_monte_carlo_context(body),
        request_payload=_model_to_dict(body),
        runner=lambda: _run_monte_carlo_analysis(body),
    )


def run_param_jitter_inline(body: ParamJitterBody | None = None, *, source: str = "user", **kwargs) -> dict:
    """Run the parameter-jitter sweep now; persist the artifact; return the result."""
    body = body if body is not None else ParamJitterBody(**kwargs)
    return _run_inline_result(
        source=source,
        result_type="param_jitter",
        context=_prepare_param_jitter_context(body),
        request_payload=_model_to_dict(body),
        # Inline/gauntlet path: size to what is left of the caller's work budget
        # (the gauntlet worker's step budget), else the inline default.
        runner=lambda: _run_param_jitter_analysis(body, outer_budget_s=_param_jitter_outer_budget_s()),
    )


def run_param_jitter_submit(body: ParamJitterBody | None = None, **kwargs) -> dict:
    """Queue the parameter-jitter sweep on the background executor."""
    body = body if body is not None else ParamJitterBody(**kwargs)
    return _submit_result(
        result_type="param_jitter",
        context=_prepare_param_jitter_context(body),
        request_payload=_model_to_dict(body),
        # Submit path: the worker receives the executor deadline (_robustness_timeout_seconds())
        # (600s default) with NO partial persistence, so cap the deadline below it.
        runner=lambda: _run_param_jitter_analysis(body, outer_budget_s=_robustness_timeout_seconds()),
    )


def run_cost_stress_inline(body: CostStressBody | None = None, *, source: str = "user", **kwargs) -> dict:
    """Run the cost-stress rerun now; persist the artifact; return the result."""
    body = body if body is not None else CostStressBody(**kwargs)
    return _run_inline_result(
        source=source,
        result_type="cost_stress",
        context=_prepare_cost_stress_context(body),
        request_payload=_model_to_dict(body),
        runner=lambda: _run_cost_stress_analysis(body),
    )


def run_cost_stress_submit(body: CostStressBody | None = None, **kwargs) -> dict:
    """Queue the cost-stress rerun on the background executor."""
    body = body if body is not None else CostStressBody(**kwargs)
    return _submit_result(
        result_type="cost_stress",
        context=_prepare_cost_stress_context(body),
        request_payload=_model_to_dict(body),
        runner=lambda: _run_cost_stress_analysis(body),
    )


def run_regime_split_inline(body: RegimeSplitBody | None = None, *, source: str = "user", **kwargs) -> dict:
    """Run the regime split now; persist the artifact; return the result."""
    body = body if body is not None else RegimeSplitBody(**kwargs)
    return _run_inline_result(
        source=source,
        result_type="regime_split",
        context=_prepare_regime_split_context(body),
        request_payload=_model_to_dict(body),
        runner=lambda: _run_regime_split_analysis(body),
    )


def run_regime_split_submit(body: RegimeSplitBody | None = None, **kwargs) -> dict:
    """Queue the regime split on the background executor."""
    body = body if body is not None else RegimeSplitBody(**kwargs)
    return _submit_result(
        result_type="regime_split",
        context=_prepare_regime_split_context(body),
        request_payload=_model_to_dict(body),
        runner=lambda: _run_regime_split_analysis(body),
    )


# ---------------------------------------------------------------------------
# Research holdout: the one-shot held-back test (rules in forven.research_holdout)
#
# Lives here, not in its own module: research reads, the paper gate and the
# workflow all reach it, and this module already runs and records the validation
# tests. A separate module importing the DB would join the import cycle that
# tests/test_finish_db_layering.py ratchets.
# ---------------------------------------------------------------------------


def holdout_settings() -> dict:
    from forven.research_contract import research_holdout_settings

    return research_holdout_settings()


def _holdout_family(row) -> str:
    from forven.strategy_diversity import infer_strategy_family

    # The strategy's type only: not mutable notes/metrics, so the family a shot
    # was counted under stays the family it is judged under; and not its name or
    # params, where an EMA trend filter put 250 unrelated paper strategies in one
    # "ema" budget. A type that names no known family is its own family:
    # "other" was a catch-all that made 400 unrelated strategies share 3 shots.
    keys = row.keys()
    runtime_type = str(row["runtime_type"] or "").strip() if "runtime_type" in keys else ""
    strategy_type = str(row["type"] or "").strip() if "type" in keys else ""
    family = infer_strategy_family(strategy_type, runtime_type)
    if family != "other":
        return family
    own = (runtime_type or strategy_type).lower()
    return f"type:{own}" if own else "other"


def holdout_rows(strategy_id: str) -> list[dict]:
    """Return the audit trail, including spent draws that are no longer visible."""
    from forven.db import get_db
    from forven.research_holdout import HOLDOUT_RESULT_TYPE

    with get_db() as conn:
        rows = conn.execute(
            """SELECT b.result_id, b.metrics_json, b.config_json, b.created_at, b.symbol, b.timeframe,
                      (NULLIF(TRIM(b.deleted_at), '') IS NOT NULL OR EXISTS
                       (SELECT 1 FROM backtest_result_trash t WHERE t.result_id=b.result_id)) AS hidden
               FROM backtest_results b
               WHERE b.strategy_id = ? AND b.result_type = ?
               ORDER BY julianday(b.created_at) DESC, b.rowid DESC""",
            (strategy_id, HOLDOUT_RESULT_TYPE),
        ).fetchall()
    records = []
    for row in rows:
        config = _parse_json_blob(row["config_json"], {})
        metrics = _parse_json_blob(row["metrics_json"], {})
        records.append({
            "result_id": row["result_id"], "created_at": row["created_at"],
            "symbol": row["symbol"], "timeframe": row["timeframe"], "hidden": bool(row["hidden"]),
            "config": config if isinstance(config, dict) else {},
            "metrics": metrics if isinstance(metrics, dict) else {},
        })
    return records


def _holdout_spent(config: dict) -> bool:
    return bool(config.get("holdout_spent")) or str(config.get("status") or "").lower() in {"running", "succeeded"}


def holdout_family_shots(family: str, cutoff, *, strategy_id: str | None = None) -> int:
    """Held-back tests spent (running or finished) by ``family`` under ``cutoff``."""
    from forven.db import get_db
    from forven.research_holdout import HOLDOUT_RESULT_TYPE, utc

    with get_db() as conn:
        rows = conn.execute(
            "SELECT strategy_id, config_json FROM backtest_results WHERE result_type = ?",
            (HOLDOUT_RESULT_TYPE,),
        ).fetchall()
        from forven.experiment_lineage import identities

        groups = identities(conn) if strategy_id else {}
        group = groups.get(strategy_id)
    spent = 0
    for row in rows:
        config = _parse_json_blob(row["config_json"], {})
        if not isinstance(config, dict) or not _holdout_spent(config):
            continue
        request = config.get("request") if isinstance(config.get("request"), dict) else {}
        related = group and (request.get("lineage") == group or groups.get(row["strategy_id"]) == group)
        if (request.get("family") == family or related) and utc(request.get("cutoff")) == cutoff:
            spent += 1
    return spent


def _holdout_review_reason(record: dict, strategy: dict, cfg: dict) -> str | None:
    """An unverified draw is spent. It supplies neither a PASS nor a merit strike."""
    from forven.data_provenance import is_stale_data_artifact
    from forven.engine_provenance import is_stale_engine_artifact
    from forven.research_holdout import utc, verdict
    from forven.strategies.identity import stale_source_identity

    config, metrics = record["config"], record["metrics"]
    request = config.get("request") if isinstance(config.get("request"), dict) else {}
    if record.get("hidden") is not False:
        return "The original test was removed from history."
    if config.get("holdout_spent"):
        return "The strategy changed before the test finished."
    if (request.get("strategy_id") not in (None, strategy["id"])
            or record["symbol"] != strategy["symbol"] or record["timeframe"] != strategy["timeframe"]):
        return "The recorded candidate, market or timeframe differs from the strategy."
    if is_stale_engine_artifact(config):
        return "The original test used a different backtest engine."
    identity = config.get("execution_identity")
    if identity and (
        not isinstance(identity, dict)
        or identity.get("runtime_type") != (strategy.get("runtime_type") or strategy.get("type"))
        or stale_source_identity(config)
    ):
        return "The original test used a different strategy implementation."
    if is_stale_data_artifact(config, record["symbol"], record["timeframe"]):
        return "The original market data has changed."
    if str(config.get("status")).lower() == "running":
        return None

    observed = str(metrics.get("verdict") or "").upper()
    if observed not in {"PASS", "FAIL"} or config.get("error") or metrics.get("error"):
        return "The original record has no usable verdict."
    if "cutoff" in metrics and (utc(metrics["cutoff"]) is None or utc(metrics["cutoff"]) != utc(request.get("cutoff"))):
        return "The recorded test period differs from the reservation."
    # Older summaries carried only an explicit PASS or FAIL. If measurements
    # exist, a contradictory or invalid sample cannot authorize promotion.
    if "out_of_sample" in metrics or "engine_version" in config:
        hurdle = metrics.get("baseline_hurdle")
        measured, _ = verdict(metrics, hurdle if isinstance(hurdle, dict) else {}, int(cfg["min_trades"]))
        if measured == "REVIEW" or (observed == "PASS" and measured != "PASS"):
            return "The recorded measurements do not support the verdict."
    return None


def _require_holdout_access() -> None:
    from forven.config import supervised_paper

    if supervised_paper():
        raise HTTPException(409, "This supervised paper session cannot run a new held-back test.")


def holdout_state(
    strategy_id: str, settings: dict | None = None, *, check_budget: bool = True
) -> dict:
    """Where a strategy stands with its held-back test, without changing anything.

    ``state`` is one of: off, exempt, pass, fail, running, missing,
    budget_exhausted, errored, review, configuration_hold, read_only. Set ``check_budget=False`` when the caller only
    needs the strategy's own verdict (e.g. retirement sweeps) and does not care
    whether an unspent shot is blocked by the family budget.
    """
    from forven.config import supervised_paper
    from forven.research_holdout import MAX_ATTEMPTS, HoldoutConfigurationError, is_contaminated, protected_cutoff

    cfg = settings if settings is not None else holdout_settings()
    try:
        cutoff = protected_cutoff(cfg)
    except HoldoutConfigurationError as exc:
        return {"state": "configuration_hold", "reason": str(exc)}
    if cutoff is None or cfg.get("paper_mode") == "off":
        return {"state": "off"}
    try:
        row = _load_strategy_row(strategy_id)
    except HTTPException:
        return {"state": "off"}
    if is_contaminated(dict(row), cfg):
        return {"state": "exempt", "reason": "created before the research holdout was established"}
    params_hash = _validation_params_hash(row["params"], "holdout")
    if not params_hash:
        return {"state": "review", "reason": "The strategy has no verifiable parameter identity."}
    attempts = []
    for record in holdout_rows(strategy_id):
        config = record["config"]
        if not config.get("params_hash"):
            return {"state": "review", "reason": "A prior test has no verifiable parameter identity.",
                    "result_id": record["result_id"]}
        if config["params_hash"] != params_hash:
            continue
        status = str(config.get("status") or "").lower()
        if status in {"cancelled", "canceled"}:
            return {"state": "review", "reason": "The held-back test was cancelled.", "result_id": record["result_id"]}
        if status == "failed" and str(config.get("error") or "").startswith("robustness executor"):
            continue  # Refused at admission, never touched the data.
        attempts.append(record)
    draws = [r for r in attempts if _holdout_spent(r["config"])]
    if len(draws) > 1:
        return {"state": "review", "reason": "More than one draw was recorded for these parameters."}
    if draws:
        record = draws[0]
        result_id = record["result_id"]
        issue = _holdout_review_reason(record, dict(row), cfg)
        if issue:
            return {"state": "review", "reason": issue, "result_id": result_id}
        if str(record["config"].get("status")).lower() == "running":
            return {"state": "running", "result_id": result_id}
        reasons = record["metrics"].get("verdict_reasons")
        return {
            "state": record["metrics"]["verdict"].lower(),
            "result_id": result_id,
            "reasons": [str(reason) for reason in reasons] if isinstance(reasons, list) else [],
        }
    if any(str(r["config"].get("status")).lower() not in {"error", "failed"} for r in attempts):
        return {"state": "review", "reason": "A prior test has no verifiable completion status."}
    if len(attempts) >= MAX_ATTEMPTS:
        return {"state": "errored", "attempts": len(attempts)}
    family = _holdout_family(row)
    limit = int(cfg.get("max_family_shots") or 0)
    if check_budget and limit and holdout_family_shots(family, cutoff, strategy_id=strategy_id) >= limit:
        return {"state": "budget_exhausted", "family": family, "limit": limit}
    # A clean trial has no record of draws made by the source installation.
    # Keep real verdicts above visible and never interpret an empty ledger as permission.
    if supervised_paper():
        return {"state": "read_only", "family": family}
    return {"state": "missing", "family": family}


def ensure_holdout(strategy_id: str, *, source: str = "system") -> dict:
    """Submit the held-back test when a clean candidate still needs its one shot."""
    from filelock import FileLock, Timeout

    from forven.db import FORVEN_DB

    # Both the runtime and API process can reach this function. Serialize the
    # family-budget check through the durable reservation, never the evaluation.
    try:
        # Leave room for the other writer's SQLite commit on a busy host.
        # A stalled owner still returns a bounded, retryable 503.
        with FileLock(str(FORVEN_DB) + ".holdout.lock", timeout=1.0):
            state = holdout_state(strategy_id)
            if state["state"] != "missing":
                return state
            handle = run_holdout_submit(strategy_id, source=source)
    except Timeout as exc:
        raise HTTPException(503, "Another process is reserving a held-back test. Check again shortly.") from exc
    return {"state": "running", "result_id": handle.get("result_id"), "submitted": True}


def holdout_gate_reason(
    strategy_id: str, *, submit: bool = False, stage: str = "paper"
) -> tuple[str, str] | None:
    """(message, reason_code) when the enforcing gate that runs the held-back test must hold or reject.

    ``stage`` names the hop that runs it: "paper" (gauntlet->paper, the strict
    paper door) or "live" (paper->live, the default since the 2026-10 gate plan).
    The gate checks this LAST, so a missing test here means every other check
    for that hop passed: with ``submit`` (any non-dry-run evaluation) the one
    shot is spent now, whichever path is promoting.
    """
    from forven.research_holdout import gate_message

    cfg = holdout_settings()
    state = holdout_state(strategy_id, cfg)
    if submit and state["state"] == "missing":
        try:
            state = ensure_holdout(strategy_id)
        except Exception as exc:  # noqa: BLE001 — still missing, so the gate still holds
            log.warning("Held-back test submission failed for %s: %s", strategy_id, exc)
    if state["state"] != "configuration_hold" and cfg.get("paper_mode") != "enforce":
        return None
    return gate_message(state, stage=stage)


def holdout_summary(strategy_id: str) -> dict:
    """Cutoff, settings and this strategy's held-back test state plus latest result.

    JSON-safe: a held-back result can carry an infinite profit factor (no losing
    trade) or a NaN ratio, which the JSON response rejects with HTTP 500.
    """
    from forven.paper_door import holdout_at_paper
    from forven.policy import load_pipeline_config
    from forven.research_holdout import current_cutoff
    from forven.util import sanitize_json_floats

    cfg = holdout_settings()
    state = holdout_state(strategy_id, cfg)
    cutoff = None if state["state"] == "configuration_hold" else current_cutoff(cfg)
    latest = None
    if state.get("result_id") and state["state"] in {"pass", "fail"}:
        # Only a completed, visible draw may be disclosed. A concurrent
        # removal or status update between these reads also invalidates the
        # previously computed reasons, which can themselves contain metrics.
        for record in holdout_rows(strategy_id):
            if (
                record["result_id"] == state["result_id"]
                and record.get("hidden") is False
                and str(record["config"].get("status")).lower() == "succeeded"
                and str(record["metrics"].get("verdict")).lower() == state["state"]
            ):
                latest = {
                    "result_id": record["result_id"],
                    "status": record["config"].get("status"),
                    "created_at": record["created_at"],
                    "result": record["metrics"],
                }
                break
        if latest is None:
            state = {
                "state": "review", "result_id": state["result_id"],
                "reason": "The original test changed or is no longer visible. Review its history.",
            }
    return sanitize_json_floats({
        "enabled": bool(cfg.get("enabled")),
        "cutoff": cutoff.isoformat() if cutoff is not None else None,
        "roll": cfg.get("roll"),
        "paper_mode": cfg.get("paper_mode"),
        "holdout_stage": "paper" if holdout_at_paper(load_pipeline_config()) else "live",
        "established_at": cfg.get("established_at") or None,
        "max_family_shots": cfg.get("max_family_shots"),
        **state,
        "latest": latest,
    })


def _holdout_reservation(row: dict, cutoff: pd.Timestamp) -> tuple:
    """Inputs that may change between admitting a draw and opening the sealed period."""
    params_hash = _validation_params_hash(row["params"], "holdout")
    if not params_hash:
        raise HTTPException(409, "The held-back test requires verifiable strategy parameters.")
    return (params_hash, row["symbol"], row["timeframe"], row["type"], row["runtime_type"], cutoff)


def _submission_cutoff(settings: dict) -> pd.Timestamp:
    from forven.research_holdout import HoldoutConfigurationError, protected_cutoff

    try:
        cutoff = protected_cutoff(settings)
    except HoldoutConfigurationError as exc:
        raise HTTPException(409, str(exc)) from exc
    if cutoff is None or settings.get("paper_mode") == "off":
        raise HTTPException(400, "Research holdout is not enabled")
    return cutoff


def _run_holdout_analysis(strategy_id: str, *, reservation: tuple | None = None) -> dict:
    """The one-shot test: a walk-forward whose OOS fold is the held-back period."""
    from forven.baseline_hurdle import evaluate_baseline_hurdle
    from forven.policy import load_pipeline_config
    from forven.research_holdout import (
        CONTEXT_DAYS,
        MAX_EVAL_BARS,
        MIN_CONTEXT_BARS,
        unsealed,
        verdict,
    )
    from forven.strategies.backtest import _hours_per_bar, load_backtest_candles, walk_forward
    from forven.strategies.registry import discover

    _require_holdout_access()
    cfg = holdout_settings()
    cutoff = _submission_cutoff(cfg)
    row = _load_strategy_row(strategy_id)
    if reservation is not None and reservation != _holdout_reservation(row, cutoff):
        raise HTTPException(409, "The held-back reservation changed. Verify the market, parameters and cutoff.")
    discover()
    strategy_type, params = _extract_strategy_info(row)
    symbol = str(row["symbol"] or "")
    timeframe = str(row["timeframe"] or params.get("timeframe") or "1h")
    now = pd.Timestamp.now(tz="UTC").floor("h")
    bar_hours = max(_hours_per_bar(timeframe), 1e-9)
    holdout_bars = int((now - cutoff).total_seconds() / 3600 / bar_hours)
    context_bars = min(int(CONTEXT_DAYS * 24 / bar_hours), MAX_EVAL_BARS - holdout_bars)
    if context_bars < MIN_CONTEXT_BARS:
        raise HTTPException(400, f"{timeframe} bars are too fine for a {holdout_bars}-bar held-back test")
    start = cutoff - pd.Timedelta(hours=context_bars * bar_hours)

    with unsealed():
        frame = load_backtest_candles(
            asset=symbol, timeframe=timeframe, start_date=start.isoformat(), end_date=now.isoformat()
        )
        index = pd.DatetimeIndex(pd.to_datetime(frame.index, utc=True, errors="coerce"))
        before = int((index < cutoff).sum())
        if before < MIN_CONTEXT_BARS or before >= len(index):
            raise HTTPException(400, "Not enough data on both sides of the holdout cutoff")
        walk_params = dict(params)
        walk_params["timeframe"] = timeframe
        # walk_forward loads this same frame (same dates, 210-bar warm-up), so the
        # split lands on the cutoff and the one OOS fold is the held-back period.
        result = walk_forward(
            strategy_id=strategy_id,
            asset=symbol,
            strategy_type=strategy_type,
            params=walk_params,
            n_splits=1,
            in_sample_pct=before / len(index),
            start_date=start.isoformat(),
            end_date=now.isoformat(),
            timeframe=timeframe,
        )
    if not isinstance(result, dict) or result.get("error"):
        raise HTTPException(400, str((result or {}).get("error") or "held-back walk-forward failed"))
    splits = result.get("splits") if isinstance(result.get("splits"), list) else []
    if not splits:
        raise HTTPException(400, "held-back walk-forward produced no fold")
    hurdle = evaluate_baseline_hurdle(result.get("baseline_hurdle"), load_pipeline_config().get("gauntlet", {}))
    outcome, reasons = verdict(splits[-1], hurdle, int(cfg["min_trades"]))
    fold = splits[-1]
    family = _holdout_family(row)
    return {
        "verdict": outcome,
        "verdict_reasons": reasons,
        "cutoff": cutoff.isoformat(),
        "held_back": {
            "start": (fold.get("date_range") or {}).get("split_at"),
            "end": (fold.get("date_range") or {}).get("end"),
            "bars": fold.get("oos_bars"),
        },
        "out_of_sample": fold.get("out_of_sample") or {},
        "baseline_hurdle": hurdle,
        "family": family,
        "family_shot": holdout_family_shots(family, cutoff, strategy_id=strategy_id),
        "symbol": symbol,
        "timeframe": timeframe,
        "start_date": result.get("start_date"),
        "end_date": result.get("end_date"),
    }


def run_holdout_submit(strategy_id: str, *, source: str = "system") -> dict:
    """Queue a candidate's one-shot held-back test.

    The request stamps the family and cutoff so shots can be counted per family
    per cutoff; _submit_result stamps params_hash, which makes the shot one per
    params. Callers should go through ensure_holdout, which refuses a second shot.
    """
    from forven.research_holdout import HOLDOUT_RESULT_TYPE

    _require_holdout_access()
    cutoff = _submission_cutoff(holdout_settings())
    row = _load_strategy_row(strategy_id)
    reservation = _holdout_reservation(row, cutoff)
    from forven.db import get_db
    from forven.experiment_lineage import identities

    with get_db() as conn:
        lineage = identities(conn).get(strategy_id)
    return _submit_result(
        result_type=HOLDOUT_RESULT_TYPE,
        context={
            "strategy_id": strategy_id,
            "symbol": row["symbol"],
            "timeframe": row["timeframe"],
            "start_date": cutoff.isoformat(),
            "end_date": None,
            "baseline_result_id": None,
        },
        request_payload={"strategy_id": strategy_id, "cutoff": cutoff.isoformat(), "family": _holdout_family(row),
                         **({"lineage": lineage} if lineage else {})},
        runner=lambda: _run_holdout_analysis(strategy_id, reservation=reservation),
        source=source,
    )
