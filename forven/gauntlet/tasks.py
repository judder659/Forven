from __future__ import annotations

import json
import logging
import math
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException

from forven import quick_screen_rule
from forven.engine_provenance import artifact_engine_version
from forven.gauntlet.engine import RETRYABLE_BLOCK_REASON_CODES, _SEPARATED_SCREEN_VERSION
from forven.gauntlet.history import ResearchCalendar, _bar
from forven.gauntlet.paper_evidence import MEASURED_REJECTION_CODES
from forven.gauntlet.preview import selection_calendar, unsupported_quote_reason
from forven.gauntlet.settings import minimum_fold_trades
from forven.transition_evidence import VISIBLE_BASELINE_SQL, evidence_timestamp
from forven.work_budget import check_work_budget

log = logging.getLogger("forven.gauntlet.tasks")
GAUNTLET_RUNTIME_REVISION = "2026-09-09-forge-drain-v2"

# Prose -> taxonomy code for blocked promotions that reach here as TEXT ONLY.
# brain.transition_stage stamps the transition's reason_code from its own motion
# vocabulary ("gate_failure") and carries a policy GateRejection's STRUCTURAL code
# beside it as gate_reason_code. A gate site that returns a plain string has no
# structural code, so this path still reads the message. Everything the canonical
# matcher (policy._extract_reason_code) already classifies is handled by
# _retryable_block_code below; only phrases it does not cover are listed here.
_RETRYABLE_BLOCK_TEXTS: tuple[tuple[str, str], ...] = (
    ("re-run after optimization", "stale_validation"),
    ("stale validation", "stale_validation"),
    # Insufficient WFA fold evidence is a RETRYABLE absence, never a merit fail
    # (commit 531e0943's intent): the trade-rate-aware window sizing re-runs
    # judgeably on the next pass. Draining it to failed_gate archived genuinely-
    # unjudged strategies via the workflow path.
    ("window insufficient", "wfa_window_insufficient"),
    # dsr-gate-fails-open (2026-07-25): the enabled DSR gate now BLOCKS when the
    # deflated Sharpe is not computable. Re-running the backtest resolves it, so it
    # must never drain to failed_gate (which auto-ARCHIVES the strategy).
    ("deflated-sharpe could not be computed", "dsr_unavailable"),
)


def _retryable_block_code(reason_code: object, blocked_text: str) -> str | None:
    """Taxonomy code for a RETRYABLE (evidence-absence) block, else None.

    ONE registry: ``engine.RETRYABLE_BLOCK_REASON_CODES`` decides what is
    retryable, and ``policy._resolve_reason_code`` is the canonical prose->code
    classifier. This used to be a fourth hardcoded literal set, so every code added
    to the registry was INERT here — the step fell through to
    ``{"status": "failed_gate"}`` and ``demote_failed_gate_strategies`` archived a
    strategy for evidence that merely had not been re-run yet.
    """
    code = str(reason_code or "").strip().lower()
    if code in RETRYABLE_BLOCK_REASON_CODES:
        return code
    if code and code not in {"gate_failure", "gate_reject"}:
        return None  # a structured merit verdict outranks words in its explanation
    text = str(blocked_text or "").lower()
    if text:
        try:
            from forven.policy import _resolve_reason_code

            derived = str(_resolve_reason_code(text) or "").strip().lower()
        except Exception:  # noqa: BLE001 — classification must never break the step
            derived = ""
        if derived in RETRYABLE_BLOCK_REASON_CODES:
            return derived
        for needle, mapped in _RETRYABLE_BLOCK_TEXTS:
            if needle in text:
                return mapped
    return None


def _is_restart_interrupted(message: object) -> bool:
    """True when a job result was failed ONLY because the server restarted mid-run.

    `_cleanup_orphaned_running_jobs` flags in-flight jobs failed on startup with
    this marker. It's transient infrastructure, not a strategy/optimization
    failure — such jobs must be RE-RUN when the app comes back up, never archived.
    """
    return "server restarted while job was running" in str(message or "").lower()


def _async_result_max_age_minutes() -> float:
    """Max minutes a gauntlet async result (e.g. optimization) may stay 'running'
    before it's treated as a zombie and the step re-submits. Wired (Settings > Lab)."""
    try:
        from forven.policy import load_pipeline_config

        limit = float((load_pipeline_config().get("gauntlet", {}) or {}).get("async_result_max_age_minutes", 60))
        return limit if math.isfinite(limit) and limit > 0 else 60.0
    except Exception:
        return 60.0


def _async_result_age_minutes(created_at: object) -> float | None:
    """Unusable clocks must not keep the same job alive on every visit."""
    from datetime import datetime, timezone

    try:
        ts = datetime.fromisoformat(str(created_at or "").strip().replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - ts).total_seconds() / 60.0
        return max(0.0, age) if age >= -1 else None
    except (ValueError, OverflowError):
        return None


def _loads(value: object, default: Any) -> Any:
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


def _as_float(value: object, default: float = 0.0) -> float:
    try:
        parsed = float(value)
    except Exception:
        return float(default)
    return parsed


def _ratio(value: object, default: float = 0.0) -> float:
    parsed = abs(_as_float(value, default))
    return parsed / 100.0 if parsed > 1.0 else parsed


def _strategy_row(strategy_id: str) -> dict[str, Any] | None:
    from forven.db import get_db

    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT id, name, type, runtime_type, symbol, timeframe, params, metrics, stage, status "
                "FROM strategies WHERE id = ?",
                (strategy_id,),
            ).fetchone()
    except Exception as exc:
        # Compatibility with callers that provide a gate stub against a
        # deliberately minimal schema. A real initialized database always has
        # the strategies table; the gate's authoritative status read still
        # decides whether promotion can proceed.
        if "no such table" not in str(exc).lower():
            raise
        return {"id": strategy_id, "params": "{}"}
    return dict(row) if row else None


def _execution_strategy_type(row: dict[str, Any]) -> str:
    """The type the engine executes: a dropzone/imported row's namespaced
    ``runtime_type``, else the bare ``type``.

    An imported row's bare ``type`` names no class in this process (its source
    moved to imported/ at registration), so backtest/walk_forward land on the
    orphan guard — or, when a custom/ module or param family shares the name,
    silently run that code instead.
    """
    from forven.api_core import resolve_execution_strategy_type

    return resolve_execution_strategy_type(row) or ""


def _workflow_settings(workflow: dict[str, Any]) -> dict[str, Any]:
    snapshot = _loads(workflow.get("settings_snapshot_json"), {})
    return snapshot if isinstance(snapshot, dict) else {}


def _detail_for_workflow(workflow_id: str) -> dict[str, Any]:
    from forven.gauntlet.store import get_workflow_detail

    return get_workflow_detail(workflow_id, include_history=False)


def _step_output(detail: dict[str, Any], step_key: str) -> dict[str, Any]:
    for step in detail.get("steps", []):
        if step.get("step_key") == step_key:
            parsed = _loads(step.get("output_json"), {})
            return parsed if isinstance(parsed, dict) else {}
    return {}


def _load_result_metrics(result_id: str | None) -> dict[str, Any]:
    if not result_id:
        return {}
    from forven.db import get_db

    with get_db() as conn:
        row = conn.execute(
            "SELECT metrics_json FROM backtest_results WHERE result_id = ?",
            (result_id,),
        ).fetchone()
    if not row:
        return {}
    metrics = _loads(row["metrics_json"], {})
    return metrics if isinstance(metrics, dict) else {}


def _load_result_payload(result_id: str | None) -> dict[str, Any]:
    if not result_id:
        return {}
    from forven.db import get_db

    with get_db() as conn:
        row = conn.execute(
            """SELECT r.result_id, r.strategy_id, r.result_type, r.symbol, r.timeframe, r.metrics_json, r.config_json,
                      r.created_at, COALESCE(NULLIF(TRIM(r.deleted_at), ''), t.deleted_at) AS deleted_at
               FROM backtest_results r LEFT JOIN backtest_result_trash t ON t.result_id = r.result_id
               WHERE r.result_id = ?""",
            (result_id,),
        ).fetchone()
    if not row:
        return {}
    if row["deleted_at"]:
        return {"result_id": row["result_id"], "deleted": True}
    metrics = _loads(row["metrics_json"], {})
    config = _loads(row["config_json"], {})
    return {
        "_stored_metrics": row["metrics_json"],
        "_stored_config": row["config_json"],
        "result_id": row["result_id"],
        "strategy_id": row["strategy_id"],
        "symbol": row["symbol"],
        "timeframe": row["timeframe"],
        "result_type": row["result_type"],
        "metrics": metrics if isinstance(metrics, dict) else {},
        "config": config if isinstance(config, dict) else {},
        "created_at": row["created_at"],
    }


def _submit_backtest(
    body: Any, *, skip_auto_trash: bool = True, widen_from_days: int | None = None,
) -> dict[str, Any]:
    from forven.api_core import post_backtest_submit

    return post_backtest_submit(body, skip_auto_trash=skip_auto_trash, widen_from_days=widen_from_days)


def _workflow_as_of(workflow: dict[str, Any]) -> str | None:
    """Point-in-time pin for this candidate's stage backtests.

    When ``gauntlet_as_of_pin`` is enabled (default), every stage scores the
    data as it was known at the workflow's creation — vendor restatements or
    lake rebuilds landing MID-GAUNTLET can no longer make stage N and stage
    N+1 judge different data for the same candidate."""
    saved = _workflow_settings(workflow).get("workflow")
    enabled = saved.get("gauntlet_as_of_pin") if isinstance(saved, dict) else None
    if not isinstance(enabled, bool):
        # Older snapshots lack this setting. A read failure must not turn
        # historical scoring into a latest-value read.
        from forven.dataeng.settings import load_data_engine_settings

        enabled = getattr(load_data_engine_settings(), "gauntlet_as_of_pin", True)
    if not enabled:
        return None
    created = str(workflow.get("created_at") or "").strip()
    return created or None


def _workflow_optimization_windows(workflow: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return persisted selection/validation windows from this workflow's optimizer."""
    workflow_id = str(workflow.get("id") or "").strip()
    if not workflow_id:
        return {}, {}
    try:
        output = _latest_step_output(workflow_id, "validation_optimization")
    except (KeyError, TypeError, ValueError):
        return {}, {}
    result_id = str(output.get("result_id") or "").strip()
    if not result_id:
        output = _latest_step_output(workflow_id, "apply_optimized_defaults")
        result_id = str(output.get("result_id") or "").strip()
    payload = _load_result_payload(result_id) if result_id else {}
    config = payload.get("config") if isinstance(payload.get("config"), dict) else {}
    selection = config.get("selection_window") if isinstance(config.get("selection_window"), dict) else {}
    validation = config.get("validation_window") if isinstance(config.get("validation_window"), dict) else {}
    validation = dict(validation)
    if config.get("minimum_validation_bars"):
        validation["minimum_validation_bars"] = config["minimum_validation_bars"]
    return dict(selection), validation


def _data_quality_block(
    symbol: str, timeframe: str, required_days: int, *, start: str | None = None, end: str | None = None,
) -> dict[str, Any] | None:
    """Fail-closed data-quality precondition for scoring a verdict.

    Returns the blocked_data payload when the series is unfit (gap inside the
    eval window, incomplete, stale), or None when scoring may proceed. Uses
    the same drain-exempt reason code as the coverage gate: quality failures
    are self-healing (completeness-aware catch-up + keep-alive), so the step
    retries until the data is repaired instead of failing the strategy."""
    try:
        import pandas as pd

        from forven.dataeng.quality_gate import check_series_quality

        now = pd.Timestamp.now(tz="UTC")
        verdict = check_series_quality(
            symbol,
            timeframe,
            window_start=start or now - pd.Timedelta(days=max(int(required_days), 1)),
            window_end=end or now,
        )
    except Exception as exc:  # the gate itself must never break the pipeline
        log.warning("data-quality gate errored for %s %s: %s", symbol, timeframe, exc)
        return {
            "status": "blocked_data",
            "message": f"data quality could not be verified for {symbol} {timeframe}: {exc}",
            "retryable": True,
            # Reuse the non-draining data precondition code: an infrastructure
            # error is transient absence of evidence, never a strategy failure.
            "reason_code": "awaiting_data_backfill",
        }
    if verdict.ok:
        return None
    return {
        "status": "blocked_data",
        "message": f"data quality unfit for {symbol} {timeframe}: " + "; ".join(verdict.reasons),
        "retryable": True,
        "reason_code": "awaiting_data_backfill",
        "quality": verdict.as_dict(),
    }


def _submit_optimization(body) -> dict[str, Any]:
    from forven.api_core import post_optimization_submit

    return post_optimization_submit(body, system=True)


# Deterministic strategy-code / config errors are NOT transient: retrying them 3x can
# never succeed (the strategy source or window is broken), it only burns the retry budget
# and then the step zombies forever (blocked_runtime with attempts exhausted is neither
# re-queued nor archived). Classify these as terminal failed_gate so the workflow drains
# (and demote_failed_gate_strategies archives the strategy) immediately.
_DETERMINISTIC_ERROR_TOKENS = (
    "is not defined",
    "generate_signals must return",
    "object has no attribute",
    "unexpected keyword",
    "indicator execution failed",
    "must be greater than 0",
    "not supported between instances",
    "exceeds or equals available bars",
    "exceeds available bars",
    "invalid transition",
    "cannot convert float nan",
    "truth value of an array",
    # A strategy type that can't run the requested trade_mode (e.g. a long-only
    # archetype asked for short_only/both) is a fixed config<->code mismatch — no
    # number of retries makes it run. Fail fast so the workflow drains instead of
    # the advancer re-queuing it every cycle (it's flagged retryable otherwise).
    "does not support trade_mode",
    "unknown strategy type",
    "failed to instantiate strategy",
    "no strategy class",
    "syntaxerror",
)

# Process-teardown signatures checked BEFORE the deterministic tokens: a run that
# died because the hosting interpreter/executor was shutting down mid-flight says
# nothing about the strategy, but its message often EMBEDS a deterministic token
# (e.g. "Indicator execution failed during in-sample: failed to serialize input
# frame: cannot schedule new futures after interpreter shutdown") and would be
# scored failed_gate -> archived. The 2026-07-19/20 zombie-backend incident
# archived S05073/S07583/S07595/S07537/S07519 exactly this way.
_INFRA_ERROR_TOKENS = (
    "cannot schedule new futures",
    "interpreter shutdown",
    "event loop is closed",
    "work deadline exceeded",
    "subprocess budget exhausted",
    "timed out",
    "timeouterror",
    "database is locked",
    "worker did not become ready",
    "worker failed to report ready",
    "worker exited mid-request",
    "worker process failed",
)


def _pin_failure(exc: Exception) -> bool:
    from forven.data import AsOfReconstructionError

    return isinstance(exc, AsOfReconstructionError) or isinstance(exc.__cause__, AsOfReconstructionError)


def _classify_exception(exc: Exception) -> dict[str, Any]:
    from forven.research_holdout import HoldoutConfigurationError

    detail = str(getattr(exc, "detail", exc))
    if isinstance(exc, HoldoutConfigurationError):
        return {**_calendar_hold(detail), "reason_code": "holdout_configuration"}
    if _pin_failure(exc):
        return {**_calendar_hold(detail), "reason_code": "pinned_inputs_changed"}
    lowered = detail.lower()
    if isinstance(exc, TimeoutError) or any(token in lowered for token in _INFRA_ERROR_TOKENS) or (
        "isolated worker" in lowered and "died" in lowered
    ):
        return {"status": "blocked_runtime", "message": detail, "retryable": True}
    if isinstance(exc, (NameError, AttributeError, TypeError, KeyError, SyntaxError)) or any(
        token in lowered for token in _DETERMINISTIC_ERROR_TOKENS
    ):
        return {"status": "failed_gate", "message": detail, "retryable": False,
                "merit": False, "reason_code": "invalid_strategy_code"}
    if isinstance(exc, HTTPException) and int(exc.status_code) in {404, 408, 409, 429, 500, 502, 503, 504}:
        return {"status": "blocked_runtime", "message": detail, "retryable": True}
    if any(token in lowered for token in ("no candle", "no data", "dataset", "ohlcv", "symbol not found")):
        return {"status": "blocked_data", "message": detail, "retryable": True}
    if any(token in lowered for token in ("unavailable", "timeout", "timed out", "connection", "executor", "runtime")):
        return {"status": "blocked_runtime", "message": detail, "retryable": True}
    return {"status": "blocked_runtime", "message": detail, "retryable": True}


def _metric(metrics: dict[str, Any], *keys: str, default: float = 0.0) -> float:
    for key in keys:
        if key in metrics and metrics[key] not in (None, ""):
            return _as_float(metrics[key], default)
    return float(default)


def _quick_screen_failures(metrics: dict[str, Any], cfg: dict[str, Any]) -> list[str]:
    from forven.policy import resolve_profit_factor

    failures: list[str] = []
    observed = quick_screen_rule.screen_measurements(metrics)
    # total_return_pct is stored as a RATIO (0.12 == 12%) while min_total_return_pct is
    # in percent POINTS — convert before comparing (the authoritative gauntlet gate does
    # the same); otherwise a 0.0–1.0 ratio is compared to e.g. a 5.0 threshold.
    total_return_pp = observed.total_return * 100.0 if observed.total_return is not None else None
    sharpe = observed.sharpe
    max_dd = _ratio(observed.drawdown, 0.0) if observed.drawdown is not None else None
    win_rate = _ratio(metrics.get("win_rate"), 0.0)
    # None = not measured (no trades, or no PF recorded): never a failed floor. An
    # infinite PF (no losing trades) arrives here as null + profit_factor_is_infinite.
    profit_factor = resolve_profit_factor(metrics)

    min_total_return = _as_float(cfg.get("min_total_return_pct"), 0.0)
    min_sharpe = _as_float(cfg.get("min_sharpe"), 0.0)
    max_drawdown = _ratio(cfg.get("max_drawdown_pct"), 0.30)
    min_win_rate = _ratio(cfg.get("min_win_rate"), 0.0)
    min_profit_factor = _as_float(cfg.get("min_profit_factor"), 0.0)

    if total_return_pp is not None and total_return_pp < min_total_return:
        failures.append(f"total_return_pct {total_return_pp:.2f}% < {min_total_return:.2f}%")
    if sharpe is not None and sharpe < min_sharpe:
        failures.append(f"sharpe {sharpe:.2f} < {min_sharpe:.2f}")
    if max_dd is not None and max_dd > max_drawdown:
        failures.append(f"max_drawdown_pct {max_dd:.2%} > {max_drawdown:.2%}")
    if min_win_rate > 0 and win_rate < min_win_rate:
        failures.append(f"win_rate {win_rate:.2%} < {min_win_rate:.2%}")
    if min_profit_factor > 0 and profit_factor is not None and profit_factor < min_profit_factor:
        failures.append(f"profit_factor {profit_factor:.2f} < {min_profit_factor:.2f}")
    return failures


def _quick_screen_judged_slice(metrics: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """The slice of the screen backtest the quick-screen check judges, and its name.

    The top-level blob is flattened from the OUT-OF-SAMPLE slice only
    (strategies/backtest.py). A slice with no trades has no profit factor, Sharpe or
    return — the engine writes 0.0 placeholders — and judging them archived S11167
    on "profit_factor 0.00 < 1.05" while the in-sample slice of the same screen run
    held 6 trades at PF 2.11. Like policy._evaluate_quick_screen_gate without
    distinct out-of-sample evidence, judge the in-sample slice then. ``(None,
    "no_trades")`` means the whole screen window has no trades: nothing to judge.
    """
    from forven.policy import metrics_trade_count

    headline_trades = metrics_trade_count(metrics)
    if headline_trades is not None and headline_trades > 0:
        return metrics, "headline"
    in_sample, out_of_sample = quick_screen_rule.explicit_slices(metrics)
    for source, section in (("out_of_sample", out_of_sample), ("in_sample", in_sample)):
        if (metrics_trade_count(section) or 0.0) > 0:
            return section, source
    if quick_screen_rule.largest_sample_trades(metrics) is None:
        return metrics, "headline"
    return None, "no_trades"


def _quick_screen_trade_count(metrics: dict[str, Any]) -> float | None:
    """The strict screen shares the same sample definition as the promotion gate."""
    return quick_screen_rule.largest_sample_trades(metrics)


def _quick_screen_trade_floor(quick_cfg: dict[str, Any]) -> int:
    from forven.policy import DEFAULT_PIPELINE_CONFIG

    default = DEFAULT_PIPELINE_CONFIG["quick_screen"]["min_trades"]
    return int(_as_float(quick_cfg.get("min_trades", default), default))


def _quick_screen_window(metrics: dict[str, Any]) -> str:
    """'2025-01-01 to 2025-12-31' for the screen run, or '' when undated."""
    in_sample = metrics.get("in_sample") if isinstance(metrics.get("in_sample"), dict) else {}
    start = str(in_sample.get("start_date") or metrics.get("start_date") or "")[:10]
    end = str(metrics.get("end_date") or in_sample.get("end_date") or "")[:10]
    return f"{start} to {end}" if start and end else ""


class _ReplacedCandidate(RuntimeError):
    """The authorization for this candidate no longer matches the write."""


def _may_write_candidate(conn: sqlite3.Connection, strategy_id: str, expected: dict[str, Any] | None) -> bool:
    """Check dispatch and candidate identity in the short strategy write transaction."""
    from forven.gauntlet.queries import CANDIDATE_SQL
    from forven.gauntlet.worker import attempt_is_current, current_attempt

    claim = current_attempt()
    if claim and not attempt_is_current(conn, claim, strategy_id):
        return False
    current = conn.execute(f"SELECT s.* FROM strategies s WHERE s.id=? AND {CANDIDATE_SQL}", (strategy_id,)).fetchone()
    if not expected:
        return current is not None
    keys = ("params", "symbol", "timeframe", "metrics", "type", "runtime_type", "stage", "status",
            "stage_changed_at", "definition_json", "pinned_backtest_id")
    return current is not None and all(current[key] == expected[key] for key in keys if key in expected)


def _stale_candidate() -> dict[str, Any]:
    return {
        "status": "blocked_runtime", "reason_code": "stale_validation", "merit": False, "retryable": False,
        "message": "The strategy or validation changed. Review the current setup before retrying this step.",
    }


def _persist_strategy_symbol(
    strategy_id: str, symbol: str, *, expected: dict[str, Any] | None = None,
) -> bool:
    """Persist a canonicalized market symbol onto the strategy row so the gauntlet,
    confirmation, and the paper/live runtime all resolve the SAME liquid, full-history
    dataset (bare ``ETH`` → ``ETH/USDT``) without undoing an operator edit."""
    sym = str(symbol or "").strip()
    if not strategy_id or not sym:
        return False
    try:
        from datetime import datetime, timezone

        from forven.db import block_cross_asset_symbol_rehome, get_db_immediate

        now = datetime.now(timezone.utc).isoformat()
        with get_db_immediate() as conn:
            if not _may_write_candidate(conn, strategy_id, expected):
                return False
            # Traded-asset freeze: never re-home a running paper/live strategy onto a
            # different asset (a no-op for the pre-capital stages quick_screen runs in).
            if not block_cross_asset_symbol_rehome(
                conn, strategy_id, sym, source="gauntlet_quick_screen"
            ):
                updated = conn.execute(
                    """UPDATE strategies SET symbol = ?, updated_at = ?
                       WHERE id = ?
                         AND LOWER(TRIM(COALESCE(stage, status, ''))) IN
                             ('quick_screen', 'researching', 'developing', 'gauntlet', 'backtesting')""",
                    (sym, now, strategy_id),
                )
                return updated.rowcount == 1
    except Exception as exc:  # noqa: BLE001
        log.warning("quick_screen: failed to persist canonical symbol for %s: %s", strategy_id, exc)
    return False


def _plan_screen(
    workflow: dict[str, Any], symbol: str, timeframe: str, days: int,
) -> ResearchCalendar | None:
    """Freeze the screen before recording its first trade, even on a widened run."""
    created = workflow.get("created_at")
    if not created:  # Undated direct diagnostics have no persisted workflow.
        return None
    return selection_calendar(
        symbol, timeframe, created_at=created, settings=_workflow_settings(workflow), screen_days=days,
    )


def plan_paper_return(row: dict[str, Any], settings: dict[str, Any], created_at: str) -> ResearchCalendar:
    """Plan only dates before taking the lifecycle writer. Never run or backfill a screen."""
    if issue := unsupported_quote_reason(row.get("symbol")):
        raise ValueError(issue)
    params = _loads(row.get("params"), {})
    override = params.get("_timeframe") if isinstance(params, dict) else None
    return selection_calendar(
        row.get("symbol") or "BTC/USDT", str(override or row.get("timeframe") or "1h"),
        created_at=created_at, settings=settings,
    )


def _screen_calendar(workflow: dict[str, Any], output: dict | None = None) -> ResearchCalendar | None:
    """Recover the exact reserve from the screen, independent of subsequent settings changes."""
    if output is None:
        if not workflow.get("id") or not workflow.get("created_at"):
            return None
        output = _latest_step_output(workflow["id"], "quick_screen")
    if "research_calendar" not in output:
        return None
    return ResearchCalendar.from_dict(output["research_calendar"])


def _history_days(days: int, calendar: ResearchCalendar | None) -> int:
    """Coverage is requested relative to today, including the age of a dated screen."""
    from datetime import datetime, timezone

    if not calendar:
        return days
    age = datetime.now(timezone.utc) - calendar.validation_not_before
    return days + max(0, math.ceil(age.total_seconds() / 86400))


def _calendar_hold(message: str) -> dict[str, Any]:
    return {
        "status": "blocked_operator", "retryable": False, "merit": False,
        "reason_code": "missing_evidence", "message": message,
    }


def _prior_research_end(workflow: dict[str, Any]) -> tuple[datetime | None, bool]:
    """Return the latest old bar close and whether any old evidence is unverifiable.

    Replacing a verdict or hiding its result does not undo an earlier look at
    those dates. Only read this candidate's research, never the sealed test.
    """
    from forven.db import kv_read_scope
    from forven.research_missions import commission_record
    from forven.strategy_creation import observed_selection_end
    from forven.transition_evidence import is_nonresult_validation_row, result_object

    latest = None
    unverified = False
    # An operator return can be checking the reset event it just recorded
    # inside the lifecycle transaction. Read that event and the old task
    # observations on the same connection.
    with kv_read_scope() as conn:
        # The historical preview cutoff must survive market-data backfills,
        # settings changes and task completion. A fresh plan alone is no
        # proof that the creator had not already inspected the same dates.
        origin = conn.execute(
            """SELECT s.origin_task_id,w.id,t.id FROM strategies s
               LEFT JOIN research_handoffs h ON h.strategy_id=s.id AND EXISTS (
                   SELECT 1 FROM gauntlet_workflows prior WHERE prior.id=h.workflow_id AND prior.strategy_id=s.id
               )
               LEFT JOIN gauntlet_workflows w ON w.id=h.workflow_id AND w.strategy_id=s.id
               LEFT JOIN agent_tasks t ON t.id=h.origin_task_key AND t.created_at=h.origin_task_created_at
                                        AND t.display_id=h.origin_task_id AND s.origin_task_id=t.display_id
               WHERE s.id=?""", (workflow["strategy_id"],),
        ).fetchone()
        # A later task may reuse a deleted task's display ID. Its cutoff
        # belongs to a different study. Require the original receipt instead.
        handoff = origin[1] if origin else None
        try:
            commissioned = commission_record.registered(conn, workflow["strategy_id"])
            if commissioned:
                latest = evidence_timestamp(commissioned["end"])
                if latest is None:
                    unverified = True
                elif conn.execute(
                    "SELECT 1 FROM agent_tasks WHERE id=? AND created_at=? AND display_id=?",
                    (commissioned["task_id"], commissioned["task_created"], commissioned["origin"]),
                ).fetchone():
                    # Preserve any later previews of the original task, never those of a reused display ID.
                    observed = observed_selection_end(commissioned["origin"])
                    latest = max(latest, observed) if observed else latest
            elif origin and origin[0] and (not handoff or origin[2]):
                latest = observed_selection_end(origin[0])
        except ValueError:
            unverified = True
        prior_ids = set()
        for event in conn.execute(
            """SELECT e.payload_json,e.event_type,e.workflow_id FROM gauntlet_events e
               JOIN gauntlet_workflows w ON w.id=e.workflow_id
               WHERE w.strategy_id=? AND e.event_type IN ('workflow_reset','research_handoff')""",
            (workflow["strategy_id"],),
        ):
            payload = result_object(event[0]) or {}
            if event[1] == "research_handoff":
                if handoff != event[2] or "prior_observed_close" not in payload:
                    unverified = True
                handoff = None
            if "prior_screen_id" in payload:
                prior_ids.add(str(payload["prior_screen_id"] or ""))
            if "prior_observed_close" in payload:
                close = evidence_timestamp(payload["prior_observed_close"])
                if close is None:
                    unverified = True
                else:
                    latest = max(close, latest) if latest else close
        rows = conn.execute(
            """SELECT result_id, result_type, timeframe, end_date, config_json, metrics_json FROM backtest_results
               WHERE strategy_id=? AND result_type IN ('backtest','timeframe_coverage','optimization','walk_forward')
                 AND json_valid(config_json)
                 AND CAST(json_extract(config_json,'$.engine_version') AS INTEGER) BETWEEN 1 AND ?""",
            (workflow["strategy_id"], _SEPARATED_SCREEN_VERSION - 1),
        )
        for row in rows:
            config = result_object(row["config_json"]) or {}
            metrics = result_object(row["metrics_json"])
            if is_nonresult_validation_row(metrics, config):
                continue
            prior_ids.discard(row["result_id"])
            ends = [row["end_date"], (metrics or {}).get("end_date")]
            if isinstance(config.get("selection_window"), dict):
                ends.append(config["selection_window"].get("end"))
            # Before separate calendars, the optimizer itself ran walk-forward
            # on the validation window. A verdict (including FAIL) or dataset
            # fingerprint shows it ran. A reserved window alone does not.
            if row["result_type"] == "optimization" and (
                config.get("validation_dataset_fingerprint") or any(
                    str(blob.get("wfa_verdict") or "").strip().upper() in {"PASS", "FAIL"}
                    for blob in (config, metrics or {})
                )
            ):
                validation_end = (result_object(config.get("validation_window")) or {}).get("end")
                if not validation_end and not row["end_date"]:
                    unverified = True
                ends.append(validation_end)
            try:
                interval = _bar(row["timeframe"])
                if not any(ends):
                    unverified = True
                for end in filter(None, ends):
                    stamp = evidence_timestamp(end)
                    if stamp is None:
                        unverified = True
                        continue
                    # Day-only history does not identify the last intraday bar.
                    width = max(interval, timedelta(days=1)) if len(str(end).strip()) == 10 else interval
                    close = stamp + width
                    latest = max(close, latest) if latest else close
            except (TypeError, ValueError, OverflowError):
                unverified = True
    return latest, unverified or bool(prior_ids) or bool(handoff)


def _prior_window_issue(
    workflow: dict[str, Any], calendar: ResearchCalendar | None = None,
) -> dict[str, Any] | None:
    """Changing the split cannot make already inspected bars independent."""
    # Standalone diagnostics do not own a persisted workflow or its reset history.
    if "settings_snapshot_json" not in workflow or not workflow.get("id") or not workflow.get("strategy_id"):
        return None
    last, unknown = _prior_research_end(workflow)
    legacy = 0 < (artifact_engine_version(_workflow_settings(workflow)) or 0) < _SEPARATED_SCREEN_VERSION
    if not (last or unknown or legacy):
        return None
    if calendar is None:
        try:
            calendar = _screen_calendar(workflow)
        except ValueError:
            pass
    if last and calendar and last > calendar.validation_not_before:
        message = (
            f"Earlier research used bars through {last.isoformat()}. Wait for a confirmation window "
            "starting at or after that close, then retry to restart the full screen."
        )
        return {**_calendar_hold(message), "reason_code": "prior_research_overlap"}
    if unknown or calendar is None:
        message = ("Cannot verify prior research dates. Check the original screen and restore missing results."
                   if unknown else "The prior screen has no verified confirmation calendar.")
        message += " Retry to restart the full screen when separate confirmation dates are available."
        return {**_calendar_hold(message), "reason_code": "prior_research_unverified"}
    return None


def paper_return_hold(
    conn: sqlite3.Connection, workflow_id: str, calendar: ResearchCalendar,
) -> dict[str, Any] | None:
    """Check the exact history a pending screen would see, including the uncommitted reset."""
    from forven.db import kv_read_scope

    row = conn.execute(
        "SELECT id, strategy_id, settings_snapshot_json FROM gauntlet_workflows WHERE id=?", (workflow_id,),
    ).fetchone()
    if not row:
        raise ValueError("The new screen is missing. Refresh the strategy before retrying.")
    with kv_read_scope(connection=conn):
        return _prior_window_issue(dict(row), calendar)


def _market_hold(row: dict[str, Any]) -> dict[str, Any] | None:
    if reason := unsupported_quote_reason(row.get("symbol")):
        return {**_calendar_hold(reason), "reason_code": "unsupported_market"}
    return None


def _independent_window_issue(
    workflow: dict[str, Any], row: dict[str, Any], optimizer: dict[str, Any],
) -> dict[str, Any] | None:
    """Check the completed optimizer, including when the strategy retained its defaults."""
    from forven.research_contract import research_read_cutoff
    from forven.transition_evidence import is_nonresult_validation_row, optimizer_market_matches

    if issue := _market_hold(row):
        return issue
    try:
        calendar = _screen_calendar(workflow)
    except ValueError as exc:
        return _calendar_hold(str(exc))
    config = optimizer.get("config") or {}
    if (calendar is None and not config.get("validation_not_before")
            and not (workflow.get("created_at") and workflow.get("id"))):
        return None  # Direct, undated diagnostics without a persisted workflow.
    if (optimizer.get("strategy_id") != row.get("id") or optimizer.get("result_type") != "optimization"
            or not optimizer_market_matches(row.get("symbol"), optimizer.get("symbol"), config)
            or not optimizer.get("metrics")
            or is_nonresult_validation_row(optimizer.get("metrics"), config)
            or config.get("what_if") or config.get("offline_example")):
        return _calendar_hold("Cannot verify the optimizer for this strategy and market.")
    if calendar is None:
        # Private replay verifies the already admitted intervals independently.
        # Its exact proof lives only in memory and never authorizes selection.
        pinned = workflow.get("_paper_replay_windows")
        if pinned and pinned == (optimizer.get("result_id"), config.get("selection_window"), config.get("validation_window")):
            return None
        if issue := _prior_window_issue(workflow):
            return issue
        return _calendar_hold("The optimizer has no verified screen dates. Review the workflow.")
    if issue := _prior_window_issue(workflow, calendar):
        return issue
    if (optimizer.get("timeframe") != row.get("timeframe")
            or (config.get("timeframe") and config["timeframe"] != row.get("timeframe"))
            or not calendar.permits_confirmation(config, row["timeframe"], research_read_cutoff())):
        return _calendar_hold(
            "Cannot verify separate screening, optimization and confirmation dates. Review the workflow history."
        )
    return None


def run_quick_screen(workflow: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    row = _strategy_row(str(workflow.get("strategy_id") or ""))
    if not row:
        return {"status": "blocked_runtime", "message": "strategy not found", "retryable": True}
    if issue := _market_hold(row):
        return issue

    params = _loads(row.get("params"), {})
    if not isinstance(params, dict):
        params = {}

    try:
        from forven.api_core import BacktestSubmitBody, stage_backtest_duration_days

        required_days = stage_backtest_duration_days("quick_screen")
        raw_symbol = row.get("symbol") or "BTC/USDT"
        timeframe = row.get("timeframe") or "1h"

        # Self-healing data coverage: canonicalize the symbol (bare ETH → ETH/USDT, the
        # liquid full-history dataset) and ensure enough OHLCV history exists for the
        # screen window. A genuinely-missing series triggers an async backfill and the
        # step defers (awaiting_data_backfill — drain-exempt) until the data lands, so a
        # strategy is never rejected for "too few trades" on a stunted or empty window.
        from forven.dataeng.coverage import canonical_market_symbol, ensure_coverage

        calendar = _plan_screen(
            workflow, canonical_market_symbol(raw_symbol) or raw_symbol,
            str(params.get("_timeframe") or timeframe), required_days,
        )
        if issue := _prior_window_issue(workflow, calendar):
            return issue
        window = calendar.screen_window(timeframe, required_days) if calendar else {}
        coverage = ensure_coverage(raw_symbol, timeframe, _history_days(required_days, calendar))
        if coverage.get("status") == "backfilling" or coverage.get("backfill_error"):
            return {
                "status": "blocked_data",
                "message": (
                    f"backfilling {coverage.get('symbol')} {timeframe} history "
                    f"(have {float(coverage.get('coverage_days') or 0):.0f}d, need {required_days}d)"
                ),
                "retryable": True, "merit": False,
                "reason_code": "awaiting_data_backfill",
            }
        if coverage.get("status") == "unfillable":
            # Downloads for this series deterministically fail (fabricated / unlisted
            # symbol, e.g. MULTI/USDT or a context-name leak like ETH/USDT-8H). This
            # can never self-heal, so it is a terminal config failure — NOT a
            # retryable data wait (which previously looped the workflow forever).
            return {
                "status": "failed_gate",
                "message": (
                    f"market data for {coverage.get('symbol')} {timeframe} is unobtainable "
                    f"({int(coverage.get('failed_attempts') or 0)} consecutive failed downloads; "
                    f"last error: {coverage.get('last_error') or 'unknown'}). The symbol is "
                    "likely invalid or unlisted — fix the strategy's symbol and re-register."
                ),
                "retryable": False, "merit": False, "reason_code": "dead_market",
            }
        symbol = str(coverage.get("symbol") or raw_symbol)
        if symbol != raw_symbol and not _persist_strategy_symbol(str(row["id"]), symbol, expected=row):
            return _stale_candidate()

        # Coverage says "enough history exists" — the quality gate additionally
        # refuses to SCORE on a defective series (gap inside the eval window,
        # incomplete, stale). Fail closed; self-healing repair retries the step.
        quality_block = _data_quality_block(symbol, timeframe, required_days, **window)
        if quality_block is not None:
            return quality_block

        response = _submit_backtest(
            BacktestSubmitBody(
                strategy_id=row["id"],
                strategy_name=row.get("name"),
                symbol=symbol,
                timeframe=timeframe,
                params=params,
                duration_days=required_days,
                as_of=_workflow_as_of(workflow),
                **window,
            ),
            skip_auto_trash=True,
        )
    except Exception as exc:
        return _classify_exception(exc)

    result_id, metrics = _completed_backtest(response)
    if not result_id or not metrics:
        return {
            "status": "blocked_runtime", "retryable": True,
            "message": "Quick-screen backtest returned no completed evidence",
        }
    widened = _widen_quick_screen_window(
        workflow, row, symbol=symbol, timeframe=timeframe, params=params,
        base_days=required_days, result_id=result_id, metrics=metrics, calendar=calendar,
    )
    if widened.get("status"):
        return widened
    if calendar and not calendar.contains_screen(timeframe, widened["metrics"].get("end_date")):
        return _calendar_hold("The measured quick screen has no verified end before the reserved dates.")
    return {
        "status": "passed",
        "result_id": widened["result_id"],
        "metrics": widened["metrics"],
        "window_days": widened["window_days"],
        "windows_tried": widened["windows_tried"],
        **({"research_calendar": calendar.as_dict()} if calendar else {}),
        "message": widened["message"],
    }


def _completed_backtest(response: object) -> tuple[str | None, dict[str, Any]]:
    """``(result_id, metrics)`` of a submitted backtest, or ``(None, {})`` when it
    returned no completed evidence."""
    if not isinstance(response, dict) or response.get("error"):
        return None, {}
    result_id = response.get("result_id")
    metrics = response.get("metrics") if isinstance(response.get("metrics"), dict) else {}
    if not metrics:
        metrics = _load_result_metrics(result_id)
    if not result_id or not metrics:
        return None, {}
    return str(result_id), metrics


# A wider window must reach at least this many days further back to count as more
# data: a series that starts later than the wider window asks for returns the same
# bars again.
_WIDEN_MIN_EXTRA_DAYS = 7.0


def _widen_quick_screen_window(
    workflow: dict[str, Any],
    row: dict[str, Any],
    *,
    symbol: str,
    timeframe: str,
    params: dict[str, Any],
    base_days: int,
    result_id: str,
    metrics: dict[str, Any],
    wait_for_backfill: bool = True,
    calendar: ResearchCalendar | None = None,
) -> dict[str, Any]:
    """Widen the quick-screen window until it holds the trade floor (2026-10 gate plan).

    A strategy that trades slowly used to be archived as untestable for being slow:
    the fixed one-year window held fewer than ``quick_screen.min_trades`` trades.
    Under the fair-sample rule the window doubles (365 -> 730 -> 1,460 days with the
    defaults, see quick_screen_rule.window_ladder) while it holds fewer trades than
    the floor and older data exists. A missing older series is backfilled first (the
    step waits, drain-exempt) when ``wait_for_backfill``; the timeframe sweep widens
    on the history already stored. A series with no older history stops the ladder.

    Returns ``{"result_id", "metrics", "window_days", "windows_tried", "message"}``,
    or a step outcome with a ``status`` when the step must wait for a backfill.
    """
    settings = _workflow_settings(workflow)
    quick_cfg = settings.get("quick_screen") if isinstance(settings.get("quick_screen"), dict) else {}
    floor = _quick_screen_trade_floor(quick_cfg)
    ladder = quick_screen_rule.window_ladder(base_days, quick_cfg)
    best = {
        "result_id": result_id,
        "metrics": metrics,
        "window_days": int(base_days),
        "windows_tried": [int(base_days)],
        "message": "Quick-screen backtest completed",
    }
    trades = quick_screen_rule.whole_window_trades(metrics) or 0.0
    if floor <= 0 or not ladder or trades >= floor:
        return best

    from forven.dataeng.coverage import coverage_days, ensure_coverage

    coverage = (
        ensure_coverage(symbol, timeframe, _history_days(ladder[-1], calendar), require_request_evidence=True)
        if wait_for_backfill else {}
    )
    if coverage.get("status") == "backfilling":
        return {
            "status": "blocked_data",
            "message": (
                f"{trades:.0f} trades in {base_days} days (minimum {floor}): backfilling "
                f"{symbol} {timeframe} history to widen the quick-screen window to {ladder[-1]} days"
            ),
            "retryable": True,
            "reason_code": "awaiting_data_backfill",
        }

    from forven.api_core import BacktestSubmitBody

    span = quick_screen_rule.window_span_days(metrics) or float(base_days)
    for days in ladder:
        available = coverage_days(symbol, timeframe)
        if 0 < available < span + _WIDEN_MIN_EXTRA_DAYS:
            break  # no older history to widen into
        window = calendar.screen_window(timeframe, days) if calendar else {}
        if _data_quality_block(symbol, timeframe, days, **window) is not None:
            break  # the older stretch has a defect: keep the verdict on clean data
        check_work_budget()
        try:
            response = _submit_backtest(
                BacktestSubmitBody(
                    strategy_id=row["id"],
                    strategy_name=row.get("name"),
                    symbol=symbol,
                    timeframe=timeframe,
                    params=params,
                    duration_days=days,
                    as_of=_workflow_as_of(workflow),
                    **window,
                ),
                skip_auto_trash=True,
                widen_from_days=base_days,
            )
        except Exception as exc:  # noqa: BLE001 - keep the narrower verdict
            if _pin_failure(exc):
                return _classify_exception(exc)
            log.warning("quick_screen: widening %s to %sd failed: %s", row.get("id"), days, exc)
            break
        wide_id, wide_metrics = _completed_backtest(response)
        if not wide_id or not wide_metrics:
            break
        best["windows_tried"].append(int(days))
        wide_span = quick_screen_rule.window_span_days(wide_metrics)
        if wide_span is not None and wide_span < span + _WIDEN_MIN_EXTRA_DAYS:
            break  # the series starts inside the narrower window: nothing older exists
        span = wide_span if wide_span is not None else float(days)
        wide_trades = quick_screen_rule.whole_window_trades(wide_metrics) or 0.0
        best.update(result_id=wide_id, metrics=wide_metrics, window_days=int(days))
        trades = wide_trades
        if trades >= floor:
            break
    if best["window_days"] != int(base_days):
        best["message"] = (
            f"Quick-screen backtest completed on a {best['window_days']}-day window "
            f"({trades:.0f} trades; the {base_days}-day window held fewer than {floor})"
        )
    return best


def _quick_screen_defer_to_optimization() -> bool:
    """True when the quick-screen profitability check should be deferred (not enforced).

    Bound to the pipeline ``testing_mode`` switch, which already means "relax the
    pre-capital gates to accelerate iteration" (see policy._passes_gate_or_bypass). When
    on, a strategy with poor RAW params still enters the gauntlet so validation_optimization
    can find good params and the robustness gauntlet + paper gate judge the optimized result.
    """
    try:
        from forven.policy import load_pipeline_config

        return bool(load_pipeline_config().get("testing_mode"))
    except Exception:
        return False


def _declared_tf_metrics_for_judgment(
    strategy_id: str,
    timeframe: str,
    *,
    params: dict[str, Any] | None,
    since: str | None,
    as_of: str | None,
    calendar: ResearchCalendar | None = None,
    result_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Newest current-artifact backtest metrics at the DECLARED timeframe, for the
    quick-screen gate to JUDGE (never persist) when the sweep selector returned the
    declared context unmeasured. Degenerate rows are eligible here on purpose: a
    sparse declared slice is judged on its own numbers by the gate (whose
    testing_mode deferral and downstream full-history robustness do the real
    vetting) instead of the strategy being judged on an off-declared context or on
    stale stored metrics. Returns {} when no current row exists at that timeframe."""
    from forven.db import get_db

    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT result_id, timeframe, metrics_json, config_json, created_at
            FROM backtest_results br
            WHERE strategy_id = ?
              AND {VISIBLE_BASELINE_SQL}
              AND LOWER(TRIM(COALESCE(timeframe, ''))) = ?
            ORDER BY julianday(br.created_at) DESC, br.created_at DESC, br.rowid DESC
            """,
            (strategy_id, str(timeframe or "").strip().lower()),
        ).fetchall()
    for row in rows:
        if result_ids is not None and row["result_id"] not in result_ids:
            continue
        if params is not None and not _current_sweep_artifact(
            row,
            params=params,
            since=since,
            as_of=as_of,
            calendar=calendar,
        ):
            continue
        metrics = _loads(row["metrics_json"], {})
        if isinstance(metrics, dict) and metrics:
            return metrics
    return {}


def _screen_evidence_wait(
    workflow: dict, step: dict, detail: dict, candidate: dict | None, result_id: str | None, message: str,
) -> dict[str, Any]:
    """Only the active gate can repeat its own incomplete, current screen."""
    from datetime import datetime, timezone

    from forven.db import get_db_immediate

    held = {
        "status": "blocked_runtime", "reason_code": "no_metrics_error", "merit": False,
        "retryable": False, "message": message + " Verify the current result and retry the gate.",
    }
    observed = next((item for item in detail.get("steps", []) if item["step_key"] == "quick_screen"), None)
    if (not candidate or candidate.get("stage") != "quick_screen" or not result_id
            or not observed or observed.get("result_id") != result_id or not step.get("id")):
        return held
    # Extra intervals, cancelled attempts and replaced rows are never a
    # mandate to repeat another test. Leave the original history intact.
    pin = _workflow_as_of(workflow)
    params = _loads(candidate.get("params"), {})
    with get_db_immediate() as conn:
        if not _may_write_candidate(conn, candidate["id"], candidate):
            return held
        original = conn.execute(
            f"""SELECT br.metrics_json, br.config_json, br.created_at
                FROM gauntlet_workflows w JOIN gauntlet_steps g ON g.workflow_id=w.id
                JOIN backtest_results br ON br.strategy_id=w.strategy_id
                WHERE w.id=? AND w.strategy_id=? AND w.status='running' AND g.id=?
                  AND g.step_key='quick_screen_gate' AND g.status='running'
                  AND g.attempt_count=? AND g.started_at IS ?
                  AND br.result_id=? AND {VISIBLE_BASELINE_SQL} AND br.timeframe=?
                  AND UPPER(TRIM(br.symbol))=UPPER(TRIM(?))
                  AND NOT EXISTS (SELECT 1 FROM approvals a WHERE a.target_type='strategy'
                                  AND a.target_id=w.strategy_id AND a.status IN ('pending_approval','pending'))
                  AND NOT EXISTS (SELECT 1 FROM gauntlet_workflows newer
                                  WHERE newer.strategy_id=w.strategy_id AND newer.definition_version>w.definition_version)
                  AND NOT EXISTS (SELECT 1 FROM gauntlet_steps later WHERE later.workflow_id=w.id
                                  AND later.order_index>g.order_index AND later.attempt_count>0)""",
            (workflow["id"], candidate["id"], step["id"], step.get("attempt_count"), step.get("started_at"),
             result_id, candidate.get("timeframe"), candidate.get("symbol")),
        ).fetchone()
        if not original or not _current_sweep_artifact(
            original, params=params, since=workflow.get("created_at"), as_of=pin,
        ):
            return held
        changed = conn.execute(
            """UPDATE gauntlet_steps SET status='queued', error_json=NULL, output_json='{}',
                      result_id=NULL, started_at=NULL, completed_at=NULL, updated_at=?
               WHERE id=? AND workflow_id=? AND step_key='quick_screen' AND status='passed'
                 AND result_id=? AND attempt_count=? AND updated_at IS ? AND attempt_count<max_attempts""",
            (datetime.now(timezone.utc).isoformat(), observed["id"], workflow["id"], result_id,
             observed["attempt_count"], observed["updated_at"]),
        )
        if not changed.rowcount:
            return held
    return {
        **held, "retryable": True, "validation_reruns": {"quick_screen": "scheduled"},
        "message": message.removesuffix(" Rerun the screen backtest.") + " A fresh screen is queued automatically.",
    }


def run_quick_screen_gate(workflow: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    settings = _workflow_settings(workflow)
    quick_cfg = settings.get("quick_screen") if isinstance(settings.get("quick_screen"), dict) else {}
    strategy_id = str(workflow.get("strategy_id") or "")
    detail = _detail_for_workflow(str(workflow.get("id") or ""))
    quick_output = _step_output(detail, "quick_screen")
    screen_metrics = quick_output.get("metrics") if isinstance(quick_output.get("metrics"), dict) else {}
    try:
        calendar = _screen_calendar(workflow, quick_output)
    except ValueError as exc:
        return _calendar_hold(str(exc))

    # Best-of-N timeframe selection (definition v3): timeframe_sweep now runs BEFORE
    # this gate, so judge the strategy on the timeframe where its edge actually lives
    # rather than the single author-declared/default timeframe — a 4h edge no longer
    # dies at a 1h screen. This does NOT relax any threshold: the SAME gate (Layer-A
    # profitability + the brain's overfitting guardrails) runs, on the strategy's best
    # REAL evidence. When no sweep evidence exists yet (in-flight older-version
    # workflows, direct callers), fall back to the quick_screen result and change
    # nothing. Best-of-N is an enhancement layered on the gate: if its lookup fails,
    # degrade to the quick_screen result rather than crash the verdict.
    metrics = screen_metrics
    row = None
    winner = None
    fallback_tf = ""
    judged_id = quick_output.get("result_id")
    try:
        row = _strategy_row(strategy_id)
        if row and (issue := _market_hold(row)):
            return issue
        fallback_tf = str(row.get("timeframe") or "") if row else ""
        row_params = _loads((row or {}).get("params"), {})
        since = str(workflow.get("created_at") or "").strip() or None
        as_of = _workflow_as_of(workflow)
        # Dated workflows know the exact submissions. A concurrent manual
        # backtest can share the params and cutoff but use different costs,
        # dates or a different market. It must never enter this comparison.
        result_ids = None
        if calendar:
            sweep = _step_output(detail, "timeframe_sweep").get("result_ids")
            result_ids = {str(judged_id)} if judged_id else set()
            if isinstance(sweep, dict):
                result_ids.update(str(value) for value in sweep.values() if value)
        best_tf, _best_result_id, best_metrics = _best_sweep_result(
            strategy_id,
            fallback_tf or "1h",
            params=row_params if isinstance(row_params, dict) else {},
            since=since,
            as_of=as_of,
            fair_sample=not quick_screen_rule.is_strict(quick_cfg),
            calendar=calendar,
            result_ids=result_ids,
            expected_symbol=(row or {}).get("symbol"),
            min_trades=_quick_screen_trade_floor(quick_cfg),
        )
        if best_metrics:
            metrics = best_metrics
            # Never replace strategy metrics with an incomplete winning slice.
            winner, judged_id = best_tf, _best_result_id
        elif str(best_tf or "").strip().lower() != (fallback_tf or "1h").strip().lower():
            # The selector returned the DECLARED timeframe UNMEASURED: its slice was
            # degenerate/absent and every off-declared survivor was negative. Judging
            # screen_metrics here (produced on the stored, off-declared timeframe)
            # would recreate the off-declared merit-fail one layer above the selector
            # that just refused it (S06895 re-adjudication, 2026-07-11: gate failed
            # on the 1h screen run after the selector correctly refused to crown 1h).
            declared_metrics = _declared_tf_metrics_for_judgment(
                strategy_id,
                str(best_tf),
                params=row_params if isinstance(row_params, dict) else {},
                since=since,
                as_of=as_of,
                calendar=calendar,
                result_ids=result_ids,
            )
            if declared_metrics:
                # Judge the declared slice WITHOUT persisting it: it missed the
                # degeneracy floor, so it must not contaminate strategies.metrics.
                # The gate's own checks (and the testing_mode deferral) decide, and
                # the full-history robustness suite remains the real judge downstream.
                metrics = declared_metrics
            else:
                submit_note = "resubmitted declared-timeframe backtest"
                try:
                    from forven.api_core import BacktestSubmitBody, stage_backtest_duration_days

                    days = calendar.sweep_days if calendar else stage_backtest_duration_days("timeframe_sweep")
                    _submit_backtest(
                        BacktestSubmitBody(
                            strategy_id=str(row["id"]) if row else strategy_id,
                            strategy_name=(row or {}).get("name"),
                            symbol=(row or {}).get("symbol") or "BTC/USDT",
                            timeframe=str(best_tf),
                            params=row_params if isinstance(row_params, dict) else {},
                            duration_days=days,
                            as_of=as_of,
                            **(calendar.screen_window(best_tf, days) if calendar else {}),
                        ),
                        skip_auto_trash=True,
                    )
                except Exception as submit_exc:  # noqa: BLE001 — retry loop handles it
                    if _pin_failure(submit_exc):
                        return _classify_exception(submit_exc)
                    submit_note = f"declared-timeframe resubmission failed: {submit_exc}"
                return {
                    "status": "blocked_runtime",
                    "message": (
                        f"declared-timeframe ({best_tf}) evidence missing — declared slice "
                        f"absent and all off-declared contexts negative; {submit_note}"
                    ),
                    "retryable": True,
                }
    except Exception as exc:  # noqa: BLE001 - enhancement must never break the gate
        if calendar:
            log.warning("Could not verify dated screen for %s", strategy_id, exc_info=True)
            return _calendar_hold("Could not verify the dated quick screen. Check the selection history.")
        log.warning(
            "quick_screen_gate: best-of-N selection failed for %s, using quick_screen result: %s",
            strategy_id, exc,
        )
        metrics = screen_metrics

    from forven.metrics_integrity import check_metrics_integrity, data_quality_hold_reason

    # Fair-sample rule (2026-10 gate plan): the quick_screen step widened the window
    # until it held the trade floor, so count and judge the whole window.
    fair_sample = not quick_screen_rule.is_strict(quick_cfg)
    judged, basis = _quick_screen_judged_slice(metrics)
    trades = quick_screen_rule.whole_window_trades(metrics) if fair_sample else _quick_screen_trade_count(metrics)
    trade_floor = _quick_screen_trade_floor(quick_cfg)
    unjudged_code: str | None = None
    window = _quick_screen_window(metrics)
    anomalies = check_metrics_integrity(metrics)
    if anomalies:
        # A lost or leaking leg (e.g. 0 in-sample trades beside an active out-of-sample
        # leg) is a data fault, not a quiet strategy: checked before the trade floor,
        # in the brain guardrails' order, so it is never filed as "too few signals".
        unjudged_code = "data_quality_hold"
        failures = [data_quality_hold_reason(anomalies)]
    elif not metrics and not quick_output:
        # A restored gate can predate screen step output. The authoritative
        # transition still verifies stored observations and the canonical row.
        failures = []
    elif trades is None:
        return _screen_evidence_wait(
            workflow, step, detail, row, judged_id, "No usable trade count. Rerun the screen backtest.",
        )
    elif judged is None or trades == 0:
        unjudged_code = "zero_trade"
        failures = [
            f"zero trades in the quick-screen window{f' ({window})' if window else ''}: "
            "the strategy produces no signals there, so there is nothing to judge"
        ]
    elif trades is not None and trade_floor > 0 and trades < trade_floor:
        # Return, Sharpe and PF mean nothing below the floor, and an infinite PF from
        # one winning trade would otherwise clear every check here. The brain's own
        # trade guardrail cannot catch it: a sub-floor slice is never persisted to
        # strategies.metrics. Same floor and count as policy._evaluate_quick_screen_gate.
        unjudged_code = "insufficient_trades"
        failures = [
            f"{trades:.0f} trades in the quick-screen window{f' ({window})' if window else ''} "
            f"(minimum {trade_floor}): too few to judge"
        ]
    elif fair_sample:
        failures, missing = quick_screen_rule.fair_sample_assessment(metrics, quick_cfg)
        if missing:
            return _screen_evidence_wait(workflow, step, detail, row, judged_id, missing)
    else:
        if basis == "headline":
            judged = quick_screen_rule.strict_target(metrics)
        if judged and (gap := quick_screen_rule.screen_measurements(judged).missing_reason()):
            return _screen_evidence_wait(workflow, step, detail, row, judged_id, gap)
        failures = _quick_screen_failures(judged, quick_cfg)
        if failures and basis == "in_sample":
            failures[-1] += " (judged on the in-sample slice: the out-of-sample slice had no trades)"
    if winner and not _persist_quick_screen_winner(strategy_id, winner, metrics, expected=row):
        return _stale_candidate()
    deferred_note: str | None = None
    if failures:
        if unjudged_code == "data_quality_hold" or not _quick_screen_defer_to_optimization():
            outcome = {"status": "failed_gate", "message": "; ".join(failures), "metrics": metrics}
            if unjudged_code:
                # Nothing was measured, so this is no merit verdict: demote archives the
                # strategy as untestable (merit=False), never as a profit-factor failure.
                outcome.update(retryable=False, merit=False, reason_code=unjudged_code)
            return outcome
        # testing_mode: the quick-screen profitability check judges RAW, un-optimized
        # params over a fixed recent window — a premature gate that rejects strategies
        # before the gauntlet's own validation_optimization step can find good params.
        # Defer that judgement to the post-optimization confirmation + robustness tests.
        # The paper_promotion_gate (a capital gate) is NEVER bypassed, so quality control
        # is preserved; this only stops the pre-optimization rejection that kept the
        # pipeline empty.
        deferred_note = "quick-screen profitability deferred to optimization+robustness (testing_mode): " + "; ".join(failures)

    try:
        from forven.brain import transition_stage

        # M-13 (2026-06-09 audit): no force. 'gauntlet_workflow' is not a force-capable
        # actor, so force=True was silently downgraded anyway — the brain-side
        # guardrails (overfitting gates, canonical-backtest guard, WIP cap) ALWAYS ran.
        # Let them run honestly and report their verdict as the gate outcome instead
        # of discarding the blocked result and marking the step 'passed' (which burned
        # the full sweep/optimization/robustness pipeline on a strategy still sitting
        # in quick_screen, then errored at the paper gate with an invalid transition).
        transition = transition_stage(
            strategy_id=strategy_id,
            target_stage="gauntlet",
            reason="Gauntlet workflow quick-screen gate passed",
            actor="gauntlet_workflow",
        )
    except Exception as exc:
        return {
            "status": "blocked_runtime",
            "message": f"quick-screen gate passed but stage transition failed: {exc}",
            "retryable": True,
        }
    target = str(transition.get("to") or "").strip().lower()
    if target != "gauntlet":
        reason_code = str(transition.get("reason_code") or "").strip()
        message = str(
            transition.get("blocked_reason")
            or transition.get("reason")
            or f"quick_screen -> gauntlet transition blocked ({reason_code or 'unknown'})"
        )
        gate_code = str(transition.get("gate_reason_code") or "").strip()
        if gate_code == "no_metrics_error":
            wait = _screen_evidence_wait(workflow, step, detail, row, judged_id, message)
            return {**wait, "transition": transition}
        if gate_code in RETRYABLE_BLOCK_REASON_CODES:
            return {
                "status": "blocked_runtime", "merit": False, "retryable": True,
                "reason_code": gate_code, "message": message, "transition": transition,
            }
        if reason_code == "overfitting_guardrails" or (reason_code == "gate_failure" and gate_code):
            # The stored row may be the only evidence after a restart. Preserve
            # the same untestable classification as a freshly run screen.
            outcome = {
                "status": "failed_gate",
                "message": message,
                "metrics": metrics,
                "transition": transition,
            }
            from forven.metrics_integrity import DATA_QUALITY_HOLD_PREFIX

            if DATA_QUALITY_HOLD_PREFIX in message:
                # The metrics contradict themselves ("held for investigation — not a
                # strategy failure"): archive as untestable, never as a merit failure.
                outcome.update(retryable=False, merit=False, reason_code="data_quality_hold")
            elif gate_code in {"zero_trade", "insufficient_trades", "data_quality_hold"}:
                outcome.update(retryable=False, merit=False, reason_code=gate_code)
            elif gate_code:
                outcome["reason_code"] = gate_code
            return outcome
        if reason_code == "wip_cap_exceeded":
            # WIP-cap contention on the gauntlet stage is exactly like a capital-slot
            # wait at the paper gate: the candidate is admissible and must WAIT for a
            # free slot, NOT be drained to failed_gate (which would ARCHIVE it).
            # reason_code='gate_contention' is exempt from the attempt budget
            # (engine._NO_DRAIN_REASON_CODES), so requeue retries it indefinitely on
            # the slow 10-min cadence and drain never burns it -- the same proven path
            # run_paper_promotion_gate uses for capital-slot waits. This also keeps
            # surplus workflow-create / backfill workflows parked cheaply at the cap
            # instead of swamping the single-threaded step-loop.
            return {
                "status": "blocked_runtime",
                "message": message,
                "retryable": True,
                "reason_code": "gate_contention",
                "transition": transition,
            }
        # Everything else (canonical_backtest_required while the backtest row is
        # still persisting, verification_failure, ...) is transient infrastructure
        # contention: retry on the bounded transient attempt budget.
        return {
            "status": "blocked_runtime",
            "message": message,
            "retryable": True,
            "transition": transition,
        }
    return {
        "status": "passed",
        "metrics": metrics,
        "selection_timeframe": winner or fallback_tf or "1h",
        "transition": transition,
        "message": deferred_note or transition.get("gate_reason") or "Quick-screen gate passed",
        **({"profitability_deferred": True,
            "reason_code": transition.get("gate_reason_code") or "research_testing_mode"}
           if deferred_note or transition.get("profitability_deferred") else {}),
    }


def _current_sweep_artifact(
    row: Any,
    *,
    params: dict[str, Any],
    since: str | None,
    as_of: str | None,
    calendar: ResearchCalendar | None = None,
) -> bool:
    from datetime import datetime, timezone

    from forven.engine_provenance import BACKTEST_ENGINE_VERSION

    if not _usable_sweep_artifact(row):
        return False
    config = _loads(row["config_json"], {})
    if not isinstance(config, dict):
        return False
    try:
        engine_version = int(config.get("engine_version") or -1)
    except (TypeError, ValueError, OverflowError):
        return False
    if engine_version != BACKTEST_ENGINE_VERSION:
        return False
    if (config.get("params") if isinstance(config.get("params"), dict) else {}) != params:
        return False
    if as_of and str(config.get("as_of") or "").strip() != str(as_of).strip():
        return False
    if calendar:
        # Field-matched manual reruns and previously completed confirmation
        # jobs can be newer than this screen. Neither may supply its winner.
        metrics = _loads(row["metrics_json"], {})
        tf = str(row["timeframe"] or "")
        try:
            if not calendar.contains_screen(tf, config.get("end")):
                return False
            for block in (metrics, metrics.get("in_sample"), metrics.get("out_of_sample")):
                if isinstance(block, dict) and block.get("end_date") and not calendar.contains_screen(tf, block["end_date"]):
                    return False
        except (ValueError, OverflowError):
            return False
    if since:
        try:
            created = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
            threshold = datetime.fromisoformat(str(since).replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if threshold.tzinfo is None:
                threshold = threshold.replace(tzinfo=timezone.utc)
            if created < threshold:
                return False
        except (TypeError, ValueError):
            return False
    return True


def _usable_sweep_artifact(row: Any) -> bool:
    from forven.policy import is_nonresult_validation_row

    metrics = _loads(row["metrics_json"], {})
    config = _loads(row["config_json"], {})
    return (
        isinstance(metrics, dict)
        and bool(metrics)
        and not is_nonresult_validation_row(metrics, config)
    )


def _existing_backtest_timeframes(
    strategy_id: str,
    *,
    params: dict[str, Any],
    since: str | None = None,
    as_of: str | None = None,
    calendar: ResearchCalendar | None = None,
    result_id: str | None = None,
) -> set[str]:
    from forven.db import get_db

    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT result_id, timeframe, metrics_json, config_json, created_at
            FROM backtest_results br
            WHERE strategy_id = ?
              AND {VISIBLE_BASELINE_SQL}
            """,
            (strategy_id,),
        ).fetchall()
    return {
        str(row["timeframe"] or "").strip().lower()
        for row in rows
        if str(row["timeframe"] or "").strip()
        and (result_id is None or row["result_id"] == result_id)
        and _current_sweep_artifact(row, params=params, since=since, as_of=as_of, calendar=calendar)
    }


def _complete_timeframe_coverage(
    workflow: dict[str, Any], row: dict[str, Any], window: dict[str, Any],
) -> dict[str, Any]:
    """Measure the frozen setup on other intervals without reopening selection.

    These are diagnostics over the independent confirmation window. They can
    satisfy the interval count only, never replace the declared timeframe,
    choose parameters, set the robustness baseline or teach an agent.
    """
    from forven.api_core import BacktestSubmitBody, post_backtest_submit, stage_backtest_duration_days
    from forven.gauntlet.limits import positive_int
    from forven.market_data import INTERVAL_TO_MS
    from forven.policy import _check_multi_tf_backtests, _load_pipeline_settings

    if issue := _market_hold(row):
        return issue
    settings = _load_pipeline_settings()
    if not settings.get("gate_multi_tf_sweep_enabled", True) or not settings.get("gate_multi_tf_sweep_required", True):
        return {"status": "passed", "skipped": True}
    sid = str(row["id"])
    required = positive_int(settings.get("gate_multi_tf_min_timeframes"), 3)
    ok, reason, observed = _check_multi_tf_backtests(sid, required)
    if ok:
        return {"status": "passed", "timeframes": observed}
    selection = str(row.get("timeframe") or "").strip().lower()
    configured = settings.get("gate_sweep_timeframes") or []
    if isinstance(configured, str):
        configured = configured.split(",")
    if not isinstance(configured, (list, tuple)):
        configured = []
    options = {str(tf).strip().lower() for tf in configured} & INTERVAL_TO_MS.keys()
    if len(options.union(observed)) < required or selection not in INTERVAL_TO_MS:
        return {
            "status": "blocked_operator", "reason_code": "missing_evidence", "merit": False, "retryable": False,
            "message": f"{reason} Select at least {required} supported timeframes in Settings, then retry.",
        }
    # Legacy replay optimizers may have used another interval. Its approved
    # scored dates are already expressed in the strategy's own candle opens.
    window = workflow.get("_paper_replay_coverage_window") or window
    start, end = str(window.get("start") or "").strip(), str(window.get("end") or "").strip()
    from datetime import datetime, timedelta, timezone

    try:
        begin = datetime.fromisoformat(start)
        finish = datetime.fromisoformat(end)
        begin = begin if begin.tzinfo else begin.replace(tzinfo=timezone.utc)
        finish = finish if finish.tzinfo else finish.replace(tzinfo=timezone.utc)
        if finish <= begin:
            raise ValueError("Reversed confirmation window")
        # The source's final open covers one full candle. Include the smaller
        # bars inside it but never a larger one that closes after this stop.
        stop = finish + timedelta(milliseconds=INTERVAL_TO_MS[selection])
    except (ValueError, OverflowError):
        return {
            "status": "blocked_operator", "reason_code": "missing_evidence", "merit": False, "retryable": False,
            "message": f"{reason} Restart validation to establish an independent confirmation window.",
        }
    symbol = str(row.get("symbol") or "")
    params = _loads(row.get("params"), {})
    duration = stage_backtest_duration_days("timeframe_sweep")
    # Nearest intervals first. Stop as soon as the configured count is met.
    intervals = sorted(options.difference(observed, {selection}),
                       key=lambda tf: (abs(math.log(INTERVAL_TO_MS[tf] / INTERVAL_TO_MS[selection])), tf))
    errors: dict[str, str] = {}
    needs_data: list[str] = []
    incompatible: list[str] = []
    for tf in intervals:
        check_work_budget()
        target_step = timedelta(milliseconds=INTERVAL_TO_MS[tf])
        if stop - begin < target_step:
            errors[tf] = "No complete candle fits inside the confirmation period."
            continue
        target_end = (stop - target_step).isoformat()
        issue = _data_quality_block(symbol, tf, duration, start=start, end=target_end)
        if issue:
            needs_data.append(tf)
            errors[tf] = str(issue["message"])
            continue
        try:
            post_backtest_submit(BacktestSubmitBody(
                strategy_id=sid, strategy_name=row.get("name"), symbol=symbol, timeframe=tf, params=params,
                start=start, end=target_end, whole_window=True, as_of=_workflow_as_of(workflow),
            ), skip_auto_trash=True, timeframe_coverage=True)
        except Exception as exc:
            failure = _classify_exception(exc)
            if failure["status"] == "blocked_operator":
                return failure
            if failure["status"] == "blocked_runtime":
                return {**failure, "merit": False, "reason_code": "missing_evidence"}
            if failure["status"] == "blocked_data":
                needs_data.append(tf)
            elif failure["reason_code"] == "invalid_strategy_code":
                incompatible.append(tf)
            errors[tf] = str(failure["message"])
            continue
        ok, reason, observed = _check_multi_tf_backtests(sid, required)
        if ok:
            return {"status": "passed", "timeframes": observed}
        if tf not in observed:
            errors[tf] = "No current, traded measurement on this interval."
    # Ask for missing history only after trying ready alternatives. A series
    # that cannot be repaired automatically must not loop or cost a strike.
    if needs_data:
        from forven.dataeng.coverage import ensure_coverage

        days = max(1, math.ceil((datetime.now(timezone.utc) - begin).total_seconds() / 86400))
        for tf in needs_data:
            check_work_budget()
            try:
                result = ensure_coverage(symbol, tf, days, require_request_evidence=True)
            except Exception as exc:
                errors[tf] = str(exc)
                continue
            if result.get("status") == "backfilling" or result.get("seeded"):
                return {
                    "status": "blocked_data", "merit": False, "retryable": True,
                    "reason_code": "awaiting_data_backfill", "errors": errors,
                    "message": f"{reason} Waiting for the {symbol} {tf} history to be repaired.",
                }
    if incompatible and len(incompatible) == len(intervals):
        return {
            "status": "failed_gate", "merit": False, "retryable": False,
            "reason_code": "insufficient_interval_evidence", "errors": errors,
            "message": f"{reason} Correct the strategy code for {', '.join(incompatible)} and revalidate.",
        }
    return {
        "status": "blocked_operator", "merit": False, "retryable": False,
        "reason_code": "missing_evidence", "errors": errors,
        "message": f"{reason} Verify the market history and traded intervals, then retry this step.",
    }


def run_timeframe_sweep(workflow: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    row = _strategy_row(str(workflow.get("strategy_id") or ""))
    if not row:
        return {"status": "blocked_runtime", "message": "strategy not found", "retryable": True}
    if issue := _market_hold(row):
        return issue
    if workflow.get("id"):
        # A drain-exempt data wait resets attempt_count. Only a previously
        # completed confirmation distinguishes coverage from initial selection.
        try:
            confirmation = _latest_step_output(str(workflow["id"]), "confirmation_backtest")
        except ValueError:
            confirmation = {}
        if confirmation.get("result_id"):
            _, window = _workflow_optimization_windows(workflow)
            return _complete_timeframe_coverage(workflow, row, window)
    settings = _workflow_settings(workflow)
    workflow_cfg = settings.get("workflow") if isinstance(settings.get("workflow"), dict) else {}
    sweep_timeframes = workflow_cfg.get("sweep_timeframes") if isinstance(workflow_cfg.get("sweep_timeframes"), list) else ["15m", "1h", "4h", "1d"]
    params = _loads(row.get("params"), {})
    if not isinstance(params, dict):
        params = {}
    declared_timeframe = str(params.get("_timeframe") or "").strip()
    if declared_timeframe:
        # A declared timeframe is a contract (see _best_sweep_result): no other
        # timeframe can be judged, so no backtests are spent on them.
        sweep_timeframes = [declared_timeframe]
    try:
        calendar = _screen_calendar(workflow)
    except ValueError as exc:
        return _calendar_hold(str(exc))
    existing = _existing_backtest_timeframes(
        str(row["id"]),
        params=params,
        since=str(workflow.get("created_at") or "").strip() or None,
        as_of=_workflow_as_of(workflow),
        calendar=calendar,
        result_id=str(_latest_step_output(workflow["id"], "quick_screen").get("result_id") or "") if calendar else None,
    )
    submitted: list[str] = []
    skipped: list[str] = []
    errors: list[dict[str, str]] = []

    from forven.api_core import BacktestSubmitBody, stage_backtest_duration_days
    from forven.policy import is_nonresult_validation_row

    sweep_duration_days = calendar.sweep_days if calendar else stage_backtest_duration_days("timeframe_sweep")
    sweep_symbol = str(row.get("symbol") or "BTC/USDT")
    widened_windows: dict[str, int] = {}
    result_ids: dict[str, str] = {}

    for timeframe in sweep_timeframes:
        check_work_budget()
        tf = str(timeframe or "").strip()
        if not tf:
            continue
        if tf.lower() in existing:
            skipped.append(tf)
            continue
        try:
            window = calendar.screen_window(tf, sweep_duration_days) if calendar else {}
            if calendar and (issue := _data_quality_block(sweep_symbol, tf, sweep_duration_days, **window)):
                errors.append({"timeframe": tf, "error": issue["message"]})
                continue
            response = _submit_backtest(
                BacktestSubmitBody(
                    strategy_id=row["id"],
                    strategy_name=row.get("name"),
                    symbol=sweep_symbol,
                    timeframe=tf,
                    params=params,
                    duration_days=sweep_duration_days,
                    as_of=_workflow_as_of(workflow),
                    **window,
                ),
                skip_auto_trash=True,
            )
            result_id = response.get("result_id") if isinstance(response, dict) else None
            metrics = response.get("metrics") if isinstance(response, dict) else None
            if not isinstance(metrics, dict) or not metrics:
                metrics = _load_result_metrics(result_id)
            if (
                not result_id or not metrics
                or is_nonresult_validation_row(metrics, response)
                or is_nonresult_validation_row(response, {})
            ):
                errors.append({"timeframe": tf, "error": "backtest returned no completed evidence"})
                continue
            submitted.append(tf)
            # Fair-sample rule: a timeframe whose window holds too few trades is
            # widened like the quick screen, on the history already stored.
            widened = _widen_quick_screen_window(
                workflow, row, symbol=sweep_symbol, timeframe=tf, params=params,
                base_days=sweep_duration_days, result_id=str(result_id), metrics=metrics,
                wait_for_backfill=False, calendar=calendar,
            )
            if widened.get("status") == "blocked_operator":
                return widened
            if widened.get("window_days", sweep_duration_days) != sweep_duration_days:
                widened_windows[tf] = int(widened["window_days"])
            result_ids[tf] = str(widened.get("result_id") or result_id)
        except Exception as exc:
            if _pin_failure(exc):
                return _classify_exception(exc)
            errors.append({"timeframe": tf, "error": str(getattr(exc, "detail", exc))})

    check_work_budget()
    if not submitted and not skipped:
        return {
            "status": "blocked_runtime",
            "message": "timeframe sweep produced no completed evidence",
            "errors": errors,
            "retryable": True,
        }
    return {
        "status": "passed",
        "submitted": submitted,
        "result_ids": result_ids,
        "skipped": skipped,
        "errors": errors,
        "total_timeframes": len(sweep_timeframes),
        **({"widened_windows": widened_windows} if widened_windows else {}),
    }


def _superseded_screen_ids(rows: list[sqlite3.Row], fair_sample: bool) -> set[str]:
    """A repaired measurement replaces a partial score for the exact same request.

    Engine, parameters and workflow cutoff already match. Preserve other markets,
    windows and all complete measurements, even when the new result scored lower.
    """
    if len(rows) < 2:
        return set()
    groups: dict[tuple[str, ...], list[sqlite3.Row]] = {}
    for row in rows:
        config = _loads(row["config_json"], {})
        key = (str(row["symbol"]).upper(), str(row["timeframe"]).lower(),
               *(str(config.get(k)) for k in ("start", "end", "duration_days", "as_of")))
        groups.setdefault(key, []).append(row)
    superseded: set[str] = set()
    for group in groups.values():
        if len(group) < 2:
            continue
        ordered = [(at, row["serial"], row) for row in group if (at := evidence_timestamp(row["created_at"]))]
        measured = False
        for _, _, row in sorted(ordered, reverse=True):
            metrics = _loads(row["metrics_json"], {})
            if fair_sample:
                observed = quick_screen_rule.screen_measurements(metrics, whole=quick_screen_rule.whole_window(metrics))
                count = quick_screen_rule.whole_window_trades(metrics)
            else:
                observed = quick_screen_rule.screen_measurements(quick_screen_rule.strict_target(metrics))
                count = quick_screen_rule.largest_sample_trades(metrics)
            if count is not None and (count == 0 or not observed.missing_reason()):
                measured = True
            elif measured:
                superseded.add(row["result_id"])
    return superseded


def _best_sweep_result(
    strategy_id: str,
    fallback_tf: str,
    *,
    params: dict[str, Any] | None = None,
    since: str | None = None,
    as_of: str | None = None,
    fair_sample: bool = False,
    calendar: ResearchCalendar | None = None,
    result_ids: set[str] | None = None,
    expected_symbol: str | None = None,
    min_trades: int = 0,
) -> tuple[str, str | None, dict[str, Any]]:
    """Return ``(best_timeframe, best_result_id, best_metrics)`` across all persisted
    plain backtests for the strategy, scored sharpe-first with tie-breaks on trade
    count and return.

    This is the best-of-N timeframe selection: it lets a caller judge / optimize the
    strategy on the timeframe where its edge actually lives rather than the single
    author-declared/default timeframe. ``run_quick_screen_gate`` uses it (since the
    timeframe_sweep now runs before the gate, definition v3) and so does
    ``run_validation_optimization``. Rows with empty metrics are ignored; if none are
    usable the fallback timeframe is returned with no result and empty metrics.

    Prefer-declared bias: the declared timeframe (``fallback_tf``) is the reference
    context. A NON-declared timeframe wins the crown only when it beats the declared
    context's score AND carries positive Sharpe — a negative off-declared context must
    never displace the author's timeframe (S06895, 2026-07-11: the declared-4h row
    missed the degeneracy floor by one trade and the strategy was crowned, judged,
    and merit-archived on a Sharpe −2.40 1h context it never declared). When the
    declared row exists but is degeneracy-skipped and every survivor is negative,
    the declared context is returned rather than crowning a negative one. A genuinely
    better positive off-declared timeframe still wins — the enhancement stands.

    Except when ``params`` DECLARE ``_timeframe``: that declaration is a contract (the
    author, or the idea a created strategy tests, named the timeframe up front), so
    only the declared context is judged. Crowning a better-looking timeframe after
    seeing the results is selection bias. A degenerate or missing declared slice
    comes back UNMEASURED, so the gate judges the declared row's own numbers (or
    resubmits it) without persisting a degenerate slice.

    ``fair_sample`` (the 2026-10 quick-screen rule): each timeframe is judged on its
    widest window only (the quick_screen step and the sweep widen a thin window, and
    picking the best-looking of several windows would be selection again), and rows
    are scored and floored on the whole window rather than the out-of-sample slice."""
    from forven.db import get_db

    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT br.rowid AS serial, result_id, symbol, timeframe, metrics_json, config_json, created_at
            FROM backtest_results br
            WHERE strategy_id = ?
              AND {VISIBLE_BASELINE_SQL}
            """,
            (strategy_id,),
        ).fetchall()

    best_tf = str(fallback_tf or "1h").strip() or "1h"
    # The author's declaration comes from the IMMUTABLE params (_timeframe) when
    # available: strategies.timeframe (fallback_tf) is overwritten by
    # _persist_quick_screen_winner, so after one legitimate crowning a re-sweep
    # reading only the column would defend the previously-crowned timeframe
    # instead of the author's.
    declared_display = (
        str((params or {}).get("_timeframe") or "").strip() or best_tf
    )
    declared_tf = declared_display.lower()
    explicitly_declared = bool(str((params or {}).get("_timeframe") or "").strip())
    best_result_id: str | None = None
    best_metrics: dict[str, Any] = {}
    best_score = float("-inf")
    best_sharpe = float("-inf")
    declared_score = float("-inf")
    declared_pick: tuple[str, str | None, dict[str, Any]] | None = None
    # Least-degenerate fallback, used ONLY if no context clears the validity floor —
    # so a strategy that genuinely can't trade anywhere is judged (and failed) on its
    # most-traded context, never crowned by a lucky 4-trade slice.
    fb_tf, fb_result_id, fb_metrics, fb_trades = best_tf, None, {}, -1.0
    from forven.policy import is_degenerate_backtest_metrics
    from forven.strategies.execution_costs import selection_funding_incomplete
    from forven.symbols import normalize_symbol

    market = normalize_symbol(expected_symbol).symbol if expected_symbol else None
    eligible = [
        row for row in rows
        if (result_ids is None or row["result_id"] in result_ids)
        and (not market or normalize_symbol(row["symbol"]).symbol == market)
        and _usable_sweep_artifact(row)
        and (params is None or _current_sweep_artifact(
            row, params=params, since=since, as_of=as_of, calendar=calendar,
        ))
    ]
    if fair_sample:
        eligible = _widest_window_rows(eligible)
    superseded = _superseded_screen_ids(eligible, fair_sample) if params is not None else set()
    for row in eligible:
        if row["result_id"] in superseded:
            continue
        metrics = _loads(row["metrics_json"], {})
        if not isinstance(metrics, dict) or not metrics:
            continue
        if fair_sample:
            whole = quick_screen_rule.whole_window(metrics)
            trades = quick_screen_rule.whole_window_trades(metrics) or 0.0
            sharpe = _metric(whole, "sharpe", "sharpe_ratio", default=0.0)
            total_return = _metric(whole, "total_return_pct", "total_return", default=0.0)
        else:
            trades = _metric(metrics, "total_trades", default=0.0)
            sharpe = _metric(metrics, "sharpe_ratio", "sharpe", default=0.0)
            total_return = _metric(metrics, "total_return_pct", "total_return", default=0.0)
        tf = str(row["timeframe"] or best_tf).strip() or best_tf
        rid = str(row["result_id"]) if row["result_id"] else None
        if tf.lower() != declared_tf:
            # A thin or unpriced alternative cannot displace the author's
            # interval. Its own evidence still follows normal screen policy.
            count = trades if fair_sample else _quick_screen_trade_count(metrics)
            if (count is None or count < min_trades or selection_funding_incomplete(metrics)):
                continue
        if float(trades) > fb_trades:
            fb_tf, fb_result_id, fb_metrics, fb_trades = tf, rid, metrics, float(trades)
        # Validity floor: a too-few-trade / zero-in-sample-trade slice yields a lucky
        # high Sharpe that swamps this Sharpe-dominated score and contaminates the
        # strategy's stored metrics (the gate then reads IS Sharpe 0.00 and rejects).
        # Such a slice can never be the sweep winner.
        if is_degenerate_backtest_metrics(
            {**metrics, "total_trades": trades} if fair_sample else metrics
        ):
            continue
        score = sharpe * 10.0 + min(trades, 100.0) * 0.01 + total_return * 0.01
        if tf.lower() == declared_tf and score > declared_score:
            declared_score = score
            declared_pick = (tf, rid, metrics)
        if score > best_score:
            best_score = score
            best_sharpe = float(sharpe)
            best_tf, best_result_id, best_metrics = tf, rid, metrics
    if explicitly_declared:
        return declared_pick if declared_pick is not None else (declared_display, None, {})
    # No context cleared the validity floor: judge on the most-traded context
    # (never crowned by a lucky slice — see fb comment above).
    if best_score == float("-inf"):
        return fb_tf, fb_result_id, fb_metrics
    # Prefer-declared bias (see docstring). Declared rows join the same global
    # max, so when the winner is off-declared the load-bearing quality bar is
    # POSITIVE Sharpe (the score comparison only breaks exact ties).
    if declared_pick is not None and best_tf.lower() != declared_tf:
        if not (best_score > declared_score and best_sharpe > 0.0):
            return declared_pick
    if declared_pick is None and best_sharpe <= 0.0:
        # Every survivor is negative and the declared context is unmeasured
        # (absent or degeneracy-skipped): return the declared timeframe
        # UNMEASURED — no result id, no metrics — so the caller's gate takes the
        # retryable missing-evidence path instead of judging/persisting a
        # context the author never declared, or contaminating strategies.metrics
        # with a degenerate lucky slice.
        return declared_display, None, {}
    return best_tf, best_result_id, best_metrics


def _best_sweep_timeframe(
    strategy_id: str,
    fallback: str,
    *,
    params: dict[str, Any] | None = None,
    since: str | None = None,
    as_of: str | None = None,
    fair_sample: bool = False,
) -> str:
    best_tf, _result_id, _metrics = _best_sweep_result(
        strategy_id,
        fallback,
        params=params,
        since=since,
        as_of=as_of,
        fair_sample=fair_sample,
    )
    return best_tf


def _row_window_days(row: Any) -> float | None:
    """Calendar days a backtest row's configured window spans (start to end)."""
    from datetime import datetime, timezone

    config = _loads(row["config_json"], {})
    if not isinstance(config, dict):
        return None
    try:
        start = datetime.fromisoformat(str(config.get("start") or "").replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(config.get("end") or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return max(0.0, (end - start).total_seconds() / 86400.0)


def _widest_window_rows(rows: list[Any]) -> list[Any]:
    """Per timeframe, only the rows run on that timeframe's widest window.

    Rows whose window cannot be read are kept: they predate nothing the widening
    produces, and dropping them could leave a timeframe unmeasured.
    """
    widest: dict[str, float] = {}
    spans: list[tuple[Any, str, float | None]] = []
    for row in rows:
        tf = str(row["timeframe"] or "").strip().lower()
        span = _row_window_days(row)
        spans.append((row, tf, span))
        if span is not None:
            widest[tf] = max(widest.get(tf, 0.0), span)
    return [
        row for row, tf, span in spans
        if span is None or span >= widest.get(tf, 0.0) - _WIDEN_MIN_EXTRA_DAYS
    ]


def _persist_quick_screen_winner(
    strategy_id: str, timeframe: str, metrics: dict[str, Any], *, expected: dict[str, Any] | None = None,
) -> bool:
    """Persist the best-of-N winning timeframe + its metrics onto the strategy row.

    The brain's quick-screen overfitting guardrails read ``strategies.metrics`` (not a
    specific backtest row), so to judge the BEST timeframe honestly — under the same
    thresholds — we promote that timeframe's real metrics here before transitioning.
    The timeframe is also persisted so every downstream step (optimization,
    confirmation, walk-forward, paper) runs on the timeframe the strategy was judged on.
    Do not judge stale strategy metrics if the candidate changed during selection."""
    tf = str(timeframe or "").strip()
    if not strategy_id or not tf or not isinstance(metrics, dict) or not metrics:
        return False
    try:
        from datetime import datetime, timezone

        from forven.db import get_db_immediate

        now = datetime.now(timezone.utc).isoformat()
        with get_db_immediate() as conn:
            if not _may_write_candidate(conn, strategy_id, expected):
                return False
            updated = conn.execute(
                """UPDATE strategies SET timeframe = ?, metrics = ?, updated_at = ?
                   WHERE id = ?
                     AND LOWER(TRIM(COALESCE(stage, status, ''))) IN
                         ('quick_screen', 'researching', 'developing', 'gauntlet', 'backtesting')""",
                (tf, json.dumps(metrics), now, strategy_id),
            )
            return updated.rowcount == 1
    except Exception as exc:  # noqa: BLE001
        log.warning("quick_screen_gate: failed to persist best-of-N winner for %s: %s", strategy_id, exc)
        return False


def _best_params_from_optimization_payload(payload: dict[str, Any]) -> dict[str, Any]:
    metrics = payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {}
    config = payload.get("config") if isinstance(payload.get("config"), dict) else {}
    for candidate in (
        metrics.get("best_params"),
        config.get("params"),
        config.get("best_params"),
    ):
        if isinstance(candidate, dict) and candidate:
            return dict(candidate)
    return {}


def _expire_pending_optimization(payload: dict[str, Any]) -> bool:
    """Close only the exact pending placeholder reviewed by this poll."""
    from datetime import datetime, timezone

    from forven.db import get_db

    failure = {
        "status": "failed", "reason_code": "optimization_expired",
        "error": "Optimization exceeded its allowed run time or had an invalid creation time",
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }
    with get_db() as conn:
        changed = conn.execute(
            """UPDATE backtest_results SET metrics_json=?, config_json=?
               WHERE result_id=? AND strategy_id=? AND result_type='optimization'
                 AND created_at IS ? AND metrics_json IS ? AND config_json IS ?
                 AND NULLIF(TRIM(deleted_at), '') IS NULL
                 AND NOT EXISTS (SELECT 1 FROM backtest_result_trash t WHERE t.result_id=backtest_results.result_id)""",
            (json.dumps({**payload["metrics"], **failure}), json.dumps({**payload["config"], **failure}),
             payload["result_id"], payload["strategy_id"], payload["created_at"],
             payload["_stored_metrics"], payload["_stored_config"]),
        )
    return bool(changed.rowcount)


def _optimization_issue(message: str, *, cancelled: bool = False) -> dict[str, Any]:
    return {
        "status": "blocked_operator" if cancelled else "blocked_runtime",
        "reason_code": "optimization_cancelled" if cancelled else "optimization_result_unavailable",
        "retryable": not cancelled, "merit": False,
        "message": message + (
            ". Retry this step manually to run a new optimization." if cancelled
            else ". Check optimization history before the next retry."
        ),
    }


def run_validation_optimization(workflow: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    row = _strategy_row(str(workflow.get("strategy_id") or ""))
    if not row:
        return {"status": "blocked_runtime", "message": "strategy not found", "retryable": True}
    if issue := _market_hold(row):
        return issue

    current_output = _loads(step.get("output_json"), {})
    if not isinstance(current_output, dict):
        return _optimization_issue("The optimization handle is unreadable")
    direct_id = str(step.get("result_id") or "").strip()
    nested_id = str(current_output.get("result_id") or "").strip()
    if direct_id and nested_id and direct_id != nested_id:
        return _optimization_issue("The recorded optimization result IDs disagree")
    result_id = direct_id or nested_id
    if result_id:
        payload = _load_result_payload(result_id)
        if payload.get("deleted"):
            return _optimization_issue("The optimization was moved to Trash", cancelled=True)
        if not payload or (
            "strategy_id" in payload and (
                payload["strategy_id"] != row["id"] or payload.get("result_type") != "optimization"
            )
        ):
            return _optimization_issue("The recorded optimization result is missing or belongs to another run")
        metrics = payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {}
        config = payload.get("config") if isinstance(payload.get("config"), dict) else {}
        expected_tf = str(current_output.get("timeframe") or "").strip().lower()
        actual_tf = str(payload.get("timeframe") or config.get("timeframe") or "").strip().lower()
        if actual_tf and expected_tf and actual_tf != expected_tf:
            return _optimization_issue("The optimization result and submitted timeframe disagree")
        selected_tf = actual_tf or expected_tf or row.get("timeframe")
        statuses = {str(item.get("status") or "").strip().lower() for item in (metrics, config)} - {""}
        if statuses & {"cancelled", "canceled"}:
            return _optimization_issue("The optimization was cancelled", cancelled=True)
        if len(statuses) > 1:
            return _optimization_issue("The optimization status is inconsistent")
        persisted_status = next(iter(statuses), "")
        if persisted_status in {"running", "queued", "pending"}:
            age = _async_result_age_minutes(payload.get("created_at"))
            # Absolute cap: a result stuck 'running' (a zombied optimization worker
            # that never wrote a terminal status) would otherwise be polled forever —
            # the step heartbeat refreshes started_at so stale-step recovery never
            # fires, wedging this workflow and its dependents. Past the cap, abandon
            # the dead result and re-submit a fresh optimization. Wired (Settings > Lab).
            if age is None or age > _async_result_max_age_minutes():
                if not _expire_pending_optimization(payload):
                    return {
                        "status": "running", "result_id": result_id, "timeframe": selected_tf,
                        "message": "The optimization changed during review. Checking the latest result next.",
                    }
                if age is None:
                    return _optimization_issue("The pending optimization has an invalid creation time")
                log.warning(
                    "validation_optimization: abandoning stale-'running' result %s for %s — re-submitting",
                    result_id, row["id"],
                )
                result_id = None
            else:
                return {
                    "status": "running", "result_id": result_id, "timeframe": selected_tf,
                    "message": "optimization still running",
                }
        if persisted_status in {"failed", "error"}:
            err = str(metrics.get("error") or config.get("error") or "optimization failed")
            if (metrics.get("reason_code") or config.get("reason_code")) == "insufficient_evidence":
                return {
                    "status": "blocked_data", "result_id": result_id, "message": err,
                    "reason_code": "insufficient_evidence", "retryable": False, "merit": False,
                    "history_requirements": config.get("history_requirements"),
                }
            # A server-restart interruption is transient infra, not a real failure:
            # the worker thread was killed mid-run and the result was flagged failed
            # on startup. Drop the dead result and re-submit a FRESH optimization
            # (fall through below) instead of polling the corpse every tick — which
            # burned the 8-retry budget and archived the strategy. Genuine failures
            # keep the bounded-retry path.
            if _is_restart_interrupted(err):
                log.info(
                    "validation_optimization: re-submitting after restart-interrupted job for %s",
                    row["id"],
                )
                result_id = None
            else:
                return {
                    "status": "blocked_runtime", "result_id": result_id, "message": err, "retryable": True,
                    "merit": False, "reason_code": "optimization_failed",
                }
        if result_id:
            if persisted_status not in {"", "success", "succeeded", "completed", "passed", "done"}:
                return _optimization_issue("The optimization has no recognized final status")
            best_params = _best_params_from_optimization_payload(payload)
            if not best_params:
                return _optimization_issue("The completed optimization has no selected parameters")
            return {
                "status": "passed", "result_id": result_id, "best_params": best_params, "timeframe": selected_tf,
            }

    params = _loads(row.get("params"), {})
    if not isinstance(params, dict):
        params = {}
    try:
        calendar = _screen_calendar(workflow)
    except ValueError as exc:
        return _calendar_hold(str(exc))
    if calendar:
        # Do not pick a second winner from a database that may now also
        # contain later manual runs. Use exactly what the screen gate saw.
        screen = _latest_step_output(workflow["id"], "quick_screen_gate")
        timeframe = str(screen.get("selection_timeframe") or "")
        if not timeframe or timeframe != row.get("timeframe") or not isinstance(screen.get("metrics"), dict):
            return _calendar_hold("The chosen screen interval or measurements changed before optimization.")
    else:
        timeframe = _best_sweep_timeframe(
            str(row["id"]),
            str(row.get("timeframe") or "1h"),
            params=params,
            since=str(workflow.get("created_at") or "").strip() or None,
            as_of=_workflow_as_of(workflow),
            fair_sample=not quick_screen_rule.is_strict(_workflow_settings(workflow).get("quick_screen")),
        )

    try:
        from forven.api_core import OptimizationSubmitBody, stage_backtest_duration_days
        from forven.gauntlet.history import optimization_history_requirements
        from datetime import datetime, timedelta, timezone

        history = optimization_history_requirements(
            str(row["id"]), timeframe, stage_backtest_duration_days("optimization"),
            _workflow_settings(workflow),
            **({"calendar": calendar, "screen_metrics": screen["metrics"]} if calendar else {}),
        )
        if history.get("insufficient_reserve"):
            return {
                "status": "blocked_data", "retryable": False, "merit": False,
                "reason_code": "insufficient_evidence", "history_requirements": history,
                "message": "The selected interval needs more independent history than the screen reserved.",
            }
        if history["exceeds_validation_capacity"]:
            return {
                "status": "blocked_data", "retryable": False, "merit": False,
                "reason_code": "insufficient_evidence", "history_requirements": history,
                "message": "Required independent validation history exceeds the supported 50,000-bar window",
            }
        if calendar:
            window = calendar.optimizer_window(history)
        else:
            end = str(workflow.get("created_at") or "").strip() or datetime.now(timezone.utc).isoformat()
            start = datetime.fromisoformat(end.replace("Z", "+00:00")) - timedelta(days=history["duration_days"])
            window = {"start": start.isoformat(), "end": end}

        from forven.dataeng.coverage import ensure_coverage

        # Request the full pre-selection window, including the age of this
        # workflow. A completed incremental refresh is not evidence that older
        # history was requested and found unavailable.
        start_time = evidence_timestamp(window["start"])
        required_days = max(history["duration_days"], int((datetime.now(timezone.utc) - start_time).total_seconds() / 86400) + 1)
        coverage = ensure_coverage(
            row.get("symbol") or "BTC/USDT", timeframe, required_days,
            require_request_evidence=True,
        )
        if coverage.get("status") == "backfilling" or coverage.get("backfill_error"):
            return {
                "status": "blocked_data", "retryable": True, "merit": False,
                "reason_code": "awaiting_data_backfill", "coverage": coverage,
                "message": "Requesting history for independent validation before parameter selection",
            }

        # Coverage checks can take time. Do not submit a replacement if an
        # operator cancelled the workflow or a different attempt now owns it.
        if step.get("status") == "running" and step.get("id"):
            from forven.db import get_db

            with get_db() as conn:
                owned = conn.execute(
                    """SELECT 1 FROM gauntlet_steps st JOIN gauntlet_workflows w ON w.id=st.workflow_id
                       JOIN strategies s ON s.id=w.strategy_id
                       WHERE st.id=? AND st.status='running' AND st.started_at IS ? AND st.attempt_count=?
                         AND w.id=? AND w.status='running' AND s.id=? AND s.stage IN ('quick_screen','gauntlet')""",
                    (step["id"], step.get("started_at"), step["attempt_count"], workflow["id"], row["id"]),
                ).fetchone()
            if not owned:
                return _optimization_issue("The workflow no longer owns this optimization", cancelled=True)
        response = _submit_optimization(
            OptimizationSubmitBody(
                strategy_id=row["id"],
                strategy_name=row.get("name"),
                symbol=row.get("symbol") or "BTC/USDT",
                timeframe=timeframe,
                duration_days=history["duration_days"],
                minimum_validation_bars=history["minimum_validation_bars"],
                as_of=_workflow_as_of(workflow),
                **window,
            )
        )
    except Exception as exc:
        return _classify_exception(exc)

    if isinstance(response, dict) and response.get("reason_code") == "optimization_capacity":
        return response
    if not isinstance(response, dict) or not str(response.get("result_id") or "").strip():
        return _optimization_issue("The optimizer did not return a result ID")
    result_id = str(response["result_id"]).strip()
    submitted_status = str(response.get("status") or "").strip().lower()
    if submitted_status in {"cancelled", "canceled"}:
        return _optimization_issue("The optimization was cancelled", cancelled=True)
    if submitted_status in {"error", "failed"}:
        return _optimization_issue(str(response.get("error") or "Optimization submission failed"))
    # A queued response may contain defaults. Only a completed run may
    # contribute selected parameters. Async results are verified on the poll.
    best_params = response.get("best_params") if isinstance(response.get("best_params"), dict) else {}
    if submitted_status not in {"", "success", "succeeded", "completed", "passed", "done"}:
        best_params = {}
    if best_params:
        return {
            "status": "passed",
            "result_id": result_id,
            "best_params": best_params,
            "timeframe": timeframe,
        }
    return {
        "status": "running",
        "result_id": result_id,
        "timeframe": timeframe,
        "message": "optimization submitted",
    }


def _latest_step_output(workflow_id: str, step_key: str) -> dict[str, Any]:
    import sqlite3

    from forven.db import get_db
    from forven.gauntlet.store import _rescrub_json_text

    if not workflow_id:
        raise ValueError("Missing workflow ID")
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT st.output_json FROM gauntlet_workflows w LEFT JOIN gauntlet_steps st "
                "ON st.workflow_id = w.id AND st.step_key = ? WHERE w.id = ?",
                (step_key, workflow_id),
            ).fetchone()
    except sqlite3.OperationalError as exc:
        # A read before initial setup has no workflow. Preserve get_workflow_detail's
        # missing-ID contract without creating tables for every poll.
        if "no such table: gauntlet_" in str(exc):
            raise ValueError(f"workflow {workflow_id!r} not found") from exc
        raise
    if row is None:
        raise ValueError(f"workflow {workflow_id!r} not found")
    parsed = _loads(_rescrub_json_text(row["output_json"]), {})
    return parsed if isinstance(parsed, dict) else {}


def run_apply_optimized_defaults(workflow: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    strategy_id = str(workflow.get("strategy_id") or "")
    row = _strategy_row(strategy_id)
    if not row:
        return {"status": "blocked_runtime", "message": "strategy not found", "retryable": True}
    if issue := _market_hold(row):
        return issue

    # Operator-owned (paper/live) strategies have their stored default params and
    # metrics FROZEN against automated writers. Skip the optimized-defaults apply
    # with a benign pass so the workflow is NOT marked failed_gate and no
    # params/metrics overwrite occurs.
    from forven.brain import stage_is_param_locked

    if stage_is_param_locked(row.get("stage")):
        log.info(
            "params locked: strategy %s at stage %s; optimized-defaults apply skipped",
            strategy_id, str(row.get("stage") or "").strip().lower(),
        )
        # status "passed" (not "skipped"): resume_workflow's outcome dispatch only
        # recognises a fixed status set — an unknown "skipped" falls through to a
        # failed_gate block. A benign pass completes the step without writing
        # params/metrics and without failing the workflow.
        return {
            "status": "passed",
            "skipped": True,
            "message": "strategy is operator-owned (paper/live); optimized-defaults apply skipped",
        }

    optimization_output = _latest_step_output(str(workflow.get("id") or ""), "validation_optimization")
    best_params = optimization_output.get("best_params") if isinstance(optimization_output.get("best_params"), dict) else {}
    result_id = str(optimization_output.get("result_id") or "").strip() or None
    optimized_timeframe = str(optimization_output.get("timeframe") or "").strip() or None
    if not best_params and result_id:
        payload = _load_result_payload(result_id)
        best_params = _best_params_from_optimization_payload(payload)
        config = payload.get("config") if isinstance(payload.get("config"), dict) else {}
        optimized_timeframe = optimized_timeframe or str(config.get("timeframe") or "").strip() or None
    if not best_params:
        return {"status": "blocked_runtime", "message": "optimized params are not available yet", "retryable": True}

    current_params = _loads(row.get("params"), {})
    if not isinstance(current_params, dict):
        current_params = {}
    current_metrics = _loads(row.get("metrics"), {})
    if not isinstance(current_metrics, dict):
        current_metrics = {}
    new_params = {**current_params, **best_params}

    # Acceptance gate (the single chokepoint): load the persisted optimizer
    # outcome (status/validated/wfa_verdict) for the precheck; the gate then runs
    # a fresh held-out baseline-vs-candidate bake-off and only writes on a win.
    optimization_metrics: dict = {}
    if result_id:
        _payload = _load_result_payload(result_id)
        if isinstance(_payload, dict):
            _m = _payload.get("metrics") if isinstance(_payload.get("metrics"), dict) else {}
            _c = _payload.get("config") if isinstance(_payload.get("config"), dict) else {}
            optimization_metrics = {**_m, **_c}
    if issue := _independent_window_issue(workflow, row, _payload if result_id else {}):
        return issue

    from forven.db import get_db_immediate
    from forven.gauntlet.store import add_artifact
    from forven.strategies.optimization_acceptance import apply_optimized_params_if_accepted

    def _write_optimized(decision):
        applied_metrics = dict(current_metrics)
        applied_metrics["gauntlet_optimized_params_source"] = result_id
        applied_metrics["gauntlet_optimized_params_applied"] = True
        applied_metrics["gauntlet_optimized_acceptance"] = decision.as_record()
        if optimized_timeframe:
            applied_metrics["gauntlet_optimized_timeframe"] = optimized_timeframe
        with get_db_immediate() as conn:
            if not _may_write_candidate(conn, strategy_id, row):
                raise _ReplacedCandidate("Strategy changed during optimization or this attempt was superseded.")
            updated = conn.execute(
                """
                UPDATE strategies
                SET params = ?,
                    timeframe = COALESCE(?, timeframe),
                    metrics = ?,
                    updated_at = datetime('now')
                WHERE id = ?
                  AND LOWER(TRIM(COALESCE(stage, status, ''))) IN
                      ('quick_screen', 'researching', 'developing', 'gauntlet', 'backtesting')
                """,
                (
                    json.dumps(new_params, sort_keys=True),
                    optimized_timeframe,
                    json.dumps(applied_metrics, sort_keys=True),
                    strategy_id,
                ),
            )
            if updated.rowcount != 1:
                raise RuntimeError(
                    "strategy entered an operator-owned or terminal stage before optimized params could be applied"
                )
        add_artifact(
            workflow_id=str(workflow.get("id") or ""),
            step_id=str(step.get("id") or "") or None,
            artifact_type="optimized_defaults",
            artifact_key="strategy.params",
            result_id=result_id,
            payload={"old_params": current_params, "new_params": new_params, "timeframe": optimized_timeframe, "acceptance": decision.as_record()},
        )

    outcome = apply_optimized_params_if_accepted(
        strategy_id=strategy_id,
        asset=str(row.get("symbol") or "BTC"),
        strategy_type=_execution_strategy_type(row),
        current_params=current_params,
        candidate_params=new_params,
        write_fn=_write_optimized,
        optimization_metrics=optimization_metrics,
        from_state=row.get("stage"),
        eval_timeframe=optimized_timeframe or row.get("timeframe"),
    )
    if outcome.get("applied"):
        return {
            "status": "passed",
            "result_id": result_id,
            "new_params": new_params,
            "timeframe": optimized_timeframe,
            "acceptance": outcome.get("decision"),
        }

    # "Baseline retained" is a successful outcome — keep the existing (more
    # robust) params, don't fail the workflow, and record why. The audit artifact
    # is best-effort: a recording failure must never turn the safe no-op into a
    # workflow error.
    try:
        add_artifact(
            workflow_id=str(workflow.get("id") or ""),
            step_id=str(step.get("id") or "") or None,
            artifact_type="optimized_defaults_rejected",
            artifact_key="strategy.params",
            result_id=result_id,
            payload={"old_params": current_params, "candidate_params": new_params, "reason": outcome.get("reason"), "acceptance": outcome.get("decision")},
        )
    except Exception as exc:
        log.warning("could not record optimized_defaults_rejected artifact for %s: %s", strategy_id, exc)
    return {
        "status": "passed",
        "baseline_retained": True,
        "result_id": result_id,
        "message": f"Baseline retained: {outcome.get('reason')}",
        "acceptance": outcome.get("decision"),
    }


def run_confirmation_backtest(workflow: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    row = _strategy_row(str(workflow.get("strategy_id") or ""))
    if not row:
        return {"status": "blocked_runtime", "message": "strategy not found", "retryable": True}

    # Freeze the profile after apply_optimized_defaults and before confirmation.
    # Direct diagnostic callers that bypass workflow ordering do not trigger an
    # expensive/mutating selection sweep.
    apply_output = _latest_step_output(str(workflow.get("id") or ""), "apply_optimized_defaults")
    if workflow.get("created_at") and workflow.get("id"):
        optimization = _latest_step_output(workflow["id"], "validation_optimization")
        payload = _load_result_payload(optimization.get("result_id"))
        if issue := _independent_window_issue(workflow, row, payload):
            return issue
        expected = (payload.get("config") or {}).get("validation_window") if _screen_calendar(workflow) else None
    else:
        expected = None
    profile_selection: dict[str, Any] = {"skipped": True, "reason": "apply step not completed"}
    if apply_output:
        try:
            profile_selection = _select_and_persist_execution_profile(
                workflow,
                str(row.get("id") or ""),
            )
        except _ReplacedCandidate:
            return _stale_candidate()
        except Exception as exc:  # noqa: BLE001 — default profile remains safe
            log.warning("pre-validation execution-profile selection failed for %s: %s", row.get("id"), exc)
            profile_selection = {"error": str(exc)}
        row = _strategy_row(str(workflow.get("strategy_id") or "")) or row
    params = _loads(row.get("params"), {})
    if not isinstance(params, dict):
        params = {}
    _selection_window, validation_window = _workflow_optimization_windows(workflow)
    if expected and any(expected.get(key) != validation_window.get(key) for key in ("start", "end")):
        return _calendar_hold("The independent window changed during execution profile selection.")

    try:
        from forven.api_core import BacktestSubmitBody, stage_backtest_duration_days

        response = _submit_backtest(
            BacktestSubmitBody(
                strategy_id=row["id"],
                strategy_name=row.get("name"),
                symbol=row.get("symbol") or "BTC/USDT",
                timeframe=row.get("timeframe") or "1h",
                params=params,
                duration_days=stage_backtest_duration_days("confirmation"),
                start=str(validation_window.get("start") or "").strip() or None,
                end=str(validation_window.get("end") or "").strip() or None,
                as_of=_workflow_as_of(workflow),
                # The optimizer never saw the holdout: score all of it, not
                # its last 30%. Without a holdout the rolling window keeps the
                # usual split.
                whole_window=bool(str(validation_window.get("start") or "").strip()),
            ),
            skip_auto_trash=True,
        )
    except Exception as exc:
        return _classify_exception(exc)
    if not isinstance(response, dict):
        return {"status": "blocked_runtime", "message": "confirmation backtest returned invalid response", "retryable": True}
    response_status = str(response.get("status") or "").lower()
    if response.get("error") or response_status in {"failed", "error", "cancelled"}:
        return {"status": "blocked_runtime", "message": str(response.get("error") or response_status), "retryable": True}
    if response_status in {"queued", "pending", "running"}:
        return {"status": "blocked_runtime", "message": "Confirmation backtest has not completed", "retryable": True}
    confirmation_metrics = (
        response.get("metrics")
        if isinstance(response.get("metrics"), dict)
        else _load_result_metrics(response.get("result_id"))
    )
    if not response.get("result_id") or not confirmation_metrics:
        return {"status": "blocked_runtime", "message": "Confirmation backtest returned no result or metrics", "retryable": True}
    if expected and (
        confirmation_metrics.get("scored_window") != "whole"
        or any(evidence_timestamp(confirmation_metrics.get(f"{key}_date")) != evidence_timestamp(expected[key])
               for key in ("start", "end"))
    ):
        return {
            **_calendar_hold("The confirmation did not score the full reserved period. Check data coverage."),
            "result_id": response["result_id"],
        }
    from forven.gauntlet.recovery import empty_confirmation

    if issue := empty_confirmation(confirmation_metrics, response["result_id"]):
        return issue
    # Backfill an empty display summary for the declared-timeframe path. The
    # paper gate reads the completed step's persisted result directly, even
    # when this summary still describes the winning quick screen.
    try:
        if isinstance(confirmation_metrics, dict) and confirmation_metrics:
            from forven.policy import _resolve_full_sample_trade_count

            current_blob = _loads(
                (_strategy_row(str(row["id"])) or {}).get("metrics"), {}
            )
            if not isinstance(current_blob, dict):
                current_blob = {}
            if _resolve_full_sample_trade_count(current_blob) is None:
                # Overlay the existing blob (robustness score fields written by
                # _recalculate_robustness_score) so the backfill adds performance
                # metrics without erasing the validation bookkeeping.
                merged = dict(confirmation_metrics)
                merged.update(current_blob)
                if not _persist_quick_screen_winner(
                    str(row["id"]), str(row.get("timeframe") or "1h"), merged, expected=row,
                ):
                    return _stale_candidate()
    except Exception as exc:  # noqa: BLE001 — canonical-metrics backfill is best-effort
        log.warning(
            "confirmation_backtest: canonical-metrics backfill failed for %s: %s",
            row.get("id"), exc,
        )
    from forven.gauntlet.worker import current_attempt

    confirmed = {
        "status": "passed", "result_id": response["result_id"], "metrics": confirmation_metrics,
        "execution_profile_selection": profile_selection,
    }
    if current_attempt() and validation_window.get("start") and validation_window.get("end"):
        coverage = _complete_timeframe_coverage(workflow, row, validation_window)
        if coverage["status"] != "passed":
            # Transfer only the unresolved measurements back to the sweep.
            # A data retry must not select a new execution profile or baseline.
            return {**coverage, "result_id": response["result_id"], "completed_confirmation": confirmed}
        confirmed["timeframe_coverage"] = coverage
    return confirmed


def _latest_backtest_result(strategy_id: str) -> dict[str, Any] | None:
    from forven.db import get_db

    with get_db() as conn:
        row = conn.execute(
            f"""
            SELECT result_id, symbol, timeframe, start_date, end_date
            FROM backtest_results br
            WHERE strategy_id = ?
              AND {VISIBLE_BASELINE_SQL}
            ORDER BY julianday(br.created_at) DESC, br.created_at DESC, br.rowid DESC
            LIMIT 1
            """,
            (strategy_id,),
        ).fetchone()
    return dict(row) if row else None


def _baseline_backtest_result(strategy_id: str) -> dict[str, Any] | None:
    """Resolve the robustness baseline for a strategy.

    Prefers the operator-pinned backtest (the strategy's ACTIVE container config)
    so the gauntlet validates the configuration the operator chose — not whatever
    backtest happened to run most recently. Falls back to the most-recent backtest
    when there is no pin (or the pinned row is missing / soft-deleted).
    """
    sid = str(strategy_id or "").strip()
    if not sid:
        return None
    from forven.db import get_db

    try:
        with get_db() as conn:
            pin = conn.execute(
                "SELECT pinned_backtest_id FROM strategies WHERE id = ?", (sid,)
            ).fetchone()
            pinned_id = str((pin["pinned_backtest_id"] if pin else "") or "").strip()
            if pinned_id:
                row = conn.execute(
                    f"""
                    SELECT result_id, symbol, timeframe, start_date, end_date
                    FROM backtest_results br
                    WHERE result_id = ? AND strategy_id = ?
                      AND {VISIBLE_BASELINE_SQL}
                    LIMIT 1
                    """,
                    (pinned_id, sid),
                ).fetchone()
                if row:
                    return dict(row)
    except Exception:
        # Any DB issue resolving the pin degrades to the most-recent backtest
        # (the prior behavior) rather than failing the gauntlet step outright.
        pass
    return _latest_backtest_result(sid)


def _workflow_baseline(workflow: dict[str, Any]) -> dict[str, Any] | None:
    """Use this workflow's confirmation, never an earlier pinned configuration."""
    from forven.db import get_db
    from forven.transition_evidence import confirmation_metrics, workflow_confirmation

    workflow_id = str(workflow.get("id") or "")
    strategy_id = str(workflow.get("strategy_id") or "")
    with get_db() as conn:
        try:
            row = workflow_confirmation(conn, strategy_id)
        except sqlite3.OperationalError as exc:
            if "no such table: gauntlet_workflows" not in str(exc):
                raise
            # A direct diagnostic can precede schema setup.
            return _baseline_backtest_result(strategy_id)
        if row is None:
            if workflow_id and conn.execute("SELECT 1 FROM gauntlet_workflows WHERE id=?", (workflow_id,)).fetchone():
                return None
            # Direct diagnostics on a strategy without any saved workflow.
            return _baseline_backtest_result(strategy_id)
        if workflow_id and row["workflow_id"] != workflow_id:
            return None
        if not row["step_result_id"] and row["output_result_id"]:
            # An older passed step may have recorded the ID only in its
            # output. Permit that exact rerun, never promotion from it.
            row = conn.execute(
                f"""SELECT result_id, symbol, timeframe, start_date, end_date, metrics_json, config_json
                    FROM backtest_results br WHERE result_id=? AND strategy_id=? AND {VISIBLE_BASELINE_SQL}""",
                (row["output_result_id"], strategy_id),
            ).fetchone()
        if row is None or confirmation_metrics(row) is None:
            return None
        return {key: row[key] for key in ("result_id", "symbol", "timeframe", "start_date", "end_date")}


# ARCH-03: these call the robustness ENGINE directly. They used to import the
# decorated FastAPI endpoints out of forven.routers.robustness, which meant the
# autonomous gauntlet — the thing that decides whether a strategy reaches paper —
# could not run its own validation suite without the web layer loaded. The
# endpoints now delegate to these same entry points, so the HTTP path and the
# gauntlet path remain byte-identical.


def _run_walk_forward(body) -> dict[str, Any]:
    from forven.robustness.engine import run_walk_forward_inline

    return run_walk_forward_inline(body, source="gauntlet")


def _run_monte_carlo(body) -> dict[str, Any]:
    from forven.robustness.engine import run_monte_carlo_inline

    return run_monte_carlo_inline(body, source="gauntlet")


def _run_parameter_jitter(body) -> dict[str, Any]:
    from forven.robustness.engine import run_param_jitter_inline

    return run_param_jitter_inline(body, source="gauntlet")


def _run_cost_stress(body) -> dict[str, Any]:
    from forven.robustness.engine import run_cost_stress_inline

    return run_cost_stress_inline(body, source="gauntlet")


def _run_regime_split(body) -> dict[str, Any]:
    from forven.robustness.engine import run_regime_split_inline

    return run_regime_split_inline(body, source="gauntlet")


def _required_tests(workflow: dict[str, Any]) -> list[str]:
    from forven.gauntlet.settings import workflow_required_tests

    return workflow_required_tests(_workflow_settings(workflow))


def _step_is_required(step_key: str, required_tests: list[str] | None) -> bool:
    # An empty required_tests means "enforce all" (policy.enforce_all_verdict_tests), so
    # every test is required in that configuration.
    from forven.gauntlet.models import normalize_step_key

    if not required_tests:
        return True
    return normalize_step_key(step_key) in set(required_tests)


def _step_recorded_at_paper_door(step_key: str) -> bool:
    try:
        from forven import paper_door
        from forven.policy import load_pipeline_config

        return paper_door.step_recorded(load_pipeline_config(), step_key)
    except Exception:  # noqa: BLE001 — unreadable config: the strict (blocking) behaviour
        return False


def _recorded_failure(
    step_key: str, result_id: Any, verdict: str, response: dict[str, Any], detail: str
) -> dict[str, Any]:
    """A recorded-at-the-paper-door failure: the step passes, the FAIL is kept for the live gate."""
    return {
        "status": "passed",
        "result_id": result_id,
        "message": f"{step_key}: {detail} — recorded for the live gate (research paper door)",
        "verdict": verdict or "FAIL",
        "recorded_at_paper_door": True,
        "non_required_failure": True,
        "payload": response,
    }


def _robustness_outcome(
    step_key: str,
    response: dict[str, Any],
    *,
    required_tests: list[str] | None = None,
) -> dict[str, Any]:
    from forven.gauntlet.legitimacy import validate_robustness_payload
    from forven.policy import is_nonresult_validation_row

    result_id = response.get("persisted_result_id") or response.get("result_id")
    verdict = str(response.get("verdict") or "").strip().upper()
    legitimacy = validate_robustness_payload(step_key, response)
    wfa_review = None
    if step_key == "walk_forward" and legitimacy["ok"]:
        from forven import policy

        try:
            pipeline = policy.load_pipeline_config()
            thresholds = pipeline.get("robustness_thresholds") or {}
            floors = {**policy._PAPER_GATE_FLOORS, **(pipeline.get("safety_floors") or {})}
            wfa_review = policy._validation_row_to_verdict_payload("walk_forward", response, {}, pipeline=pipeline)
            min_folds = max(1, policy._wfa_thresholds(pipeline.get("gauntlet") or {}, floors)["min_folds"])
            if wfa_review.get("error"):
                legitimacy = {"ok": False, "reason": wfa_review["error"]}
            elif wfa_review["folds"] < min_folds:
                legitimacy = {
                    "ok": False, "reason_code": "insufficient_evidence",
                    "reason": (
                        f"Walk-forward produced only {wfa_review['folds']} fold(s) with at least "
                        f"{minimum_fold_trades(thresholds)} out-of-sample trades. {min_folds} are needed to judge."
                    ),
                }
        except Exception:
            log.warning("Could not evaluate walk-forward evidence for %s", result_id, exc_info=True)
            legitimacy = {"ok": False, "reason": "Walk-forward measurements are unavailable. Retry validation."}
    is_required = _step_is_required(step_key, required_tests)
    # A measured failure can be advisory. A failure of both walk-forward
    # grades always stops the workflow, including older optional-test plans.
    recorded_at_door = _step_recorded_at_paper_door(step_key)
    not_applicable = step_key == "parameter_jitter" and response.get("not_applicable") is True
    response_issue = None
    if is_nonresult_validation_row(response, {}):
        response_issue = str(response.get("error") or f"{step_key} has no completed result")
    elif not str(result_id or "").strip():
        response_issue = f"{step_key} returned no persisted result reference"
    elif verdict not in {"PASS", "FAIL"} and not not_applicable:
        response_issue = f"{step_key} returned no explicit PASS/FAIL verdict"
    if response_issue:
        if not is_required:
            return {
                "status": "passed", "non_required_failure": True,
                "result_id": result_id, "verdict": verdict or None,
                "message": f"{step_key} (non-required) issue recorded: {response_issue}",
                "payload": response,
            }
        return {
            "status": "blocked_runtime", "retryable": True, "merit": False,
            "reason_code": "invalid_evidence",
            "result_id": result_id, "verdict": verdict or None,
            "message": response_issue,
            "payload": response,
        }

    # A NON-required test that fails (verdict FAIL or legitimacy miss) must NOT drive the
    # whole serial workflow terminal — the promotion policy only gates on required_tests.
    # Record the failure in the payload for transparency (and so the subset-aware
    # run_paper_promotion_gate can still account for it), but let the step pass so the
    # workflow survives to reach the promotion gate instead of being auto-archived.
    if not legitimacy["ok"]:
        if not is_required:
            return {
                "status": "passed",
                "result_id": result_id,
                "message": f"{step_key} (non-required) legitimacy issue recorded: {legitimacy['reason']}",
                "verdict": verdict or None,
                "non_required_failure": True,
                "legitimacy_reason": legitimacy["reason"],
                "payload": response,
            }
        insufficient = legitimacy.get("reason_code") == "insufficient_evidence"
        return {
            "status": "blocked_data" if insufficient else "blocked_runtime",
            "retryable": not insufficient,
            "merit": False,
            "reason_code": "insufficient_evidence" if insufficient else "invalid_evidence",
            "result_id": result_id,
            "message": legitimacy["reason"],
            "verdict": verdict or None,
            "payload": response,
        }
    if verdict == "FAIL":
        # A live-tier failure can still meet the paper consistency threshold.
        # Use the exact projection the paper gate reads from the persisted row.
        if wfa_review is not None:
            rate = wfa_review["pass_rate"]
            evaluated = wfa_review["folds"]
            floor = policy.wfa_pass_rate_floor(thresholds, floors)
            if issue := policy.paper_walk_forward_rejection(verdict, rate, floor):
                return {
                    "status": "failed_gate", "reason_code": issue.reason_code, "message": str(issue),
                    "result_id": result_id, "verdict": verdict, "fold_pass_rate": rate,
                    "n_folds": len(response.get("splits") or []), "payload": response,
                }
            return {
                "status": "passed", "result_id": result_id,
                "message": (
                    f"walk_forward: overall verdict FAIL but fold pass rate "
                    f"{rate:.0%} ({round(rate * evaluated)}/{evaluated} folds) "
                    f">= {floor:.0%} floor — paper gate will verify"
                ),
                "verdict": "PASS", "fold_pass_rate": rate, "folds": evaluated,
                "n_folds": len(response.get("splits") or []), "pass_rate": rate,
                "wfa_verdict_raw": verdict, "rescued_by_fold_pass_rate": True, "payload": response,
            }

        if not is_required:
            return {
                "status": "passed",
                "result_id": result_id,
                "message": f"{step_key} (non-required) verdict FAIL recorded",
                "verdict": verdict,
                "non_required_failure": True,
                "payload": response,
            }
        if recorded_at_door:
            return _recorded_failure(step_key, result_id, verdict, response, "verdict FAIL")
        return {
            "status": "failed_gate",
            "result_id": result_id,
            "message": f"{step_key} verdict failed",
            "verdict": verdict,
            "payload": response,
        }
    return {
        "status": "passed",
        "result_id": result_id,
        "message": f"{step_key} passed",
        "verdict": verdict or None,
        "payload": response,
    }


def _window_supports_wfa_folds(start: str, end: str, timeframe: str) -> bool:
    """True when a dated window spans >= 420 bars at ``timeframe`` — the
    walk-forward fold floor. The optimizer's validation window is an anti-leak
    HOLDOUT sized for its own internal WFA (often ~30% of a short stage window);
    forwarding one smaller than the floor to the persisted FULL-HISTORY
    walk-forward can only ever error ('109 bars requested (need 420+)',
    S06895's fourth run, 2026-07-12)."""
    span_bars = _window_span_bars(start, end, timeframe)
    if span_bars is None:
        return True  # unparseable window: let the runner decide
    return span_bars >= 420


def _window_span_bars(start: str, end: str, timeframe: str) -> int | None:
    from datetime import datetime

    from forven.api_core import _timeframe_to_minutes

    try:
        s = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
        e = datetime.fromisoformat(str(end).replace("Z", "+00:00"))
        minutes_per_bar = max(_timeframe_to_minutes(str(timeframe or "1h")), 1)
        # Both dates are included bar openings.
        return math.floor((e - s).total_seconds() / 60.0 / minutes_per_bar) + 1
    except Exception:  # noqa: BLE001
        return None


def _dated_wfa_window_issue(
    strategy_id: str,
    start: str,
    end: str,
    timeframe: str,
    *,
    n_splits: int,
    train_ratio: float,
    check_cadence: bool = True,
    whole_window_oos: bool = False,
) -> str | None:
    """Reason the optimizer's dated validation window cannot judge WFA folds, or None.

    Two structural floors (absence of evidence, never merit):
      * the 420-bar fold floor — below it the runner hard-errors; and
      * expected OOS trades per fold at the strategy's MEASURED cadence — a
        window can clear 420 bars yet still hand a low-frequency strategy OOS
        folds of 0–1 trades. S07680 (2026-07-19/20): ~118 days at 1h passed the
        bar floor, but at ~2.5 trades/month its 5 × ~7-day OOS folds could never
        reach wfa_min_fold_trades, so the verdict was FAIL by construction and
        both operator revivals were re-archived by the same window. Trades per
        fold, not bars, decide whether a fold is judgeable. Without a measured
        trade rate the dated window is kept — the bar floor is the only
        structural fact available (and the existing behavior).
    """
    if not _window_supports_wfa_folds(start, end, timeframe):
        return "optimizer validation window too small for folds"
    if not check_cadence:
        return None  # planned history is fixed; let actual folds judge optimized cadence
    span_bars = _window_span_bars(start, end, timeframe)
    if span_bars is None:
        return None
    try:
        from forven.api_core import _timeframe_to_minutes
        from forven.policy import load_pipeline_config
        from forven.wfa_window import measured_trade_rate

        rate_per_day, rate_source = measured_trade_rate(strategy_id, timeframe)
        if not rate_per_day or rate_per_day <= 0:
            # Never-measured cadence: the bar floor is the only structural fact
            # available — keep the dated window rather than guess.
            return None
        rob = load_pipeline_config().get("robustness_thresholds", {})
        min_fold_trades = minimum_fold_trades(rob)
        minutes_per_bar = max(_timeframe_to_minutes(str(timeframe or "1h")), 1)
        window_days = span_bars * minutes_per_bar / (24.0 * 60.0)
        # With a selection window prepended as in-sample, the whole dated window
        # is scored as OOS folds; otherwise only its last (1 - train_ratio).
        oos_fraction = 1.0 if whole_window_oos else (1.0 - train_ratio)
        oos_days_per_fold = window_days * oos_fraction / max(n_splits, 1)
        expected_fold_trades = rate_per_day * oos_days_per_fold
        if expected_fold_trades < min_fold_trades:
            return (
                f"optimizer validation window ({window_days:.0f} days) expects only "
                f"~{expected_fold_trades:.1f} OOS trades per fold at the measured cadence "
                f"(~{rate_per_day * 30.44:.1f}/mo, {rate_source}) — below "
                f"wfa_min_fold_trades={min_fold_trades}, so folds cannot be judged"
            )
    except Exception as exc:  # noqa: BLE001 — sizing must never block the step
        log.warning(
            "walk_forward %s: trade-frequency window check failed (keeping dated window): %s",
            strategy_id,
            exc,
        )
    return None


def _selection_precedes_holdout(selection: dict[str, Any], validation: dict[str, Any]) -> bool:
    """True when the optimizer recorded a genuine holdout: a selection window
    that ends strictly before the validation window starts. Without that
    (no holdout applied, legacy rows, overlapping dates) the walk-forward keeps
    the old in-holdout 70/30 split rather than a boundary it cannot use."""
    from datetime import datetime, timezone

    def _parse(value: object) -> datetime | None:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    sel_start, sel_end = _parse(selection.get("start")), _parse(selection.get("end"))
    val_start, val_end = _parse(validation.get("start")), _parse(validation.get("end"))
    if None in (sel_start, sel_end, val_start, val_end):
        return False
    return sel_start <= sel_end < val_start < val_end


def run_walk_forward(workflow: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    row = _strategy_row(str(workflow.get("strategy_id") or ""))
    if not row:
        return {"status": "blocked_runtime", "message": "strategy not found", "retryable": True}
    settings = _workflow_settings(workflow)
    wf_cfg = settings.get("walk_forward") if isinstance(settings.get("walk_forward"), dict) else {}
    selection_window, validation_window = _workflow_optimization_windows(workflow)
    confirmation_id = None
    if workflow.get("created_at") and workflow.get("id"):
        optimization = _latest_step_output(workflow["id"], "validation_optimization")
        payload = _load_result_payload(optimization.get("result_id"))
        if issue := _independent_window_issue(workflow, row, payload):
            return issue
        config = payload["config"]
        if (selection_window != config["selection_window"]
                or any(validation_window.get(k) != config["validation_window"].get(k) for k in ("start", "end"))):
            return _calendar_hold("The walk-forward dates no longer match this workflow's optimizer.")
        baseline = _workflow_baseline(workflow)
        if not baseline:
            return _calendar_hold("Walk-forward needs this workflow's completed confirmation backtest.")
        confirmation_id = baseline["result_id"]
    tf = str(row.get("timeframe") or "1h")
    n_splits = int(wf_cfg.get("n_folds") or 5)
    train_ratio = float(wf_cfg.get("in_sample_pct") or 0.7)
    start_date = str(validation_window.get("start") or "").strip() or None
    end_date = str(validation_window.get("end") or "").strip() or None
    # Score the optimizer's WHOLE untouched holdout. Parameters are fixed across
    # folds (no refit), so the old 70% "in-sample" slice of the holdout was
    # unseen data that never counted toward a fold. With the selection window
    # prepended as the in-sample prefix, every holdout bar lands in an OOS fold
    # and in-sample means the data the parameters were actually chosen on.
    selection_start = str(selection_window.get("start") or "").strip() or None
    oos_start = (
        start_date
        if _selection_precedes_holdout(selection_window, validation_window)
        else None
    )
    if start_date and end_date:
        # An inadequate holdout is missing evidence, not permission to reuse
        # the selection history as independent validation.
        window_issue = _dated_wfa_window_issue(
            str(row["id"]), start_date, end_date, tf,
            n_splits=n_splits, train_ratio=train_ratio,
            check_cadence=not bool(validation_window.get("minimum_validation_bars")),
            whole_window_oos=oos_start is not None,
        )
        if window_issue:
            message = f"Independent validation window insufficient: {window_issue}"
            skip = _non_required_skip("walk_forward", workflow, message)
            if skip is not None:
                return skip
            return {
                "status": "blocked_data", "retryable": False,
                "message": message,
                "reason_code": "insufficient_evidence",
            }
    try:
        from forven.robustness.models import WalkForwardBody

        response = _run_walk_forward(
            WalkForwardBody(
                strategy_id=str(row["id"]),
                symbol=str(row.get("symbol") or "BTC/USDT"),
                timeframe=tf,
                n_splits=n_splits,
                train_ratio=train_ratio,
                start_date=selection_start if oos_start else start_date,
                end_date=end_date,
                as_of=_workflow_as_of(workflow),
                oos_start=oos_start,
                baseline_result_id=confirmation_id,
            )
        )
    except Exception as exc:
        if confirmation_id and getattr(exc, "status_code", None) == 409:
            return _calendar_hold(str(exc.detail))
        skip = _non_required_skip("walk_forward", workflow, str(getattr(exc, "detail", exc)))
        if skip is not None:
            return skip
        return _classify_exception(exc)
    return _robustness_outcome("walk_forward", response if isinstance(response, dict) else {}, required_tests=_required_tests(workflow))


def _non_required_skip(step_key: str, workflow: dict[str, Any], reason: str) -> dict[str, Any] | None:
    """Pass-through outcome for a NON-required robustness step that cannot run.

    The gauntlet chain is strictly serial (parameter_jitter depends_on monte_carlo,
    cost_stress depends_on parameter_jitter). A runtime/data failure of a step that is
    not in ``required_tests`` must NOT halt the chain — otherwise the actually-required
    downstream tests never run and the strategy can never reach the paper gate. Mirror
    the existing ``_robustness_outcome`` non-required handling: record the issue but let
    the step pass. Returns None when the step IS required (caller fails normally).
    """
    if _step_is_required(step_key, _required_tests(workflow)):
        return None
    return {
        "status": "passed",
        "non_required_failure": True,
        "message": f"{step_key} (non-required) skipped: {reason}",
    }


def run_monte_carlo(workflow: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    baseline = _workflow_baseline(workflow)
    if not baseline:
        skip = _non_required_skip("monte_carlo", workflow, "no persisted baseline backtest")
        if skip is not None:
            return skip
        return {"status": "blocked_data", "message": "Monte Carlo requires a persisted baseline backtest", "retryable": True}
    try:
        from forven.robustness.models import MonteCarloBody

        response = _run_monte_carlo(MonteCarloBody(result_id=str(baseline["result_id"])))
    except Exception as exc:
        skip = _non_required_skip("monte_carlo", workflow, str(getattr(exc, "detail", exc)))
        if skip is not None:
            return skip
        return _classify_exception(exc)
    return _robustness_outcome("monte_carlo", response if isinstance(response, dict) else {}, required_tests=_required_tests(workflow))


def run_parameter_jitter(workflow: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    baseline = _workflow_baseline(workflow)
    if not baseline:
        skip = _non_required_skip("parameter_jitter", workflow, "no persisted baseline backtest")
        if skip is not None:
            return skip
        return {"status": "blocked_data", "message": "Parameter jitter requires a persisted baseline backtest", "retryable": True}
    try:
        from forven.robustness.models import ParamJitterBody

        response = _run_parameter_jitter(
            ParamJitterBody(
                strategy_id=str(workflow.get("strategy_id") or ""),
                result_id=str(baseline["result_id"]),
                as_of=_workflow_as_of(workflow),
            )
        )
    except Exception as exc:
        from forven.robustness.engine import JitterConfigurationError

        skip = _non_required_skip("parameter_jitter", workflow, str(getattr(exc, "detail", exc)))
        if skip is not None:
            return skip
        if isinstance(exc, JitterConfigurationError):
            return {
                "status": "blocked_operator", "message": exc.detail, "retryable": False,
                "merit": False, "reason_code": "missing_evidence",
            }
        return _classify_exception(exc)
    return _robustness_outcome("parameter_jitter", response if isinstance(response, dict) else {}, required_tests=_required_tests(workflow))


def run_cost_stress(workflow: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    row = _strategy_row(str(workflow.get("strategy_id") or ""))
    if not row:
        return {"status": "blocked_runtime", "message": "strategy not found", "retryable": True}
    baseline = _workflow_baseline(workflow)
    if not baseline:
        skip = _non_required_skip("cost_stress", workflow, "no persisted baseline backtest")
        if skip is not None:
            return skip
        return {"status": "blocked_data", "message": "Cost stress requires a persisted baseline backtest", "retryable": True}
    try:
        from forven.robustness.models import CostStressBody

        response = _run_cost_stress(
            CostStressBody(
                strategy_id=str(row["id"]),
                symbol=str(row.get("symbol") or "BTC/USDT"),
                timeframe=str(row.get("timeframe") or "1h"),
                baseline_result_id=str(baseline["result_id"]),
                as_of=_workflow_as_of(workflow),
            )
        )
    except Exception as exc:
        skip = _non_required_skip("cost_stress", workflow, str(getattr(exc, "detail", exc)))
        if skip is not None:
            return skip
        return _classify_exception(exc)
    return _robustness_outcome("cost_stress", response if isinstance(response, dict) else {}, required_tests=_required_tests(workflow))


def run_regime_split(workflow: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    baseline = _workflow_baseline(workflow)
    if not baseline:
        skip = _non_required_skip("regime_split", workflow, "no persisted baseline backtest")
        if skip is not None:
            return skip
        return {"status": "blocked_data", "message": "Regime split requires a persisted baseline backtest", "retryable": True}
    try:
        from forven.robustness.models import RegimeSplitBody

        response = _run_regime_split(RegimeSplitBody(result_id=str(baseline["result_id"])))
    except Exception as exc:
        skip = _non_required_skip("regime_split", workflow, str(getattr(exc, "detail", exc)))
        if skip is not None:
            return skip
        return _classify_exception(exc)
    return _robustness_outcome("regime_split", response if isinstance(response, dict) else {}, required_tests=_required_tests(workflow))


def _transition_to_paper(**kwargs) -> dict[str, Any]:
    from forven.brain import transition_stage

    return transition_stage(**kwargs)


def _execution_profile_selection_enabled() -> bool:
    """Operator switch (default on): pick + freeze the best risk engine at promotion."""
    try:
        from forven.api_core import get_settings

        return bool(get_settings().get("paper_select_execution_profile", True))
    except Exception:
        return True


def _select_and_persist_execution_profile(workflow: dict[str, Any], strategy_id: str) -> dict[str, Any]:
    """Pick the best RISK ENGINE for a strategy and FREEZE it onto its params so
    paper/live size + stop EXACTLY like the engine the backtest chose.

    Runs a bounded sizing/stop sweep through the shared kernel and scores by a
    risk-adjusted objective (Sharpe). Idempotent — skips when a profile is already
    present (manual or a prior selection) — and best-effort: any failure is logged
    and promotion proceeds on the safe shared default (1% risk / 2x-ATR). This is
    the chokepoint that makes "paper adheres to the chosen engine" true: every
    strategy passes through the promotion gate before it is param-locked in paper.

    Selection is invoked before the confirmation backtest. The persisted marker makes
    later retries and the paper-promotion gate idempotent.
    """
    if not _execution_profile_selection_enabled():
        return {"skipped": True, "reason": "disabled by setting"}

    from forven.db import get_db_immediate
    from forven.strategies.execution_selection import select_execution_profile
    from forven.strategies.sizing import normalize_execution_controls
    from forven.util import params_fingerprint

    row = _strategy_row(strategy_id)
    if not row:
        return {"skipped": True, "reason": "strategy not found"}
    params = _loads(row.get("params"), {})
    if not isinstance(params, dict):
        params = {}
    # A retry after selection must retain the measured search count even
    # when the shared default won. An unrelated profile carries no estimate.
    metrics = _loads(row.get("metrics"), {})
    prior = metrics.get("gauntlet_selected_execution_profile") if isinstance(metrics, dict) else None
    if (isinstance(prior, dict) and prior.get("workflow_id") == workflow.get("id")
            and prior.get("params_hash") == params_fingerprint(params)):
        return {"skipped": True, "reason": "execution profile already selected", "selection": prior}
    if isinstance(params.get("execution_profile"), dict) and params["execution_profile"]:
        return {"skipped": True, "reason": "execution_profile already present"}
    # Idempotency must also cover the case where the DEFAULT engine wins (chosen=None):
    # no execution_profile is written then, so guarding only on params would re-run the
    # full ~15-20-backtest sweep on EVERY gate retry (e.g. while waiting for a paper
    # capital slot). The selection always records a marker, so honor that too.
    if isinstance(prior, dict):
        return {"skipped": True, "reason": "execution profile already selected"}

    # Constrain the sizing grid to the ACTIVE per-trade risk cap. The stamped
    # profile is executed with enforce_risk_caps=False (parity: paper/live
    # mirror the frozen engine), so the order-time cap never re-checks it —
    # a profile above policy must not be selectable here at all. Without this,
    # the grid's 0.05 default stamped 3% profiles against a 2% testnet cap
    # (S05215/S06127, 2026-07-06 risk-audit reports).
    try:
        from forven.exchange.risk import max_risk_per_trade_limit

        risk_cap = max_risk_per_trade_limit()
    except Exception:
        risk_cap = 0.02

    selection_window, validation_window = _workflow_optimization_windows(workflow)
    if not _selection_precedes_holdout(selection_window, validation_window):
        # An unbounded sweep could select sizing and stops on the same candles
        # used by confirmation. Keep the shared default and record no winner.
        return {
            "skipped": True, "reason_code": "insufficient_evidence",
            "reason": "No disjoint optimizer selection window for execution profiles",
        }
    selection = select_execution_profile(
        strategy_id=strategy_id,
        asset=str(row.get("symbol") or "BTC"),
        strategy_type=_execution_strategy_type(row),
        params=params,
        timeframe=str(row.get("timeframe") or "1h"),
        regime_gate=False,  # match the paper scanner's kernel call (the parity reference)
        max_risk=risk_cap,
        lean=True,          # bounded grid for promotion-time latency
        bars=selection_window.get("bars"),
        as_of=_workflow_as_of(workflow),
        start_date=str(selection_window["start"]).strip(),
        end_date=str(selection_window["end"]).strip(),
    )

    if not isinstance(metrics, dict):
        metrics = {}
    chosen = selection.get("chosen")
    marker = {
        "status": selection.get("status"),
        "objective": selection.get("objective"),
        "chosen_label": selection.get("chosen_label"),
        "chosen_score": selection.get("chosen_score"),
        "n_candidates": selection.get("n_candidates"),
        "n_eligible": selection.get("n_eligible"),
    }
    if "n_alternatives" in selection:
        marker["n_alternatives"] = selection["n_alternatives"]
    new_params = dict(params)
    if isinstance(chosen, dict) and chosen:
        normalized = normalize_execution_controls(chosen) or chosen
        new_params["execution_profile"] = normalized
        marker["profile"] = normalized
    marker["workflow_id"] = workflow.get("id")
    marker["params_hash"] = params_fingerprint(new_params)
    metrics["gauntlet_selected_execution_profile"] = marker

    with get_db_immediate() as conn:
        if not _may_write_candidate(conn, strategy_id, row):
            raise _ReplacedCandidate("Strategy changed during execution selection or this attempt was superseded.")
        updated = conn.execute(
            """UPDATE strategies SET params = ?, metrics = ?, updated_at = datetime('now')
               WHERE id = ?
                 AND LOWER(TRIM(COALESCE(stage, status, ''))) IN
                     ('quick_screen', 'researching', 'developing', 'gauntlet', 'backtesting')""",
            (json.dumps(new_params, sort_keys=True), json.dumps(metrics, sort_keys=True), strategy_id),
        )
        if updated.rowcount != 1:
            raise RuntimeError(
                "strategy entered an operator-owned or terminal stage during execution-profile selection"
            )
    log.info(
        "execution-profile selection for %s: chose %s (%s=%.4f over %d candidates, %d eligible)",
        strategy_id, selection.get("chosen_label"), selection.get("objective"),
        float(selection.get("chosen_score") or 0.0),
        int(selection.get("n_candidates") or 0), int(selection.get("n_eligible") or 0),
    )
    return {"skipped": False, "selection": marker}


def _rearm_validation(
    workflow: dict[str, Any], key: str, *, observed: dict[str, Any] | None = None,
) -> str:
    """Schedule only an already measured step. Preserve attempts and operator holds."""
    from datetime import datetime, timezone

    from forven.db import get_db_immediate
    from forven.gauntlet.models import REPAIRABLE_VALIDATION_STEPS, normalize_step_key
    from forven.gauntlet.queries import ACTIVE_WORKFLOW_SQL

    workflow_id = str(workflow.get("id") or "").strip()
    key = normalize_step_key(key)
    if not workflow_id or key not in REPAIRABLE_VALIDATION_STEPS:
        return "unavailable"
    try:
        with get_db_immediate() as conn:
            row = conn.execute(
                f"""SELECT st.id, st.status, st.attempt_count, st.max_attempts, st.updated_at,
                          COALESCE(NULLIF(st.result_id, ''), CASE WHEN json_valid(st.output_json)
                              THEN json_extract(st.output_json, '$.result_id') END) AS result_id,
                          (NULLIF(TRIM(br.deleted_at), '') IS NOT NULL
                           OR EXISTS (SELECT 1 FROM backtest_result_trash t WHERE t.result_id=br.result_id)
                           OR CASE WHEN json_valid(br.config_json) THEN
                               LOWER(TRIM(json_extract(br.config_json, '$.status'))) IN ('cancelled','canceled')
                              END
                           OR CASE WHEN json_valid(br.metrics_json) THEN
                               LOWER(TRIM(json_extract(br.metrics_json, '$.status'))) IN ('cancelled','canceled')
                              END) AS removed
                   FROM gauntlet_steps st JOIN gauntlet_workflows w ON w.id=st.workflow_id
                   JOIN strategies s ON s.id=w.strategy_id
                   LEFT JOIN backtest_results br ON br.strategy_id=s.id
                        AND br.result_id=COALESCE(NULLIF(st.result_id, ''), CASE WHEN json_valid(st.output_json)
                            THEN json_extract(st.output_json, '$.result_id') END)
                   WHERE st.workflow_id=? AND st.step_key=? AND s.id=?
                     AND w.status IN ('pending','running','blocked_runtime')
                     AND {ACTIVE_WORKFLOW_SQL}""",
                (workflow_id, key, workflow.get("strategy_id")),
            ).fetchone()
            if not row:
                return "unavailable"
            if row["status"] in {"queued", "pending", "running"}:
                return "scheduled"
            if row["status"] != "passed":
                return "held"
            # The policy read is intentionally outside the SQLite writer lock.
            # Never erase a newer attempt that completed before we acquired it.
            if observed and any(
                name in observed and observed[name] != row[name] for name in ("result_id", "attempt_count", "updated_at")
            ):
                return "changed"
            if row["removed"]:
                return "removed"
            if int(row["attempt_count"] or 0) >= int(row["max_attempts"] or 3):
                return "exhausted"
            conn.execute(
                """UPDATE gauntlet_steps
                   SET status='queued', error_json=NULL, output_json='{}', result_id=NULL,
                       started_at=NULL, completed_at=NULL, updated_at=?
                   WHERE id=? AND status='passed'""", (datetime.now(timezone.utc).isoformat(), row["id"]),
            )
        return "scheduled"
    except Exception:
        log.exception("Cannot schedule repeat validation %s for %s", key, workflow_id)
        return "unavailable"


def _requeue_walk_forward_for_window_rerun(workflow: dict[str, Any]) -> bool:
    """Compatibility entry point for callers requesting a wider walk-forward test."""
    return _rearm_validation(workflow, "walk_forward") == "scheduled"


def _validation_wait(
    workflow: dict[str, Any], reason_code: str, message: str, keys: list[str], **details: Any,
) -> dict[str, Any]:
    """A repairable gate must schedule the missing work, not just repeat the gate."""
    snapshot = details.get("gauntlet_status")
    steps = snapshot.get("steps") if isinstance(snapshot, dict) else None
    if not keys and reason_code == "missing_evidence":
        from forven.gauntlet.peer_replay import blocked_fit, message as peer_message

        if fit := blocked_fit({"reason_code": reason_code, "gauntlet_status": snapshot}):
            reason_code, message = "peer_coverage", peer_message(fit)
    observed = {step.get("step_key"): step for step in steps or [] if isinstance(step, dict)}
    reruns = {
        key: _rearm_validation(workflow, key, observed=observed.get(key)) for key in dict.fromkeys(keys)
    }
    if "changed" in reruns.values():
        message += " New evidence arrived during review. The gate will check it again."
    removed = [key for key, state in reruns.items() if state == "removed"]
    if removed:
        return {
            "status": "blocked_operator", "merit": False, "retryable": False,
            "reason_code": reason_code, "validation_reruns": reruns,
            "message": f"Validation was cancelled or removed for {', '.join(removed)}. "
                       "Restore the result or manually re-run the validation, then retry this gate.",
            **details,
        }
    exhausted = [key for key, state in reruns.items() if state == "exhausted"]
    if exhausted:
        message += (
            f" Automatic attempts exhausted for {', '.join(exhausted)}. "
            "Check data coverage, rerun those validations, then retry this step."
        )
    return {
        "status": "blocked_runtime", "merit": False, "retryable": not exhausted,
        "reason_code": reason_code, "message": message, "validation_reruns": reruns, **details,
    }


def run_paper_promotion_gate(workflow: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    from forven.gauntlet.status import get_strategy_gauntlet_status

    strategy_id = str(workflow.get("strategy_id") or "").strip()
    if not strategy_id:
        return {"status": "blocked_runtime", "message": "workflow is missing strategy_id", "retryable": True}

    from forven.strategies.execution_contract import _asset

    row = _strategy_row(strategy_id)
    if row and (issue := _market_hold(row)):
        return issue
    if issue := _prior_window_issue(workflow):
        return issue
    params = _loads((row or {}).get("params"), {})
    if isinstance(params, dict) and params.get("_asset") and row and _asset(params["_asset"]) != _asset(row.get("symbol")):
        return {
            "status": "blocked_operator", "retryable": False, "merit": False,
            "reason_code": "execution_market_conflict",
            "message": "Strategy parameters name a different asset than its market; correct the identity and revalidate",
        }

    # STATUS-READONLY-1: the ONE caller that is not a read. This is the gate
    # step itself, so the writes get_strategy_gauntlet_status can make —
    # symbol auto-assignment, the DSR stamp, queueing a dethrone approval a
    # challenger has earned — are the intended work here, not a side effect of
    # someone looking at a page. Everything else takes the read-only default.
    status = get_strategy_gauntlet_status(strategy_id, dry_run=False)
    if not status.get("ok"):
        return {"status": "blocked_runtime", "message": str(status.get("error") or "status unavailable"), "retryable": True}

    missing = status.get("missing_required") if isinstance(status.get("missing_required"), list) else []
    if missing:
        # A required test can be "missing" for two very different reasons, and only
        # one of them is a verdict about the strategy:
        #   * MERIT: the test ran and recorded an explicit FAIL — failed_gate is correct.
        #   * ABSENCE: the test errored, is stale (params or engine version), never
        #     ran, or is still in flight. There is NO verdict; treating absence as
        #     failed_gate archived strategies on evidence that does not exist (the
        #     wrongly-archived cluster). Block retryably instead — the reason codes
        #     are counter-exempt and in engine._NO_DRAIN_REASON_CODES, and the
        #     un-promotable hygiene backstop still catches genuine deadlocks.
        tests_map = status.get("tests") if isinstance(status.get("tests"), dict) else {}
        merit_missing: list[str] = []
        stale_engine_missing: list[str] = []
        stale_data_missing: list[str] = []
        absent_missing: list[str] = []
        rerun: list[str] = []
        for item in missing:
            payload = tests_map.get(str(item)) if isinstance(tests_map.get(str(item)), dict) else {}
            verdict = str(payload.get("verdict") or "").strip().upper()
            state = str(payload.get("status") or "").strip().lower()
            if payload.get("stale_engine"):
                stale_engine_missing.append(str(item))
            elif payload.get("stale_data") and state not in {"pending", "queued", "running"}:
                stale_data_missing.append(str(item))
                rerun.append(str(item))
            elif (
                payload.get("stale") or payload.get("stale_source") or payload.get("error")
                or state in {
                    "failed", "error", "errored", "timed_out", "timeout", "crashed", "canceled",
                    "pending", "queued", "running", "not_started", "cancelled",
                    "blocked_data", "blocked_runtime", "blocked_operator",
                }
            ):
                absent_missing.append(str(item))
                if state not in {"pending", "queued", "running", "cancelled", "canceled", "blocked_operator", "blocked_data"}:
                    rerun.append(str(item))
            elif verdict == "FAIL":
                merit_missing.append(str(item))
            else:
                absent_missing.append(str(item))
        # Research paper door: a measured FAIL of a recorded test is evidence for
        # the live gate, not a reason to stop here (policy records it too).
        recorded_missing: list[str] = []
        try:
            from forven import paper_door
            from forven.policy import load_pipeline_config

            _door_cfg = load_pipeline_config()
            recorded_missing = [item for item in merit_missing if paper_door.step_recorded(_door_cfg, item)]
        except Exception:  # noqa: BLE001 — unreadable config: the strict behaviour
            recorded_missing = []
        merit_missing = [item for item in merit_missing if item not in recorded_missing]
        if merit_missing:
            return {
                "status": "failed_gate",
                "message": f"required robustness tests failed: {', '.join(merit_missing)}",
                "gauntlet_status": status,
            }
        missing = [str(item) for item in missing if str(item) not in recorded_missing]
    if missing:
        reason_code = (
            "stale_engine_artifacts"
            if stale_engine_missing and not absent_missing and not stale_data_missing
            else "stale_data_artifacts" if stale_data_missing and not absent_missing
            else "artifacts_pending"
        )
        return _validation_wait(
            workflow, reason_code,
            "Required robustness tests have no current verdict. This is not a merit failure. "
            f"Waiting for validation of {', '.join(str(item) for item in missing)}.",
            rerun, gauntlet_status=status,
        )

    # NOTE: the composite_robustness_score >= min_robustness_score floor that used
    # to live here was VACUOUS and has been removed. This gate is only reached once
    # missing_required == [] (all required tests passed), at which point the
    # composite base = (passed_required / required_total) * 100 = 100 (see
    # robustness._recalculate_robustness_score), so composite < floor could never
    # fire. The real per-test thresholds are enforced by policy._evaluate_gauntlet_gate
    # (the authoritative numeric gate); composite_robustness_score remains a
    # UI/ranking number only (still surfaced in `status`).

    # Selection belongs before confirmation and robustness. Retrying a failed
    # selection here would change the parameters AFTER their validation.
    try:
        confirmation = _latest_step_output(str(workflow.get("id") or ""), "confirmation_backtest")
    except ValueError:
        confirmation = {}
    profile_selection = confirmation.get("execution_profile_selection") or {"skipped": True}

    transition = _transition_to_paper(
        strategy_id=strategy_id,
        target_stage="paper",
        reason="Gauntlet workflow completed and passed robustness requirements",
        actor="gauntlet_workflow",
        force=False,
    )
    # Only the recorded destination certifies a move. A requested target
    # can accompany a conflict or a decision awaiting operator review.
    target = str(transition.get("to") or "").strip().lower()
    if target == "paper" and not (transition.get("blocked_reason") or transition.get("approval_id")):
        return {"status": "passed", "transition": transition, "gauntlet_status": status, "execution_profile_selection": profile_selection}
    reason_code = str(transition.get("reason_code") or "").strip()
    if reason_code == "duplicate_trading_strategy":
        return {
            "status": "blocked_operator", "retryable": False, "merit": False,
            "reason_code": reason_code, "transition": transition, "gauntlet_status": status,
            "message": str(transition.get("blocked_reason") or "Review the identical trading strategy before retrying."),
        }
    gate_code = transition.get("gate_reason_code") or reason_code
    if gate_code in {"holdout_review", "holdout_configuration"}:
        return {
            "status": "blocked_operator", "retryable": False, "merit": False,
            "reason_code": gate_code, "transition": transition, "gauntlet_status": status,
            "message": str(transition.get("blocked_reason") or "Review the held-back test and its settings."),
        }
    if "parameter asset conflicts with the market" in str(transition.get("blocked_reason") or ""):
        return {
            "status": "blocked_operator", "retryable": False, "merit": False,
            "reason_code": "execution_market_conflict",
            "message": "Strategy parameters name a different asset than its market; correct the identity and revalidate",
            "transition": transition,
        }
    if transition.get("approval_id") or reason_code in {"operator_promotion_approval_required", "operator_approval_required"}:
        return {
            "status": "blocked_operator", "retryable": False, "merit": False,
            "reason_code": reason_code or "operator_promotion_approval_required",
            "message": str(transition.get("blocked_reason") or transition.get("reason") or transition.get("message")
                           or "operator promotion approval required"),
            "transition": transition,
            "gauntlet_status": status,
        }
    _blocked_text = str(
        transition.get("blocked_reason") or transition.get("reason") or transition.get("message") or ""
    ).lower()
    # The gate's own code first (e.g. holdout_pending while the held-back test
    # runs): reading the motion alone failed the step on a pending verdict.
    _retryable_code = _retryable_block_code(transition.get("gate_reason_code") or reason_code, _blocked_text)
    message = str(transition.get("blocked_reason") or transition.get("reason")
                  or transition.get("message") or "Paper promotion did not complete")
    if _retryable_code:
        keys: list[str] = []
        if _retryable_code == "wfa_window_insufficient":
            keys = ["walk_forward"]
        elif _retryable_code in {"stale_validation", "missing_evidence", "stale_data_artifacts"}:
            steps = transition.get("validation_steps")
            if isinstance(steps, (list, tuple)):
                keys = [str(key) for key in steps]
        return _validation_wait(
            workflow, _retryable_code, message, keys, transition=transition, gauntlet_status=status,
        )
    from forven.policy import GateRejection, classify_rejection_reason

    raw_code = str(transition.get("gate_reason_code") or reason_code or "").strip().lower()
    code, kind = classify_rejection_reason(GateRejection(
        message, None if raw_code in {"", "gate_failure", "gate_reject"} else raw_code,
    ))
    outcome = {
        "status": "failed_gate", "message": message, "reason_code": code,
        "transition": transition, "gauntlet_status": status,
    }
    if code in {"zero_trade", "insufficient_trades", "data_quality_hold", "invalid_strategy_code",
                "no_signal", "dead_market"}:
        outcome.update(merit=False, retryable=False)
    elif raw_code in MEASURED_REJECTION_CODES:
        # Use the gate's explicit decision. Review text can mention a
        # previous failure even when the current check has no verdict.
        outcome.update(merit=True, retryable=False)
    elif (kind == "evidence" or code == "gate_reject"
          or not (code.endswith("_reject") or code == "overfitting_guardrails")):
        # An unrecognised transition refusal carries no quality verdict.
        # Keep it visible for review instead of converting it to an archive.
        outcome.update(status="blocked_operator", merit=False, retryable=False)
    return outcome


def run_step(workflow: dict[str, Any], step: dict[str, Any], *, background: bool = False) -> dict[str, Any]:
    output = _loads(step.get("output_json"), {})
    if (isinstance(output, dict) and output.get("background_job_id")) or (
        background and str(step.get("step_key") or "") in {
            "quick_screen", "timeframe_sweep", "confirmation_backtest", "walk_forward",
            "cost_stress", "monte_carlo", "regime_split", "parameter_jitter",
        }
    ):
        from forven.gauntlet.worker import run_or_poll

        return run_or_poll(workflow, step, _run_step_inline)
    from forven.gauntlet.worker import validation_attempt

    with validation_attempt(step):
        return _run_step_inline(workflow, step)


def _run_step_inline(workflow: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    step_key = str(step.get("step_key") or "")
    if step_key == "quick_screen":
        return run_quick_screen(workflow, step)
    if ((step_key in {"quick_screen_gate", "timeframe_sweep", "validation_optimization"}
            or 0 < (artifact_engine_version(_workflow_settings(workflow)) or 0) < _SEPARATED_SCREEN_VERSION)
            and (issue := _prior_window_issue(workflow))):
        return issue
    if step_key == "quick_screen_gate":
        return run_quick_screen_gate(workflow, step)
    if step_key == "timeframe_sweep":
        return run_timeframe_sweep(workflow, step)
    if step_key == "validation_optimization":
        return run_validation_optimization(workflow, step)
    if step_key == "apply_optimized_defaults":
        try:
            return run_apply_optimized_defaults(workflow, step)
        except _ReplacedCandidate:
            return _stale_candidate()
    if step_key == "confirmation_backtest":
        return run_confirmation_backtest(workflow, step)
    if step_key == "walk_forward":
        return run_walk_forward(workflow, step)
    # A legacy workflow can resume directly into a robustness test, bypassing
    # both the initial screen and confirmation market guards.
    if step_key in {"monte_carlo", "parameter_jitter", "cost_stress", "regime_split"}:
        row = _strategy_row(str(workflow.get("strategy_id") or ""))
        if row and (issue := _market_hold(row)):
            return issue
    if step_key == "monte_carlo":
        return run_monte_carlo(workflow, step)
    if step_key == "parameter_jitter":
        return run_parameter_jitter(workflow, step)
    if step_key == "cost_stress":
        return run_cost_stress(workflow, step)
    if step_key == "regime_split":
        return run_regime_split(workflow, step)
    if step_key == "paper_promotion_gate":
        return run_paper_promotion_gate(workflow, step)
    return {"status": "blocked_operator", "message": f"step adapter not implemented: {step_key}", "retryable": False}
