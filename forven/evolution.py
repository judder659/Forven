"""Evolution cycle — autonomous strategy lifecycle management.

5-step pipeline: Ideate → Test → Paper → Live → Autopsy

Each step assigns work through the Brain (hub-and-spoke), never directly
to agents. The evolution engine runs on a schedule and manages strategy
state transitions in the database.

Policy and the selected paper door own the effective thresholds. Workflow
verdicts, approval holds and protected stages take precedence over cleanup.
"""

import asyncio
import concurrent.futures
import importlib
import json
import logging
import math
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from forven.brain import archive_untestable, assign_task, transition_stage
from forven.candidate_review import REVIEW_COLUMNS, fallback_promotion_token, owns_verdict, review, still_unclaimed
from forven.db import (
    append_strategy_event,
    block_cross_asset_symbol_rehome,
    build_strategy_container_name,
    declared_strategy_asset,
    get_db,
    get_strategies,
    kv_get,
    kv_read_scope,
    kv_set,
    log_activity,
    normalize_strategy_symbol_strict,
)
from forven.util import normalize_stage
from forven.policy import (
    GateRejection, PaperForwardRecord, check_promotion_readiness, classify_rejection_reason,
    compute_live_metrics, evaluate_promotion, score_strategy,
)

log = logging.getLogger("forven.evolution")
_TESTING_STEP_LOCK = threading.Lock()
_TESTING_STEP_RUNNING_SINCE: float | None = None

# Pipeline Thresholds are dynamically loaded from forven.policy.load_pipeline_config()


def _coerce_int(value, default: int, lower: int, upper: int) -> int:
    try:
        parsed = int(float(str(value).strip()))
    except Exception:
        parsed = default
    return max(lower, min(upper, parsed))


def _coerce_bool(value, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return bool(value)


def _pipeline_assignments_per_cycle() -> int:
    raw = kv_get("forven:settings", {})
    settings = raw if isinstance(raw, dict) else {}
    return _coerce_int(settings.get("pipeline_assignments_per_cycle"), 10, 1, 100)


def _pipeline_drain_enabled() -> bool:
    raw = kv_get("forven:settings", {})
    settings = raw if isinstance(raw, dict) else {}
    return _coerce_bool(settings.get("pipeline_drain_mode"), True)


def _pipeline_drain_max_seconds() -> int:
    raw = kv_get("forven:settings", {})
    settings = raw if isinstance(raw, dict) else {}
    return _coerce_int(settings.get("pipeline_drain_max_seconds"), 600, 30, 3600)


def _pipeline_gate_failure_archive_attempts() -> int:
    raw = kv_get("forven:settings", {})
    settings = raw if isinstance(raw, dict) else {}
    return _coerce_int(settings.get("pipeline_gate_failure_archive_attempts"), 3, 1, 10)


def _normalize_gate_failure_text(reason: object) -> str:
    text = re.sub(r"\s+", " ", str(reason or "").strip())
    if text.lower().startswith("gate failure:"):
        return text.split(":", 1)[1].strip()
    return text


def _is_terminal_quick_screen_gate_failure(reason: object) -> bool:
    """Return true for quick-screen gate failures that cannot improve by waiting."""
    text = _normalize_gate_failure_text(reason).lower()
    if not text:
        return False

    # Data-quality holds are quarantines for suspected engine/data bugs, not
    # strategy failures — never terminal, no matter what other gate text the
    # combined reason string carries.
    if "dataqualityhold" in text:
        return False

    # The fair-sample trade floor judged on an unwidened window (the evolution
    # validation matrix, a stored blob) is no verdict: the gauntlet's quick_screen
    # step widens a slow strategy's window to 4 years before counting its trades.
    if "trades over the whole screen window" in text:
        return False

    terminal_markers = (
        "duplicate with active strategy",
        "quick screen reject",
        "overfit reject",
        "s00552 reject",
        "s00152 reject",
        "p25-4 reject",
    )
    if any(marker in text for marker in terminal_markers):
        return True

    # Brain's quick_screen->gauntlet guardrails use explicit "(reject)" hard-gate text.
    if "(reject)" in text:
        return True

    if "insufficient trade count" in text and "sharpe undefined" in text:
        return True

    return False


def _archive_terminal_quick_screen_gate_failure(
    strategy_id: str,
    gate_reason: object,
    *,
    actor: str = "evolution_terminal_archive",
    cleanup_review: dict | None = None,
) -> bool:
    """Retire a reviewed candidate only while its state and work are unchanged."""
    reason = _normalize_gate_failure_text(gate_reason)
    if not _is_terminal_quick_screen_gate_failure(reason):
        return False
    if cleanup_review is None:
        with get_db() as conn:
            row = conn.execute(
                f"SELECT {REVIEW_COLUMNS} FROM strategies s WHERE s.id=? AND s.stage='quick_screen'",
                (strategy_id,),
            ).fetchone()
            if not row:
                return False
            cleanup_review = review(row)
    code, kind = classify_rejection_reason(gate_reason)
    if code in {"zero_trade", "insufficient_trades", "no_signal", "invalid_strategy_code"}:
        transition = archive_untestable(
            strategy_id, code=code, detail=reason, actor=actor, cleanup_review=cleanup_review,
        )
    elif kind == "evidence":
        return False
    else:
        transition = transition_stage(
            strategy_id, "archived", reason=f"Terminal quick-screen gate failure: {reason}",
            actor=actor, evidence={"cleanup_review": cleanup_review},
        )
    actual_target = normalize_stage(transition.get("to")) or str(transition.get("to") or "").strip().lower()
    return actual_target == "archived"


def _resolve_pipeline_execution_plan(candidate_count: int) -> dict[str, int | bool]:
    """Resolve testing-cycle throughput based on current settings and queue pressure.

    Adaptive mode targets backlog clearance within `pipeline_target_clear_hours`
    while respecting current claim limits and in-flight backtest load.
    """
    raw = kv_get("forven:settings", {})
    settings = raw if isinstance(raw, dict) else {}

    base_assignments = _coerce_int(settings.get("pipeline_assignments_per_cycle"), 10, 1, 100)
    base_drain = _pipeline_drain_enabled()
    base_budget = _coerce_int(settings.get("pipeline_drain_max_seconds"), 600, 30, 3600)

    adaptive_enabled = _coerce_bool(settings.get("adaptive_pipeline_throughput_enabled"), False)
    target_clear_hours = _coerce_int(settings.get("pipeline_target_clear_hours"), 6, 1, 168)

    backlog = max(int(candidate_count), 0)

    # Uncapped drain: when drain mode is enabled, process ALL candidates
    # with a time budget proportional to the backlog size.  With parallel
    # matrix validation (~45s per strategy), the budget scales linearly.
    if base_drain and backlog > 0:
        # ~45s per strategy with parallel backtests, plus buffer
        estimated_time = max(base_budget, backlog * 45)
        # Hard cap at 1 hour to prevent scheduler starvation
        drain_budget = min(estimated_time, 3600)
        return {
            "adaptive": True,
            "target_clear_hours": target_clear_hours,
            "max_assignments": backlog,  # Process ALL candidates
            "drain": True,
            "drain_max_seconds": int(drain_budget),
            "throttled": False,
        }

    # Non-drain / no backlog fallback
    return {
        "adaptive": adaptive_enabled,
        "target_clear_hours": target_clear_hours,
        "max_assignments": base_assignments,
        "drain": base_drain,
        "drain_max_seconds": base_budget,
    }


def _strategy_stage(row: dict) -> str:
    return normalize_stage(row.get("stage") or row.get("status"))


# Reference/template containers (e.g. the 'prebuilt' rows an ad-hoc backtest
# against a registry type creates, owner='system') are NOT pipeline candidates.
# normalize_stage() silently maps an unknown raw stage like 'prebuilt' to
# 'quick_screen', so without this guard the testing cycle pulls them in and
# assigns WFA tasks the simulation-agent can never claim (owner='system' fails the
# container lock), dead-lettering 100s of tasks. Match the RAW stage/owner.
_NON_PIPELINE_RAW_STAGES = {"prebuilt", "template", "reference", "catalog"}


def _is_pipeline_candidate_strategy(row: dict) -> bool:
    raw_stage = str(row.get("stage") or row.get("status") or "").strip().lower()
    if raw_stage in _NON_PIPELINE_RAW_STAGES:
        return False
    # A pipeline strategy in quick_screen/gauntlet is owned by simulation-agent;
    # owner='system' marks a non-pipeline reference container.
    if str(row.get("owner") or "").strip().lower() == "system":
        return False
    return True


def _to_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


# ── P3-3: Archetype fingerprinting ──────────────────────────────────────────

_INDICATOR_FAMILIES = {
    "rsi_momentum": "oscillator", "williams_r": "oscillator", "stochastic": "oscillator",
    "ema_cross": "moving_average", "hma_cross": "moving_average",
    "bollinger": "volatility_band", "keltner": "volatility_band",
    "macd": "momentum", "adx_trend": "trend_strength",
    "supertrend": "trend_following", "parabolic_sar": "trend_following",
    "ichimoku": "multi_indicator", "aroon": "trend_timing",
    "funding": "market_microstructure", "funding_reversion": "market_microstructure",
    "vwap": "volume_price",
}

_REGIME_CLASSES = {
    "rsi_momentum": "mixed", "bollinger": "mean_reversion", "funding": "mean_reversion",
    "williams_r": "mean_reversion", "stochastic": "mean_reversion",
    "ema_cross": "trend_following", "macd": "trend_following",
    "keltner": "trend_following", "supertrend": "trend_following",
    "adx_trend": "trend_following", "aroon": "trend_following",
    "parabolic_sar": "trend_following", "ichimoku": "trend_following",
    "hma_cross": "trend_following", "vwap": "mean_reversion",
    "funding_reversion": "market_microstructure",
}


def _parse_timeframe_minutes(value: str | None) -> int:
    raw = str(value or "").strip()
    match = re.fullmatch(r"(\d+)([mhdwM])", raw)
    if not match:
        return 60
    qty = max(int(match.group(1)), 1)
    unit = match.group(2)
    multipliers = {
        "m": 1,
        "h": 60,
        "d": 1440,
        "w": 10080,
        "M": 43200,
    }
    return qty * int(multipliers.get(unit, 60))


def _normalize_timeframe(value: str | None, fallback: str = "1h") -> str:
    candidate = str(value or "").strip()
    if re.fullmatch(r"\d+[mhdwM]", candidate):
        return candidate
    return fallback


# Per-context compute bounds for the evolution validation matrix (N backtests
# across symbols x timeframes, run via a thread pool). The MAX fits ~3.4y @1h so the
# common multi-year windows pass un-truncated; fine timeframes (5m/1m) clamp here so a
# single context can't request ~1M bars. The COARSE floor keeps 1d+ strategies tradeable.
_VALIDATION_MIN_BARS = 200
_VALIDATION_MAX_BARS = 30_000
_VALIDATION_COARSE_FLOOR_BARS = 1095


def _bars_for_validation_timeframe(timeframe: str) -> int:
    minutes_per_bar = max(_parse_timeframe_minutes(timeframe), 1)
    # Evolution validation has its OWN per-stage window knob
    # (evolution_duration_days), which falls back to the global Default backtest window
    # when left at 0 — so the validation matrix can run a different horizon than the
    # gauntlet if the operator wants. Falls back to the canonical default if unreadable.
    try:
        from forven.api_core import stage_backtest_duration_days

        duration_days = stage_backtest_duration_days("evolution")
    except Exception:
        duration_days = 730
    duration_days = max(1, duration_days)
    raw_bars = int(round((duration_days * 24 * 60) / minutes_per_bar))
    bars = raw_bars
    # Coarse timeframes (>= 12h/bar, i.e. 1d and up) get too few bars in a short
    # window: a daily strategy lands ~1 bar/day, and after the backtester's ~210-bar
    # warmup floor and 70/30 in-sample split that can leave <50 usable IS bars —
    # manufacturing false "zero trades" archivals. Hold a ~3y floor for coarse
    # timeframes so the in-sample window is actually tradeable.
    if minutes_per_bar >= 12 * 60:
        bars = max(bars, _VALIDATION_COARSE_FLOOR_BARS)
    bars = max(_VALIDATION_MIN_BARS, min(_VALIDATION_MAX_BARS, bars))
    # Surface the compute clamp instead of silently shrinking the window — the validation
    # matrix would otherwise evaluate over a different horizon than the baseline backtest
    # (which honors the full window) with no operator visibility.
    if raw_bars > _VALIDATION_MAX_BARS:
        log.warning(
            "evolution validation window truncated for %s: %d bars (%dd configured) -> %d "
            "(per-context compute cap; the gauntlet evaluation still uses the full window)",
            timeframe, raw_bars, duration_days, _VALIDATION_MAX_BARS,
        )
    return bars


def _collect_validation_symbols(primary_symbol: str, params: dict | None = None) -> list[str]:
    symbols: list[str] = []

    def _append(candidate: object):
        value = str(candidate or "").strip().upper()
        if not value or value == "GENERIC":
            return
        if value not in symbols:
            symbols.append(value)

    _append(primary_symbol)
    payload = params if isinstance(params, dict) else {}
    for key in ("_asset", "asset", "symbol", "pair"):
        _append(payload.get(key))
    assets = payload.get("assets")
    if isinstance(assets, list):
        for item in assets[:8]:
            _append(item)
    elif isinstance(assets, str):
        _append(assets)

    raw_settings = kv_get("forven:settings", {})
    settings = raw_settings if isinstance(raw_settings, dict) else {}
    _append(settings.get("backtest_symbol"))

    raw_pipeline = kv_get("forven:pipeline:settings", {})
    pipeline_settings = raw_pipeline if isinstance(raw_pipeline, dict) else {}
    _append(pipeline_settings.get("autopilot_scan_symbol"))
    configured_symbols = pipeline_settings.get("autopilot_scan_symbols")
    if isinstance(configured_symbols, list):
        for item in configured_symbols[:8]:
            _append(item)

    if not symbols:
        symbols.append("BTC/USDT")
    return symbols[:6]


def _collect_validation_timeframes(primary_timeframe: str | None = None) -> list[str]:
    timeframes: list[str] = []

    def _append(candidate: object):
        normalized = _normalize_timeframe(str(candidate or "").strip(), "")
        if not normalized:
            return
        if normalized not in timeframes:
            timeframes.append(normalized)

    _append(primary_timeframe or "1h")

    raw_settings = kv_get("forven:settings", {})
    settings = raw_settings if isinstance(raw_settings, dict) else {}
    _append(settings.get("backtest_timeframe"))

    raw_pipeline = kv_get("forven:pipeline:settings", {})
    pipeline_settings = raw_pipeline if isinstance(raw_pipeline, dict) else {}
    _append(pipeline_settings.get("autopilot_scan_timeframe"))
    configured_timeframes = pipeline_settings.get("autopilot_scan_timeframes")
    if isinstance(configured_timeframes, list):
        for item in configured_timeframes[:8]:
            _append(item)

    for fallback in ("1h", "4h", "1d"):
        _append(fallback)

    return timeframes[:6]


def _build_validation_contexts(symbol: str, timeframe: str, params: dict | None = None) -> list[tuple[str, str]]:
    # A declared asset is a contract too: the best context must not re-home the
    # strategy onto another market (S11884, an ETH design, was moved to BTC).
    declared_asset = declared_strategy_asset(params)
    declared_symbol = normalize_strategy_symbol_strict(declared_asset) if declared_asset else None
    symbols = [declared_symbol] if declared_symbol else _collect_validation_symbols(symbol, params=params)
    # A declared timeframe is a contract: validate there only, so the best
    # context can never re-home the strategy onto another timeframe.
    declared = str((params or {}).get("_timeframe") or "").strip() if isinstance(params, dict) else ""
    timeframes = (
        [_normalize_timeframe(declared, timeframe)]
        if declared
        else _collect_validation_timeframes(primary_timeframe=timeframe)
    )
    contexts: list[tuple[str, str]] = []
    for sym in symbols:
        for tf in timeframes:
            contexts.append((sym, tf))

    raw_settings = kv_get("forven:settings", {})
    settings = raw_settings if isinstance(raw_settings, dict) else {}
    max_contexts = _coerce_int(settings.get("validation_max_contexts"), 12, 1, 36)
    return contexts[:max_contexts]


def _is_better_validation_candidate(
    candidate_fitness: float,
    candidate_metrics: dict,
    best_fitness: float,
    best_metrics: dict,
) -> bool:
    if candidate_fitness > best_fitness:
        return True
    if candidate_fitness < best_fitness:
        return False
    candidate_sharpe = _to_float(candidate_metrics.get("sharpe"), 0.0)
    best_sharpe = _to_float(best_metrics.get("sharpe"), 0.0)
    if candidate_sharpe > best_sharpe:
        return True
    if candidate_sharpe < best_sharpe:
        return False
    candidate_ret = _to_float(candidate_metrics.get("total_return_pct"), 0.0)
    best_ret = _to_float(best_metrics.get("total_return_pct"), 0.0)
    return candidate_ret > best_ret


def _attempt_stage_promotion(
    strategy_id: str,
    from_stage: str,
    to_stage: str,
    reason: str,
    *,
    record_failure_event: bool = True,
) -> tuple[bool, str]:
    """Evaluate and apply a stage transition when eligible."""
    # Even the first gate read can initiate work or record a strike. Verify
    # ownership before that read and again in the lifecycle writer.
    with get_db() as conn:
        conn.execute("BEGIN")
        token = fallback_promotion_token(conn, strategy_id, from_stage)
    if token is None:
        return False, GateRejection(
            "The candidate changed or is waiting for its review or workflow.", reason_code="workflow_owns_transition",
        )
    passed, gate_reason = evaluate_promotion(strategy_id, from_stage, to_stage)
    if not passed:
        if record_failure_event:
            append_strategy_event(
                strategy_id=strategy_id,
                from_state=from_stage,
                to_state=from_stage,
                actor="system",
                reason=f"Gate failure: {gate_reason}",
                details={"requested_stage": to_stage, "motion": "gate_failure",
                         "gate_reason_code": classify_rejection_reason(gate_reason)[0],
                         "gate_evidence_id": getattr(gate_reason, "evidence_id", None)},
            )
        return False, gate_reason

    transition = transition_stage(
        strategy_id,
        to_stage,
        reason=reason,
        actor="evolution",
        evidence={"expected_stage": from_stage, "fallback_promotion": token},
    )
    normalized_target = normalize_stage(to_stage) or str(to_stage).strip().lower()
    actual_target = normalize_stage(transition.get("to")) or str(transition.get("to") or "").strip().lower()
    if actual_target != normalized_target:
        blocked_reason = str(
            transition.get("blocked_reason")
            or f"Transition blocked; strategy remains in {actual_target or from_stage}"
        ).strip()
        code = transition.get("gate_reason_code") or transition.get("reason_code")
        if code and code not in {"gate_failure", "overfitting_guardrails"}:
            return False, GateRejection(blocked_reason, reason_code=code)
        return False, blocked_reason or "transition blocked"
    return True, "promoted"


_INTERVAL_SWEEPS: set[str] = set()
_INTERVAL_SWEEP_LOCK = threading.Lock()


def run_missing_timeframe_sweep(strategy_id: str) -> dict:
    """Submit only missing measured intervals, without restoring operator trash."""
    from forven.api_core import BacktestSubmitBody, _load_pipeline_settings_payload, post_backtest_submit
    from forven.market_data import INTERVAL_TO_MS
    from forven.policy import timeframe_evidence
    from forven.transition_evidence import result_object

    with _INTERVAL_SWEEP_LOCK:
        if strategy_id in _INTERVAL_SWEEPS:
            return {"ok": False, "error": "A sweep is already running. Refresh the strategy to check progress."}
        _INTERVAL_SWEEPS.add(strategy_id)
    try:
        row, measured, inflight = timeframe_evidence(strategy_id, include_pending=True)
        if not row:
            return {"ok": False, "error": "Strategy not found"}
        params = result_object(row.get("params"))
        symbol = str(row.get("symbol") or "").strip()
        if params is None or not symbol or symbol.upper() == "GENERIC":
            return {"ok": False, "error": "Check the saved market and parameters before running this sweep."}
        configured = _load_pipeline_settings_payload().get("gate_sweep_timeframes")
        if isinstance(configured, str):
            configured = configured.split(",")
        if not isinstance(configured, (tuple, list)):
            configured = []
        intervals = dict.fromkeys(str(item).strip().lower() for item in configured if str(item).strip())
        if not intervals:
            return {"ok": False, "error": "Choose sweep timeframes in Settings, then retry."}
        submitted, skipped, pending, errors = [], [], [], []
        for tf in intervals:
            if tf not in INTERVAL_TO_MS:
                errors.append({"timeframe": tf, "error": "Choose a supported timeframe in Settings."})
                continue
            if tf in measured or tf in inflight:
                skipped.append(tf)
                if tf in inflight:
                    pending.append(tf)
                continue
            try:
                body = BacktestSubmitBody(strategy_id=strategy_id, symbol=symbol, timeframe=tf, params=params)
                outcome = post_backtest_submit(body, skip_auto_trash=True)
                if (not isinstance(outcome, dict) or outcome.get("error") or outcome.get("status") != "succeeded"
                        or not outcome.get("result_id")):
                    raise ValueError("The interval backtest did not produce a completed result.")
                submitted.append(tf)
            except Exception as exc:
                log.warning("Timeframe sweep failed for %s/%s (%s)", strategy_id, tf, type(exc).__name__)
                errors.append({"timeframe": tf, "error": "Check market history and Diagnostics, then retry."})
        return {
            "ok": True, "strategy_id": strategy_id, "submitted": submitted, "skipped": skipped,
            "pending": pending, "errors": errors, "total_timeframes": len(intervals),
        }
    finally:
        with _INTERVAL_SWEEP_LOCK:
            _INTERVAL_SWEEPS.discard(strategy_id)


def _execute_gauntlet_step(
    action: str,
    strategy_id: str,
    strategy_type: str,
    symbol: str,
    timeframe: str,
    params: dict,
    from_state: str = "gauntlet",
) -> dict:
    """Execute a single readiness step. Returns a result dict.

    Used by both gauntlet and paper-live readiness advancement.
    The ``from_state`` parameter controls the stage label in event logs.
    """
    # ── Step 1: Multi-TF Backtest Sweep ──────────────────────────────
    if action == "run_timeframe_sweep":
        outcome = run_missing_timeframe_sweep(strategy_id)
        result = {"action": action, "recovered": 0, **outcome}
        if not outcome["ok"]:
            return {**result, "detail": outcome["error"], "error": True}
        submitted = len(outcome["submitted"])
        detail = f"Submitted {submitted} new interval backtests"
        if outcome["errors"]:
            return {**result, "detail": f"{detail}. {outcome['errors'][0]['error']}", "error": True}
        if outcome["pending"]:
            detail += f". Waiting for {len(outcome['pending'])} interval backtests already in progress."
        return {**result, "detail": detail}

    # ── Step 2: Optimization ─────────────────────────────────────────
    if action == "run_optimization":
        from forven.api_core import _persist_backtest_result_row
        from forven.strategies.optimizer import optimize_strategy

        try:
            opt_result = optimize_strategy(
                strategy_id=strategy_id,
                asset=symbol,
                strategy_type=strategy_type,
            )
            if isinstance(opt_result, dict) and not opt_result.get("error"):
                import uuid as _uuid

                _persist_backtest_result_row(
                    result_id=f"opt_{_uuid.uuid4().hex[:12]}",
                    strategy_id=strategy_id,
                    result_type="optimization",
                    symbol=symbol,
                    timeframe=timeframe,
                    start_date=None,
                    end_date=None,
                    metrics=opt_result.get("best_metrics", {}),
                    config={
                        "status": "succeeded",
                        "best_params": opt_result.get("best_params", {}),
                        "best_fitness": opt_result.get("best_fitness"),
                        # Persist the optimizer's own WFA outcome so the downstream
                        # acceptance gate can read the precheck fields (it later runs
                        # a fresh held-out bake-off as the decisive check).
                        "validated": opt_result.get("validated"),
                        "wfa_verdict": opt_result.get("wfa_verdict"),
                        **{key: opt_result.get(key) for key in (
                            "holdout_applied", "selection_window", "validation_window", "as_of",
                            "validation_dataset_fingerprint",
                            "fee_bps", "slippage_bps", "initial_capital",
                        )},
                    },
                    created_at=datetime.now(timezone.utc).isoformat(),
                )
                return {"action": "run_optimization", "detail": "Optimization completed",
                        "best_params": opt_result.get("best_params"),
                        "best_fitness": opt_result.get("best_fitness")}
            else:
                return {"action": "run_optimization", "detail": f"Optimization failed: {opt_result.get('error', 'unknown')}",
                        "error": True}
        except Exception as exc:
            log.warning("Optimization failed for %s: %s", strategy_id, exc)
            return {"action": "run_optimization", "detail": f"Optimization error: {exc}", "error": True}

    # ── Step 3: Apply Best Params ────────────────────────────────────
    if action == "apply_best_params":
        with get_db() as conn:
            opt_row = conn.execute(
                """SELECT metrics_json, config_json FROM backtest_results
                   WHERE strategy_id = ?
                      AND LOWER(TRIM(COALESCE(result_type, ''))) = 'optimization'
                      AND (deleted_at IS NULL OR TRIM(COALESCE(deleted_at, '')) = '')
                    ORDER BY created_at DESC LIMIT 1""",
                (strategy_id,),
            ).fetchone()

        if not opt_row:
            return {"action": "apply_best_params", "detail": "No optimization result found", "error": True}

        try:
            config_payload = json.loads(opt_row["config_json"]) if isinstance(opt_row["config_json"], str) else (opt_row["config_json"] or {})
        except Exception:
            config_payload = {}
        try:
            metrics_payload = json.loads(opt_row["metrics_json"]) if isinstance(opt_row["metrics_json"], str) else (opt_row["metrics_json"] or {})
        except Exception:
            metrics_payload = {}

        best_params = {}
        for payload in (config_payload, metrics_payload):
            if not isinstance(payload, dict):
                continue
            for key in ("best_params", "params"):
                candidate = payload.get(key)
                if isinstance(candidate, dict) and candidate:
                    best_params = dict(candidate)
                    break
            if best_params:
                break

        if not best_params:
            return {"action": "apply_best_params", "detail": "Optimization has empty params", "error": True}

        # Operator-owned (paper/live) strategies have FROZEN default params. This
        # step is automated (actor='system'), so the write is refused — return a
        # benign no-op so the readiness loop does not treat it as a failure.
        from forven.brain import stage_is_param_locked

        if stage_is_param_locked(from_state):
            log.info(
                "params locked: strategy %s at stage %s; apply_best_params skipped",
                strategy_id, str(from_state or "").strip().lower(),
            )
            return {"action": "apply_best_params", "detail": "strategy is operator-owned (paper/live); apply_best_params skipped"}

        # Acceptance gate (the single chokepoint): only replace the live params if
        # the candidate beats the current baseline out-of-sample. status/validated/
        # wfa_verdict may live in either persisted payload, so merge both.
        optimization_metrics = {
            **(metrics_payload if isinstance(metrics_payload, dict) else {}),
            **(config_payload if isinstance(config_payload, dict) else {}),
        }

        from forven.strategies.optimization_acceptance import apply_optimized_params_if_accepted

        # Merge the swept overrides over the CURRENT params (preferring the optimizer's
        # merged best_full_params). Writing the overrides ALONE would wipe every
        # non-swept param from the strategy — the gauntlet apply path merges
        # ({**current, **best}); mirror it so evaluation and the write use the same
        # full param set.
        current_params = params if isinstance(params, dict) else {}
        full_params = None
        for payload in (config_payload, metrics_payload):
            if isinstance(payload, dict) and isinstance(payload.get("best_full_params"), dict) and payload["best_full_params"]:
                full_params = dict(payload["best_full_params"])
                break
        new_params = {**current_params, **(full_params or best_params)}

        def _write_best_params(decision):
            with get_db() as conn:
                conn.execute(
                    "UPDATE strategies SET params = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(new_params), datetime.now(timezone.utc).isoformat(), strategy_id),
                )
            append_strategy_event(
                strategy_id=strategy_id,
                from_state=from_state,
                to_state=from_state,
                actor="system",
                reason="Applied optimized params (passed out-of-sample acceptance gate)",
                details={"params": new_params, "motion": "params_applied", "acceptance": decision.as_record()},
            )

        outcome = apply_optimized_params_if_accepted(
            strategy_id=strategy_id,
            asset=symbol,
            strategy_type=strategy_type,
            current_params=current_params,
            candidate_params=new_params,
            write_fn=_write_best_params,
            optimization_metrics=optimization_metrics,
            from_state=from_state,
            eval_timeframe=timeframe,
        )
        if outcome.get("applied"):
            return {"action": "apply_best_params", "detail": "Applied best params from optimization", "acceptance": outcome.get("decision")}

        # "Baseline retained" is a SUCCESS, not a failure: the strategy keeps its
        # current (more robust) params because the candidate did not beat them OOS.
        append_strategy_event(
            strategy_id=strategy_id,
            from_state=from_state,
            to_state=from_state,
            actor="system",
            reason=f"Optimization rejected; baseline retained ({outcome.get('reason')})",
            details={"motion": "optimization_rejected", "acceptance": outcome.get("decision")},
        )
        return {"action": "apply_best_params", "detail": f"Baseline retained: {outcome.get('reason')}", "baseline_retained": True}

    # ── Step 4: Confirmation Backtest ────────────────────────────────
    if action == "run_confirmation_backtest":
        from forven.api_core import post_backtest_submit, BacktestSubmitBody

        # For an operator-owned (paper/live) strategy the confirmation backtest is
        # wasted compute: its result can no longer mutate the frozen params/metrics
        # (Layers 1d + 2a neuter the apply + metric-sync). Skip submission entirely.
        from forven.brain import stage_is_param_locked

        if stage_is_param_locked(from_state):
            log.info(
                "params locked: strategy %s at stage %s; confirmation backtest skipped",
                strategy_id, str(from_state or "").strip().lower(),
            )
            return {"action": "run_confirmation_backtest", "detail": "strategy is operator-owned (paper/live); confirmation backtest skipped"}

        with get_db() as conn:
            strat_row = conn.execute(
                "SELECT params FROM strategies WHERE id = ?", (strategy_id,),
            ).fetchone()
        current_params = {}
        if strat_row:
            try:
                current_params = json.loads(strat_row["params"]) if isinstance(strat_row["params"], str) else (strat_row["params"] or {})
            except Exception:
                current_params = {}

        try:
            body = BacktestSubmitBody(
                strategy_id=strategy_id,
                symbol=symbol,
                timeframe=timeframe,
                params=current_params,
            )
            post_backtest_submit(body, skip_auto_trash=True)
            return {"action": "run_confirmation_backtest", "detail": "Confirmation backtest submitted"}
        except Exception as exc:
            log.warning("Confirmation backtest failed for %s: %s", strategy_id, exc)
            return {"action": "run_confirmation_backtest", "detail": f"Backtest error: {exc}", "error": True}

    # ── Step 5: Validation Suite (WFA, MC, Jitter, Cost, Regime) ─────
    if action in ("run_validation_suite", "re_run_validation_suite"):
        with get_db() as conn:
            bt_row = conn.execute(
                """SELECT result_id, symbol, timeframe, start_date, end_date
                   FROM backtest_results
                   WHERE strategy_id = ?
                     AND LOWER(TRIM(COALESCE(result_type, 'backtest'))) = 'backtest'
                     AND (deleted_at IS NULL OR TRIM(COALESCE(deleted_at, '')) = '')
                   ORDER BY created_at DESC LIMIT 1""",
                (strategy_id,),
            ).fetchone()

        if not bt_row:
            # Auto-submit a backtest so the next cycle can validate against it
            log.info("Gauntlet %s: no backtest found — auto-submitting confirmation backtest before validation", strategy_id)
            try:
                from forven.api_core import post_backtest_submit, BacktestSubmitBody
                with get_db() as conn:
                    strat_row = conn.execute(
                        "SELECT params, symbol, timeframe FROM strategies WHERE id = ?", (strategy_id,),
                    ).fetchone()
                bt_params = {}
                bt_symbol = symbol
                bt_timeframe = timeframe
                if strat_row:
                    try:
                        bt_params = json.loads(strat_row["params"]) if isinstance(strat_row["params"], str) else (strat_row["params"] or {})
                    except Exception:
                        bt_params = {}
                    bt_symbol = str(strat_row["symbol"] or symbol or "BTC/USDT").strip() or "BTC/USDT"
                    bt_timeframe = str(strat_row["timeframe"] or timeframe or "1h").strip() or "1h"
                body = BacktestSubmitBody(
                    strategy_id=strategy_id,
                    symbol=bt_symbol,
                    timeframe=bt_timeframe,
                    params=bt_params,
                )
                post_backtest_submit(body, skip_auto_trash=True)
                return {"action": "run_confirmation_backtest", "detail": "Auto-submitted missing backtest — validation will proceed next cycle"}
            except Exception as exc:
                log.warning("Auto-backtest submission failed for %s: %s", strategy_id, exc)
                return {"action": action, "detail": f"No backtest result and auto-submit failed: {exc}", "error": True}

        result_id = str(bt_row["result_id"])
        symbol = str(bt_row["symbol"] or "").strip()
        timeframe = str(bt_row["timeframe"] or "1h").strip() or "1h"
        start_date = str(bt_row["start_date"] or "").strip() or None
        end_date = str(bt_row["end_date"] or "").strip() or None

        # ARCH-03: the validation suite is submitted through the robustness
        # ENGINE, not through the HTTP endpoints. These are the same entry points
        # the FastAPI routes delegate to, so the submitted work is identical —
        # the evolution loop just no longer drags the web layer in to do it.
        from forven.robustness.engine import (
            run_cost_stress_submit,
            run_monte_carlo_submit,
            run_param_jitter_submit,
            run_regime_split_submit,
            run_walk_forward_submit,
        )
        from forven.robustness.models import (
            CostStressBody,
            MonteCarloBody,
            ParamJitterBody,
            RegimeSplitBody,
            WalkForwardBody,
        )

        robustness_results: dict[str, object] = {}
        submissions = [
            (
                "walk_forward",
                WalkForwardBody(
                    strategy_id=strategy_id,
                    symbol=symbol or "",
                    timeframe=timeframe,
                    start_date=start_date,
                    end_date=end_date,
                ),
                run_walk_forward_submit,
            ),
            ("monte_carlo", MonteCarloBody(result_id=result_id), run_monte_carlo_submit),
            (
                "param_jitter",
                ParamJitterBody(strategy_id=strategy_id, result_id=result_id),
                run_param_jitter_submit,
            ),
            (
                "cost_stress",
                CostStressBody(
                    strategy_id=strategy_id,
                    symbol=symbol or "",
                    timeframe=timeframe,
                    start_date=start_date,
                    end_date=end_date,
                ),
                run_cost_stress_submit,
            ),
            ("regime_split", RegimeSplitBody(result_id=result_id), run_regime_split_submit),
        ]
        for test_name, body, runner in submissions:
            try:
                if test_name in {"walk_forward", "cost_stress"} and not symbol:
                    raise ValueError("baseline backtest is missing symbol metadata")
                robustness_results[test_name] = runner(body)
            except Exception as exc:
                log.warning("Robustness test %s failed for %s: %s", test_name, strategy_id, exc)
                robustness_results[test_name] = f"error: {exc}"

        # NOTE: do NOT compute the composite score here. The validation tests above are
        # submitted ASYNCHRONOUSLY (they persist a 'running' placeholder and run on a
        # background executor), so the real artifacts are not written yet — an eager
        # recompute would read stale/missing rows. The canonical scorer
        # (_recalculate_robustness_score) runs as each test completes in the background,
        # keeping composite_robustness_score current once real artifacts land.

        return {"action": action, "detail": "Validation suite submitted", "robustness": robustness_results}

    # No automated action for this step
    log.info("Gauntlet readiness: no automated action for step %r on %s", action, strategy_id)
    return {"action": "none", "detail": f"Step {action} requires manual intervention",
            "step": action}


def _advance_gauntlet_readiness(
    strategy_id: str,
    strategy_type: str,
    symbol: str,
    timeframe: str,
    params: dict,
    drain: bool = False,
    deadline: float | None = None,
) -> dict:
    """Drive a gauntlet strategy through the promotion pipeline.

    When drain=False (legacy), advances one step and returns.
    When drain=True, loops through all steps until the strategy is ready,
    an error occurs, or the deadline is reached.

    Returns a dict describing what was done so the caller can track progress.
    """
    completed_steps: list[str] = []
    last_blocking_step: str | None = None  # detect no-progress loops

    while True:
        # Check time budget
        if drain and deadline is not None and time.monotonic() > deadline:
            return {"action": "drain_timeout", "detail": f"Drain budget expired after completing {len(completed_steps)} steps",
                    "completed_steps": completed_steps}

        # Evidence checklist only. On "ready" the caller runs the REAL gate via
        # _attempt_stage_promotion, which records the rejection and submits a
        # missing held-back test. A dry-run gate step here would stop the drain
        # first, and each gate-blocked strategy would then use up an assignment slot.
        readiness = check_promotion_readiness(strategy_id, include_gate=False)
        if readiness.get("ready"):
            detail = "All readiness checks passed"
            if completed_steps:
                detail += f" (drained {len(completed_steps)} steps: {', '.join(completed_steps)})"
            return {"action": "ready", "detail": detail, "completed_steps": completed_steps}

        steps = readiness.get("steps", [])
        target_step = None
        for step in steps:
            if step["status"] in ("failed",):
                target_step = step
                break

        if target_step is None:
            detail = "No blocking failures remain"
            if completed_steps:
                detail += f" (drained {len(completed_steps)} steps: {', '.join(completed_steps)})"
            return {"action": "ready", "detail": detail, "completed_steps": completed_steps}

        action = target_step.get("actionable")
        step_name = target_step.get("name", "unknown")

        # ── No-progress guard: if we just executed this same step and
        #    it's still the first failing step, we're stuck in a loop.
        if drain and last_blocking_step == step_name and completed_steps and completed_steps[-1] == action:
            log.warning(
                "Gauntlet drain: step %r for %s succeeded but made no progress — breaking out to avoid infinite loop",
                step_name, strategy_id,
            )
            return {"action": "no_progress", "step": step_name,
                    "detail": f"Step {step_name!r} succeeded but readiness unchanged — strategy may need manual review",
                    "completed_steps": completed_steps}

        last_blocking_step = step_name

        log.info(
            "Gauntlet readiness: advancing %s — step %r needs action %r",
            strategy_id, step_name, action,
        )

        # ── Execute the step ──────────────────────────────────────────
        step_result = _execute_gauntlet_step(
            action=action,
            strategy_id=strategy_id,
            strategy_type=strategy_type,
            symbol=symbol,
            timeframe=timeframe,
            params=params,
        )

        # On error or non-automatable step, stop immediately
        if step_result.get("error") or step_result.get("action") == "none":
            step_result["completed_steps"] = completed_steps
            return step_result

        completed_steps.append(action)
        log.info(
            "Gauntlet readiness: completed step %r for %s (drain=%s, completed=%d)",
            action, strategy_id, drain, len(completed_steps),
        )

        # Without drain mode, return after one step (legacy behavior)
        if not drain:
            step_result["completed_steps"] = completed_steps
            return step_result

        # With drain mode, loop back to check for the next step
        continue


def _publish_matrix_metrics(
    candidate: dict, *, run_id: str, symbol: str, timeframe: str, metrics: dict, fitness: float,
) -> tuple[dict, dict] | None:
    """Only the unchanged, still eligible candidate may receive this run's observations."""
    from forven.backtest_publication import matrix_run_metrics, metrics_for_new_run, strategy_snapshot
    from forven.gauntlet.store import WORKFLOW_TERMINAL_STATUSES, latest_workflow_status

    strategy_id = candidate["id"]
    previous = candidate.get("metrics")
    if isinstance(previous, str):
        try:
            previous = json.loads(previous)
        except ValueError:
            previous = None
    observed = metrics_for_new_run(metrics, previous)
    observed["fitness"] = fitness
    data = json.dumps(observed)
    name = build_strategy_container_name(symbol=symbol, type_=candidate.get("type", ""), strategy_id=strategy_id)
    expected = strategy_snapshot(candidate)
    with get_db() as conn:
        # A matrix can take minutes. Never update a newly promoted book's
        # metrics, even if the selected asset has not changed.
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM strategies WHERE id=?", (strategy_id,)).fetchone()
        if not row:
            return None
        current = dict(row)
        if not _is_pipeline_candidate_strategy(current):
            return None
        current["stage"] = _strategy_stage(current)  # match get_strategies
        if (
            current["stage"] not in {"quick_screen", "gauntlet"}
            or strategy_snapshot(current) != expected
            or current["metrics"] != candidate.get("metrics")
            or current["owner"] != candidate.get("owner")
            or current["name"] != candidate.get("name")
        ):
            return None
        workflow = latest_workflow_status(strategy_id, conn=conn)
        if workflow is not None and (
            workflow not in WORKFLOW_TERMINAL_STATUSES
            or (current["stage"] == "gauntlet" and workflow != "passed")
        ):
            return None
        if conn.execute(
            "SELECT 1 FROM approvals WHERE target_type='strategy' AND target_id=? AND status IN ('pending_approval','pending')",
            (strategy_id,),
        ).fetchone():
            return None
        if matrix_run_metrics(conn, strategy_id, run_id, symbol, timeframe) != metrics:
            return None
        if block_cross_asset_symbol_rehome(conn, strategy_id, symbol, source="evolution_context_select"):
            return None
        conn.execute(
            "UPDATE strategies SET metrics=?, symbol=?, timeframe=?, name=?, updated_at=? WHERE id=?",
            (data, symbol, timeframe, name, datetime.now(timezone.utc).isoformat(), strategy_id),
        )
        # Carry the exact state we just published into any later archive.
        # A re-read after the promotion attempt could bind a different run.
        published = conn.execute(
            f"SELECT {REVIEW_COLUMNS} FROM strategies s WHERE s.id=?", (strategy_id,),
        ).fetchone()
        return observed, review(published)


def _load_recent_execution_metrics(
    strategy_id: str,
    *,
    execution_pattern: str,
    lookback_hours: int,
) -> dict | None:
    from forven.evidence_quality import PAPER_EXIT_OK_SQL

    cutoff = (datetime.now(timezone.utc) - timedelta(hours=lookback_hours)).isoformat()
    with get_db() as conn:
        trade_rows = conn.execute(
            f"""
            SELECT pnl_pct
            FROM trades
            WHERE COALESCE(strategy_id, strategy) = ?
              AND status = 'CLOSED'
              AND pnl_pct IS NOT NULL AND ({PAPER_EXIT_OK_SQL})
              AND LOWER(COALESCE(execution_type, '')) LIKE ?
              AND datetime(closed_at) >= datetime(?)
            """,
            (strategy_id, execution_pattern, cutoff),
        ).fetchall()

    pnls = [float(row["pnl_pct"]) for row in trade_rows if row["pnl_pct"] is not None]
    if not pnls:
        return None
    return compute_live_metrics(pnls)


def _run_backtest_validation_sync(
    strategy_id: str,
    strategy_type: str,
    symbol: str,
    timeframe: str = "1h",
    bars: int | None = None,
    params: dict | None = None,
) -> dict:
    """Run a deterministic validation backtest using the local backtest engine."""
    from forven.strategies.backtest import backtest_strategy

    normalized_timeframe = _normalize_timeframe(timeframe, "1h")
    resolved_bars = int(bars) if bars else _bars_for_validation_timeframe(normalized_timeframe)
    resolved_params = params if isinstance(params, dict) else {}
    result = backtest_strategy(
        strategy_id=strategy_id,
        asset=symbol,
        strategy_type=strategy_type,
        params=resolved_params,
        bars=resolved_bars,
        timeframe=normalized_timeframe,
        leverage=float(resolved_params.get("leverage", 3.0)),
        regime_gate=True,  # P1-4: Match live regime gating in validation
        sync_strategy_state=False,
    )
    if isinstance(result, dict):
        return result
    return {"result": result}


def _backtest_matrix_workers() -> int:
    """Read configured parallel matrix worker count from settings."""
    raw = kv_get("forven:settings", {})
    settings = raw if isinstance(raw, dict) else {}
    return _coerce_int(settings.get("backtest_matrix_workers"), 4, 1, 8)


def _run_backtest_validation_matrix_sync(
    strategy_id: str,
    strategy_type: str,
    symbol: str,
    timeframe: str,
    params: dict | None = None,
) -> dict:
    from forven.backtest_publication import matrix_run_metrics

    contexts = _build_validation_contexts(symbol, timeframe, params=params)

    def _validate_one_context(ctx: tuple[str, str]) -> dict:
        """Run a single backtest context. Designed for thread pool execution."""
        candidate_symbol, candidate_timeframe = ctx
        candidate_bars = _bars_for_validation_timeframe(candidate_timeframe)
        try:
            result = _run_backtest_validation_sync(
                strategy_id=strategy_id,
                strategy_type=strategy_type,
                symbol=candidate_symbol,
                timeframe=candidate_timeframe,
                bars=candidate_bars,
                params=params,
            )
        except Exception as exc:
            return {
                "symbol": candidate_symbol, "timeframe": candidate_timeframe,
                "bars": candidate_bars, "fitness": 0.0, "error": str(exc),
            }

        if not isinstance(result, dict):
            return {
                "symbol": candidate_symbol, "timeframe": candidate_timeframe,
                "bars": candidate_bars, "fitness": 0.0, "error": "invalid_backtest_payload",
            }
        if result.get("error"):
            return {
                "symbol": candidate_symbol, "timeframe": candidate_timeframe,
                "bars": candidate_bars, "fitness": 0.0, "error": str(result.get("error")),
            }

        # A failed save cannot borrow a previous run's baseline to pass a
        # gate. Rank only committed, visible measurements from this market.
        run_id = str(result.get("run_id") or "")
        metrics = None
        if run_id and not result.get("persist_failed") and result.get("metrics"):
            with get_db() as conn:
                metrics = matrix_run_metrics(conn, strategy_id, run_id, candidate_symbol, candidate_timeframe)
        if not metrics:
            return {
                "symbol": candidate_symbol, "timeframe": candidate_timeframe,
                "bars": candidate_bars, "fitness": 0.0, "error": "validation_result_unavailable",
            }
        fitness = float(score_strategy(metrics))
        return {
            "symbol": candidate_symbol, "timeframe": candidate_timeframe,
            "bars": candidate_bars, "fitness": fitness, "metrics": metrics,
            "run_id": run_id, "error": None,
        }

    configured_workers = _backtest_matrix_workers()
    max_workers = max(1, min(configured_workers, len(contexts)))

    attempts: list[dict] = []
    best: dict | None = None

    if max_workers == 1:
        entries = [_validate_one_context(ctx) for ctx in contexts]
    else:
        log.info(
            "Matrix validation: %d contexts with %d parallel workers for %s",
            len(contexts), max_workers, strategy_id,
        )
        # map runs in parallel but yields in preference order. An exact tie
        # must never change the selected market just because a worker was fast.
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            entries = list(executor.map(_validate_one_context, contexts))

    for entry in entries:
        attempts.append({k: v for k, v in entry.items() if k != "metrics"})
        if entry.get("error") is not None:
            continue
        if best is None or _is_better_validation_candidate(
            entry["fitness"], entry["metrics"], float(best["fitness"]), best["metrics"],
        ):
            best = entry

    return {
        "contexts": attempts,
        "best": best,
    }


async def run_backtest_validation(
    strategy_id: str,
    strategy_type: str,
    symbol: str,
    timeframe: str = "1h",
    bars: int | None = None,
    params: dict | None = None,
) -> dict:
    """Async wrapper for deterministic backtest validation."""
    return await asyncio.to_thread(
        _run_backtest_validation_sync,
        strategy_id,
        strategy_type,
        symbol,
        timeframe,
        bars,
        params,
    )


def run_testing_step(code_first: bool = True) -> dict:
    """Run the testing step with a non-overlapping process guard.

    Scheduler timeouts can leave threadpool work running in the background.
    This lock prevents a second testing pass from starting until the first one
    fully exits.
    """
    global _TESTING_STEP_RUNNING_SINCE
    if not _TESTING_STEP_LOCK.acquire(blocking=False):
        running_for = None
        if _TESTING_STEP_RUNNING_SINCE is not None:
            running_for = round(max(time.monotonic() - _TESTING_STEP_RUNNING_SINCE, 0.0), 3)
        log.warning(
            "Evolution testing step skipped: previous invocation still running (running_for=%ss)",
            running_for if running_for is not None else "unknown",
        )
        return {
            "assigned": False,
            "assigned_count": 0,
            "validated": False,
            "validated_count": 0,
            "promoted": False,
            "promoted_count": 0,
            "archived": False,
            "archived_count": 0,
            "strategy_id": None,
            "task_id": None,
            "strategy_ids": [],
            "task_ids": [],
            "validation_results": [],
            "promoted_ids": [],
            "archived_ids": [],
            "gate_results": [],
            "candidate_count": 0,
            "reason": "testing_step_already_running",
            "running_for_seconds": running_for,
        }

    _TESTING_STEP_RUNNING_SINCE = time.monotonic()
    try:
        return _run_testing_step_impl(code_first=code_first)
    finally:
        _TESTING_STEP_RUNNING_SINCE = None
        _TESTING_STEP_LOCK.release()


_GAUNTLET_STALE_DAYS = 10
_GAUNTLET_ZERO_TRADE_DAYS = 2
_GAUNTLET_LOW_QUALITY_DAYS = 3
_GAUNTLET_LOW_TRADE_DAYS = 5
_QUICK_SCREEN_STALE_DAYS = 7
# Backstop for the "alive-looking but permanently un-promotable" blind spot: a
# gauntlet strategy with decent-looking metrics (positive sharpe, enough trades)
# that nonetheless keeps failing the gauntlet->paper gate (too few OOS trades,
# mis-ordered/stale validation artifacts, unloadable runtime) matches none of the
# quality rules above and churns forever. After this many days still failing the
# gate, archive it regardless of reason. Generous so the gauntlet workflow has
# ample time to legitimately promote or fail it first.
_GAUNTLET_UNPROMOTABLE_DAYS = 2.0

# Gauntlet-gate failures that mean "no validation evidence YET" rather than
# "tested and failed". A freshly-entered strategy legitimately fails these until
# the gauntlet workflow runs its validations, so the un-promotable backstop must
# NOT archive on them (that would kill strategies merely queued behind a backed-up
# pipeline). Quality rejects imply the artifacts DO exist, so those remain
# archivable. "Ordering violation" / stale-freshness do NOT: they mean the tests
# need a re-run (policy's stale_validation, an evidence-absence code everywhere
# else), and archiving on them killed a 5/5-passing strategy whose only "fault"
# was an agent re-optimizing it (S19944, 2026-10-22).
_PENDING_EVIDENCE_GATE_MARKERS = (
    "ordering violation",
    "stale validation tests",
    "requires at least one persisted",
    "no gauntlet metrics",
    "canonical backtest",
    "strategy not found",
    "dataqualityhold",
    "rerun the screen backtest",
    "trades over the whole screen window",
    "statistically meaningless at this sample size",
    # Research holdout: waiting on the one-shot test, or on the next quarterly
    # roll once the family's test budget is spent. A completed held-back FAIL
    # ("Held-back test failed") is merit and still archives.
    "held-back test needs operator review",
    "held-back test pending",
    "held-back test budget",
    # Deflated-Sharpe gate: the DSR could not be computed (e.g. a compacted trades
    # artifact). Evidence absence, not merit; a backtest re-run makes it computable.
    "deflated-sharpe could not be computed",
)


def _is_pending_evidence_gate_reason(reason: str) -> bool:
    """Keep the policy classification intact through fallback testing and its history."""
    if getattr(reason, "reason_code", None) not in (None, "", "gate_reject"):
        return classify_rejection_reason(reason)[1] == "evidence"
    text = _normalize_gate_failure_text(reason).lower()
    return (classify_rejection_reason(text)[1] == "evidence"
            or any(marker in text for marker in _PENDING_EVIDENCE_GATE_MARKERS))


def _merit_attempts(strategy_id: str, threshold: int) -> int:
    """Repeatedly observing the same failure, even across days, is one attempt."""
    attempts: set[tuple[str, str]] = set()
    with get_db() as conn:
        events = conn.execute(
            """SELECT se.reason,
                      CASE WHEN json_valid(se.details_json)
                           THEN json_extract(se.details_json, '$.gate_reason_code') END AS code,
                      CASE WHEN json_valid(se.details_json)
                           THEN json_extract(se.details_json, '$.gate_evidence_id') END AS observation
               FROM strategy_events se JOIN strategies s ON s.id=se.strategy_id
               WHERE se.strategy_id=? AND (se.reason LIKE 'Gate failure:%'
                                            OR se.reason LIKE '%gauntlet blocked: Gate%')
                 AND se.reason NOT LIKE '%canonical backtest%'
                 AND julianday(se.created_at) >= julianday(COALESCE(NULLIF(s.stage_changed_at,''), '1970-01-01'))""",
            (strategy_id,),
        )
        for event in events:
            reason = _normalize_gate_failure_text(event["reason"])
            failure = GateRejection(reason, event["code"])
            if _is_pending_evidence_gate_reason(failure):
                continue
            attempts.add((classify_rejection_reason(failure)[0], str(event["observation"] or reason[:300])))
            if len(attempts) >= threshold:
                break
    return len(attempts)


# Strategies in these stages must have a loadable runtime: gauntlet needs it
# to backtest, paper needs it to evaluate live bars. A strategy whose runtime
# cannot load sits silently forever (it can never trade, so trade/duration
# gates never fire) — the S00785/S04585 paper-rot case.
_RUNTIME_HYGIENE_STAGES = ("gauntlet", "paper")

# Grace period before demotion, so a strategy isn't archived over a transient
# registry problem (e.g. a custom module mid-edit). Within the grace window the
# sweep only logs a warning.
_RUNTIME_UNLOADABLE_MIN_AGE_HOURS = 24.0


def _runtime_unloadable_reason(strategy_type: object, runtime_type: object) -> str | None:
    """Return why a strategy's runtime cannot load, or None if it resolves."""
    from forven.strategies.registry import runtime_unloadable_reason

    return runtime_unloadable_reason(strategy_type, runtime_type)


def _sweep_unloadable_runtimes(now: datetime) -> int:
    """Separate a broken runtime from a measured failure. Paper remains operator-owned."""
    archived = 0
    try:
        with get_db() as conn:
            rows = conn.execute(
                f"SELECT {REVIEW_COLUMNS} FROM strategies s WHERE LOWER(TRIM(s.stage)) IN ('gauntlet', 'paper')"
            ).fetchall()
    except Exception as exc:
        log.warning("Runtime hygiene sweep could not list strategies: %s", exc)
        return 0

    for row in rows:
        reason = _runtime_unloadable_reason(row["type"], row["runtime_type"])
        if not reason:
            continue

        stage = str(row["stage"] or "").strip().lower()
        try:
            changed_at = datetime.fromisoformat(str(row["stage_changed_at"]))
            if changed_at.tzinfo is None:
                changed_at = changed_at.replace(tzinfo=timezone.utc)
            age_hours = (now - changed_at).total_seconds() / 3600
        except Exception:
            age_hours = 0.0

        if (stage == "paper" or age_hours < _RUNTIME_UNLOADABLE_MIN_AGE_HOURS
                or reason.startswith("runtime resolution error")):
            log.warning("The %s strategy %s needs runtime review: %s", stage, row["id"], reason)
            continue

        try:
            result = archive_untestable(
                row["id"], code="runtime_unloadable", detail=reason, actor="pipeline_sweep",
                cleanup_review=review(row),
            )
            if result.get("to") != "archived" or result.get("reason_code"):
                continue
            archived += 1
            log_activity(
                "error",
                "pipeline",
                f"Archived {row['id']} from {stage}: runtime cannot load — {reason}",
            )
            log.warning("Runtime hygiene archived %s from %s: %s", row["id"], stage, reason)
        except Exception as exc:
            log.warning("Runtime hygiene failed to archive %s: %s", row["id"], exc)

    return archived


_SWEEP_COOLDOWN_KEY = "pipeline:last_hygiene_sweep"
_SWEEP_COOLDOWN_SECONDS = 300  # Don't sweep more than once per 5 min

_TERMINAL_ORPHAN_STAGES = ("archived", "rejected", "backtest_failed", "trash")


def _close_terminal_stage_orphan_positions() -> int:
    """ARCH-1 backstop: flatten open PAPER positions still attached to a
    terminal-stage strategy.

    transition_stage force-closes paper positions at archive time; this sweep
    reaps any that predate that hook or whose close was skipped on a venue-read
    hiccup (the S03517/E0088 orphan class — position kept marking while the
    scanner no longer ran its exits). Open LIVE positions on a terminal strategy
    are never auto-closed here — they are logged loudly for the operator, since
    a real-money close must be a deliberate action.
    """
    placeholders = ", ".join("?" for _ in _TERMINAL_ORPHAN_STAGES)
    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT DISTINCT COALESCE(NULLIF(t.strategy_id, ''), t.strategy) AS sid,
                   LOWER(COALESCE(t.execution_type, 'live')) AS exec_type
            FROM trades t
            JOIN strategies s ON s.id = COALESCE(NULLIF(t.strategy_id, ''), t.strategy)
            WHERE t.status = 'OPEN'
              AND LOWER(TRIM(COALESCE(s.stage, ''))) IN ({placeholders})
            """,
            _TERMINAL_ORPHAN_STAGES,
        ).fetchall()
    paper_sids: set[str] = set()
    live_sids: set[str] = set()
    for row in rows:
        sid = str(row["sid"] or "").strip()
        if not sid:
            continue
        if str(row["exec_type"]) in ("paper", "paper_challenger"):
            paper_sids.add(sid)
        elif str(row["exec_type"]) != "simulation":
            live_sids.add(sid)
    if live_sids:
        log.error(
            "Terminal-stage strategies hold OPEN LIVE positions — close them manually: %s",
            ", ".join(sorted(live_sids)),
        )
    closed_count = 0
    if paper_sids:
        from forven.trade_state import close_open_paper_trades_for_strategy

        for sid in sorted(paper_sids):
            try:
                closure = close_open_paper_trades_for_strategy(
                    sid,
                    close_reason="terminal_stage_close",
                    note="Auto-closed by pipeline-hygiene sweep: strategy is in a terminal stage",
                )
                closed_count += len(closure.get("closed") or [])
                if closure.get("closed"):
                    log.warning(
                        "Hygiene sweep closed %d orphan paper position(s) on terminal strategy %s",
                        len(closure["closed"]), sid,
                    )
            except Exception:
                log.warning("Hygiene sweep orphan close failed for %s", sid, exc_info=True)
    return closed_count


# Re-alert at most hourly per strategy while a live position stays unmanaged
# (the hygiene sweep itself runs every ~5 minutes).
_UNMANAGED_LIVE_ALERT_KEY = "pipeline:unmanaged_live_alerted"
_UNMANAGED_LIVE_ALERT_INTERVAL_SECONDS = 3600


def _alert_unmanaged_live_positions() -> int:
    """STRAND-1 backstop: alert on OPEN live trades whose strategy is not live.

    The scanner runs exits for a live position only while its strategy is in
    the live stage. Anything else (archived, demoted to paper or gauntlet, or a
    move that predates the transition guard, like S06153/E0630 on 2026-10-15)
    leaves the position with no exit but its exchange stop. Never auto-closed
    here: a real-money close must be a deliberate operator action, so this
    raises a critical alert per strategy (deduped by the notification policy).
    Returns the number of strategies alerted on.
    """
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT COALESCE(NULLIF(t.strategy_id, ''), t.strategy) AS sid,
                   COALESCE(s.stage, s.status, '') AS stage,
                   t.id AS trade_id, t.asset AS asset, t.direction AS direction
            FROM trades t
            JOIN strategies s ON s.id = COALESCE(NULLIF(t.strategy_id, ''), t.strategy)
            WHERE t.status = 'OPEN'
              AND LOWER(COALESCE(t.execution_type, 'live')) NOT IN
                  ('paper', 'paper_challenger', 'simulation')
            ORDER BY sid, t.id
            """
        ).fetchall()
    stranded: dict[str, dict] = {}
    for row in rows:
        stage = normalize_stage(str(row["stage"] or "")) or ""
        if stage == "live_graduated":
            continue
        sid = str(row["sid"] or "").strip()
        if not sid:
            continue
        entry = stranded.setdefault(sid, {"stage": stage, "trades": []})
        entry["trades"].append(f"{row['trade_id']} ({row['asset']} {row['direction']})")
    if not stranded:
        return 0
    from forven.notifications import emit_notification

    now = datetime.now(timezone.utc)
    alerted = kv_get(_UNMANAGED_LIVE_ALERT_KEY) or {}
    if not isinstance(alerted, dict):
        alerted = {}
    for sid, entry in sorted(stranded.items()):
        trades = ", ".join(entry["trades"])
        log.error(
            "Open LIVE position(s) with no live strategy managing exits: %s in %s — %s",
            sid, entry["stage"] or "unknown", trades,
        )
        try:
            last = datetime.fromisoformat(str(alerted.get(sid)))
            if (now - last).total_seconds() < _UNMANAGED_LIVE_ALERT_INTERVAL_SECONDS:
                continue
        except (TypeError, ValueError):
            pass
        alerted[sid] = now.isoformat()
        try:
            emit_notification(
                "risk_critical",
                severity="critical",
                source="pipeline_hygiene",
                title=f"Unmanaged live position: {sid} is in {entry['stage'] or 'unknown'}",
                summary=(
                    f"{trades} is open with real money, but {sid} is not live, so nothing "
                    "runs its exit except the exchange stop. Close it from the trading "
                    "desk, or move the strategy back to live."
                ),
                metadata={
                    "strategy_id": sid,
                    "stage": entry["stage"],
                    "trades": entry["trades"],
                    "execution_type": "live",
                },
                dedupe_key=f"unmanaged_live_position:{sid}",
            )
        except Exception:
            log.warning("Failed to alert on unmanaged live position for %s", sid, exc_info=True)
    kv_set(_UNMANAGED_LIVE_ALERT_KEY, {k: v for k, v in alerted.items() if k in stranded})
    return len(stranded)


def _sweep_pipeline_hygiene() -> dict[str, int]:
    """Archive obviously dead strategies in gauntlet and quick_screen.

    Runs at the start of each testing cycle to keep the pipeline flowing.
    Returns counts of archived strategies per stage.
    """
    # Cooldown — don't sweep every tick
    try:
        last_sweep = kv_get(_SWEEP_COOLDOWN_KEY)
        if last_sweep:
            from datetime import datetime, timezone
            last_dt = datetime.fromisoformat(str(last_sweep))
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - last_dt).total_seconds()
            if age < _SWEEP_COOLDOWN_SECONDS:
                return {"skipped": True}
    except Exception:
        pass

    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    archived = {"gauntlet": 0, "quick_screen": 0}

    try:
        with get_db() as conn:
            rows = conn.execute(
                f"""SELECT {REVIEW_COLUMNS}, s.created_at,
                          (
                            SELECT json_object('reason', se.reason, 'code',
                                CASE WHEN json_valid(se.details_json)
                                THEN json_extract(se.details_json, '$.gate_reason_code') END)
                            FROM strategy_events se
                            WHERE se.strategy_id = s.id
                              AND (
                                  se.reason LIKE 'Gate failure:%'
                                  OR se.reason LIKE '%gauntlet blocked: Gate%'
                                  OR se.reason LIKE 'Duplicate with active strategy%'
                              )
                              AND se.reason NOT LIKE '%canonical backtest%'
                              -- Only count a gate failure EARNED in the strategy's
                              -- CURRENT stage tenure. A failure that predates this
                              -- stage entry is stale: a freshly revived/recovered
                              -- strategy must get a fresh verdict, not be archived on
                              -- the pre-revival reason that killed it last time.
                              AND se.created_at >= COALESCE(
                                  s.stage_changed_at, s.created_at, '1970-01-01T00:00:00+00:00'
                              )
                            ORDER BY se.created_at DESC, se.id DESC
                            LIMIT 1
                          ) AS latest_gate_reason
                   FROM strategies s
                   WHERE LOWER(TRIM(COALESCE(s.stage, ''))) IN ('gauntlet', 'quick_screen')"""
            ).fetchall()

            from forven.pipeline_activity import current_workflows

            workflows = current_workflows(conn, [row["id"] for row in rows], details=True)
        # Promotion-gate config + evaluator for the un-promotable backstop (Rule 6).
        # _evaluate_gauntlet_gate is the pure, read-only gauntlet->paper gate (no
        # slot-contention wrapper, no rejection-record side effects), so evaluating
        # it here neither logs nor archives slot-blocked challengers.
        from forven.policy import _evaluate_gauntlet_gate, load_pipeline_config
        pipeline_config = load_pipeline_config()

        # 2026-10 gate plan: strategies waiting in the paper queue (forven.paper_pool)
        # passed the paper door and wait only for capacity — never archive them
        # for staleness. The research door admits any positive out-of-sample edge,
        # so the low-quality Sharpe bar (Rule 4) applies only under Strict paper.
        from forven import paper_door
        from forven.policy import paper_queue_snapshot

        try:
            queued_ids = {str(entry["strategy_id"]) for entry in paper_queue_snapshot(limit=100000)}
        except Exception:
            queued_ids = set()
        low_quality_sharpe = 0.3 if paper_door.is_strict(pipeline_config) else 0.0
        from forven import quick_screen_rule
        from forven.transition_evidence import result_object

        fair_sample = not quick_screen_rule.is_strict(pipeline_config.get("quick_screen"))

        for row in rows:
            strat_id = row["id"]
            stage = str(row["stage"]).strip().lower()
            if owns_verdict(workflows.get(strat_id)):
                continue
            metrics = result_object(row["metrics"])
            if metrics is None:
                continue  # A bad payload must not poison the sweep or become a zero-trade verdict.

            # Compute age in days
            try:
                changed_at = datetime.fromisoformat(row["stage_changed_at"])
                if changed_at.tzinfo is None:
                    changed_at = changed_at.replace(tzinfo=timezone.utc)
                age_days = (now - changed_at).total_seconds() / 86400
            except Exception:
                age_days = 0

            # The top-level numbers are the out-of-sample slice. Under the fair-sample
            # rule the quick screen judges the whole window, so the sweep reads the same
            # whole-window view instead of overruling the gate on the 30% tail alone.
            if metrics.get(REQUEUE_STALE_METRICS_KEY) or strat_id in queued_ids:
                continue
            event = result_object(row["latest_gate_reason"]) or {}
            latest_gate_reason = GateRejection(event.get("reason") or "", event.get("code"))
            if latest_gate_reason and _is_pending_evidence_gate_reason(latest_gate_reason):
                continue
            try:
                judged = quick_screen_rule.whole_window(metrics) if fair_sample and stage == "quick_screen" else metrics
                count = judged.get("total_trades")
                sample = _to_float(count, default=math.nan)
                if count is not None and (isinstance(count, bool) or not sample.is_integer() or sample < 0):
                    continue
                sharpe = _to_float(judged.get("sharpe_ratio", judged.get("sharpe")), default=math.nan)
                net = _to_float(judged.get("total_return_pct", judged.get("total_return", judged.get("cagr"))),
                                default=math.nan)
            except (ValueError, TypeError, OverflowError):
                continue
            if not math.isfinite(sharpe):
                sharpe = math.nan
            reason = untestable = None
            if stage == "gauntlet":
                if sample == 0 and age_days > _GAUNTLET_ZERO_TRADE_DAYS:
                    reason = f"No trades after {age_days:.0f}d in gauntlet"
                    untestable = "no_signal"
                elif sharpe < 0 and sample >= 5:
                    reason = f"Negative sharpe ({sharpe:.3f}) with {int(sample)} trades"
                elif age_days > _GAUNTLET_STALE_DAYS and metrics.get("fitness") is None:
                    reason = f"No fitness after {age_days:.0f}d in gauntlet"
                    untestable = "missing_evidence"
                elif sharpe < low_quality_sharpe and age_days > _GAUNTLET_LOW_QUALITY_DAYS and sample > 0:
                    reason = f"Low sharpe ({sharpe:.3f}) after {age_days:.0f}d in gauntlet"
                elif 0 < sample < 10 and age_days > _GAUNTLET_LOW_TRADE_DAYS:
                    reason = f"Only {int(sample)} trades after {age_days:.0f}d in gauntlet"
                    untestable = "no_signal"

                # Rule 6: Persistently un-promotable (the blind-spot backstop). A
                # strategy that LOOKS alive (positive sharpe, enough trades, fitness
                # set) escapes every rule above, yet may still be unable to clear the
                # gauntlet->paper gate — and the failure-counter archiver never fires
                # because routine promotion attempts are silent. Reason-agnostic and
                # churn-proof: re-promotion just restarts the grace clock, and a
                # strategy that becomes promotable leaves gauntlet on its own before
                # this fires. Slot-blocked challengers are NOT archived because the
                # pure gate evaluator passes them (slot contention lives in the
                # evaluate_promotion wrapper, which we deliberately bypass here).
                elif age_days > _GAUNTLET_UNPROMOTABLE_DAYS:
                    try:
                        _gate_ok, _gate_reason = _evaluate_gauntlet_gate(strat_id, pipeline_config, dry_run=True)
                    except Exception as gate_exc:
                        _gate_ok, _gate_reason = True, f"gate eval errored: {gate_exc}"
                    # Only archive a genuinely TESTED-AND-FAILED strategy; a "no
                    # evidence yet" failure may just be a strategy queued behind a
                    # backed-up gauntlet workflow, so leave those for the workflow
                    # (and the >10d stale rule) instead.
                    if not _gate_ok and not _is_pending_evidence_gate_reason(_gate_reason):
                        reason = (
                            f"Un-promotable after {age_days:.0f}d in gauntlet "
                            f"(still fails paper gate: {_gate_reason})"
                        )

            elif stage == "quick_screen":
                if _is_terminal_quick_screen_gate_failure(latest_gate_reason):
                    reason = f"Terminal gate failure: {_normalize_gate_failure_text(latest_gate_reason)}"
                elif age_days > _QUICK_SCREEN_STALE_DAYS and not metrics:
                    reason = f"Untested after {age_days:.0f}d in quick_screen"
                    untestable = "missing_evidence"
                elif sample > 0 and sharpe < 0 and math.isfinite(net) and net < 0:
                    reason = f"Negative sharpe ({sharpe:.3f}) and negative return"
                elif sample == 0 and age_days > _GAUNTLET_ZERO_TRADE_DAYS:
                    reason = "No trades after testing"
                    untestable = "no_signal"

            if reason:
                try:
                    if untestable:
                        result = archive_untestable(
                            strat_id, code=untestable, detail=reason, actor="pipeline_sweep",
                            cleanup_review=review(row),
                        )
                    else:
                        result = transition_stage(
                            strat_id, "archived", reason=f"Pipeline hygiene: {reason}", actor="pipeline_sweep",
                            evidence={"cleanup_review": review(row)},
                        )
                    if result.get("to") == "archived" and not result.get("reason_code"):
                        archived[stage] += 1
                        log.info("Pipeline sweep archived %s: %s", strat_id, reason)
                except Exception as exc:
                    log.warning("Pipeline sweep failed to archive %s: %s", strat_id, exc)

        runtime_archived = _sweep_unloadable_runtimes(now)
        if runtime_archived:
            archived["unloadable_runtime"] = runtime_archived

        orphan_closed = _close_terminal_stage_orphan_positions()
        if orphan_closed:
            archived["orphan_positions_closed"] = orphan_closed

        try:
            _alert_unmanaged_live_positions()
        except Exception:
            log.warning("Unmanaged live position check failed", exc_info=True)

        total = sum(archived.values())
        if total:
            log.warning(
                "Pipeline hygiene sweep archived %d strategies (gauntlet=%d, quick_screen=%d)",
                total, archived["gauntlet"], archived["quick_screen"],
            )
            try:
                from forven.notifications import emit_notification
                emit_notification(
                    "pipeline_hygiene",
                    severity="info",
                    source="evolution",
                    title="Pipeline hygiene sweep",
                    summary=f"Archived {total} dead strategies: {archived['gauntlet']} gauntlet, {archived['quick_screen']} quick_screen",
                    channel_name="alerts",
                    dedupe_key="pipeline_hygiene_sweep",
                )
            except Exception:
                pass

        kv_set(_SWEEP_COOLDOWN_KEY, now.isoformat())
    except Exception as exc:
        log.error("Pipeline hygiene sweep failed: %s", exc, exc_info=True)

    return archived


def _testing_candidates() -> list[dict]:
    """Load only research rows. The existing workflow and ownership checks still apply."""
    from forven.util import TESTING_STAGES, requested_stage

    # Include blank stages for the legacy status fallback, then verify the
    # raw value before normalization can map an unknown label to quick_screen.
    stages = ("", *TESTING_STAGES)
    with get_db() as conn:
        rows = conn.execute(
            f"""SELECT s.* FROM strategies s
                WHERE LOWER(TRIM(COALESCE(s.stage, ''))) IN ({",".join("?" for _ in stages)})
                  AND LOWER(TRIM(COALESCE(s.owner, ''))) <> 'system'
                ORDER BY s.updated_at DESC""",
            stages,
        )
        candidates = []
        for row in rows:
            candidate = dict(row)
            stage = requested_stage(candidate.get("stage") or candidate.get("status"))
            if stage in {"quick_screen", "gauntlet"} and _is_pipeline_candidate_strategy(candidate):
                candidate["stage"] = stage
                candidates.append(candidate)
        return candidates


def _run_testing_step_impl(code_first: bool = True) -> dict:
    """Run quick_screen + gauntlet checks and route winners through the gauntlet.

    When pipeline_drain_mode is enabled (default), gauntlet strategies are
    driven through all readiness steps in a single call instead of advancing
    one step per scheduler tick.  A time budget (pipeline_drain_max_seconds,
    default 300s) prevents any single cycle from running indefinitely.
    """
    # Run hygiene sweep before processing to clear dead weight
    try:
        sweep_result = _sweep_pipeline_hygiene()
        if sweep_result.get("gauntlet") or sweep_result.get("quick_screen"):
            log.info("Pipeline sweep freed capacity: %s", sweep_result)
    except Exception as exc:
        log.warning("Pipeline hygiene sweep error: %s", exc)

    candidates = _testing_candidates()
    throughput_plan = _resolve_pipeline_execution_plan(len(candidates))
    drain = bool(throughput_plan.get("drain"))
    drain_max = int(throughput_plan.get("drain_max_seconds") or _pipeline_drain_max_seconds())
    max_assignments = int(throughput_plan.get("max_assignments") or _pipeline_assignments_per_cycle())
    cycle_deadline = time.monotonic() + drain_max
    log.info(
        "Evolution: running testing step (adaptive=%s, target_clear_hours=%s, max_assignments=%s, drain=%s, budget=%ds)",
        bool(throughput_plan.get("adaptive")),
        int(throughput_plan.get("target_clear_hours") or 0),
        max_assignments,
        drain,
        drain_max,
    )

    outcome: dict[str, object] = {
        "assigned": False,
        "assigned_count": 0,
        "validated": False,
        "validated_count": 0,
        "promoted": False,
        "promoted_count": 0,
        "archived": False,
        "archived_count": 0,
        "strategy_id": None,
        "task_id": None,
        "strategy_ids": [],
        "task_ids": [],
        "validation_results": [],
        "promoted_ids": [],
        "archived_ids": [],
        "gate_results": [],
        "candidate_count": len(candidates),
        "reason": "",
    }

    if not candidates:
        log.info("Evolution: no strategies ready for quick_screen/gauntlet")
        outcome["reason"] = "no_testing_candidates"
        return outcome

    # Registration precedes the bounded Gauntlet backfill. During that gap an
    # undated test could select a market or parameters on the confirmation bars.
    # One creation task may register several strategies, all linked by display ID.
    origin_ids = {s["origin_task_id"] for s in candidates if s.get("origin_task_id")}
    autonomous_origins: set[str] = set()
    if origin_ids:
        from forven.strategy_creation import AUTONOMOUS_ORIGIN, CREATION_TASK_TYPE

        with get_db() as conn:
            autonomous_origins = {row[0] for row in conn.execute(
                """SELECT display_id FROM agent_tasks
                   WHERE type=? AND display_id IN (SELECT value FROM json_each(?))
                     AND CASE WHEN json_valid(input_data) THEN json_extract(input_data, '$.origin_mode')=? END""",
                (CREATION_TASK_TYPE, json.dumps(sorted(origin_ids)), AUTONOMOUS_ORIGIN),
            )}

    # Pick the first untested candidate
    for candidate in candidates:
        # Respect drain time budget across all strategies
        if drain and time.monotonic() > cycle_deadline:
            log.info("Evolution: drain budget expired, processed %d strategies this cycle",
                     int(outcome.get("assigned_count") or 0) + int(outcome.get("promoted_count") or 0))
            outcome["reason"] = outcome.get("reason") or "drain_budget_expired"
            break

        strat_id = candidate["id"]
        stage_name = _strategy_stage(candidate)

        # V3-workflow-managed strategies are OFF LIMITS here. The workflow runs the
        # full sweep-before-gate sequence (optimization -> confirmation -> re-validated
        # WFA/MC/jitter -> paper_promotion_gate) and performs its own stage
        # transitions; the fast-path/readiness promotion below judges whatever
        # PRE-optimization evidence happens to exist, and a premature promotion then
        # CANCELS the in-flight workflow via cancel_param_locked_workflows (S05427:
        # promoted to paper off a boundary WFA while param_jitter was mid-run, real
        # gauntlet never finished). Defer until the workflow reaches a terminal state.
        try:
            from forven.gauntlet.store import (
                get_latest_workflow_for_strategy,
                has_active_workflow_for_strategy,
            )

            if has_active_workflow_for_strategy(strat_id):
                deferred_ids = list(outcome.get("workflow_deferred_ids") or [])
                deferred_ids.append(strat_id)
                outcome["workflow_deferred_ids"] = deferred_ids
                log.debug("Evolution: %s deferred to active gauntlet workflow", strat_id)
                continue
            # A TERMINALLY failed/cancelled workflow is a VERDICT, not an absence.
            # The v3 workflow judged this strategy on the full sweep-before-gate
            # sequence and rejected it (or an operator cancelled it); the lean
            # fast-path/readiness gate below judges weaker evidence and used to
            # re-promote such strategies minutes later (S05925: workflow
            # failed_gate at 02:47 -> "Auto-promoted after gauntlet gate pass"
            # at 02:57 off the same artifacts). Once a workflow has reached a
            # terminal non-passed state, promotion ownership stays with the
            # workflow system: a fresh workflow run is the only path to paper.
            # The transactional fallback check also covers Quick Screen.
            if stage_name == "gauntlet":
                latest_workflow = get_latest_workflow_for_strategy(strat_id)
                workflow_status = str((latest_workflow or {}).get("status") or "").strip().lower()
                if workflow_status in {"failed_gate", "cancelled"}:
                    blocked_ids = list(outcome.get("workflow_failed_blocked_ids") or [])
                    blocked_ids.append(strat_id)
                    outcome["workflow_failed_blocked_ids"] = blocked_ids
                    log.debug(
                        "Evolution: %s blocked from fast-path promotion (latest workflow %s)",
                        strat_id, workflow_status,
                    )
                    continue
                if workflow_status == "passed":
                    # Compare UTC dates even on older profiles with a mix of
                    # SQLite and ISO strings. The writer checks the stay again.
                    completed_at = latest_workflow.get("completed_at") or latest_workflow.get("created_at")
                    with get_db() as conn:
                        current = conn.execute(
                            """SELECT julianday(?) >= julianday(COALESCE(NULLIF(stage_changed_at,''),'1970-01-01'))
                               FROM strategies WHERE id=?""", (completed_at, strat_id),
                        ).fetchone()
                    if not current or not current[0]:
                        outcome.setdefault("workflow_stale_blocked_ids", []).append(strat_id)
                        continue
        except Exception as exc:
            log.warning("Evolution: workflow-deferral check failed for %s: %s", strat_id, exc)
            outcome.setdefault("workflow_deferred_ids", []).append(strat_id)
            continue

        # Only Gauntlet may start or resume these tests, including after a pause.
        if candidate.get("origin_task_id") in autonomous_origins:
            deferred_ids = list(outcome.get("workflow_deferred_ids") or [])
            deferred_ids.append(strat_id)
            outcome["workflow_deferred_ids"] = deferred_ids
            continue

        strat_type = candidate.get("type", "")
        # Execution resolves a dropzone/imported row's runtime_type; the bare
        # type above stays the display identity (container name, prompts).
        from forven.api_core import resolve_execution_strategy_type

        exec_type = resolve_execution_strategy_type(candidate) or ""
        params = candidate.get("params", {})
        if isinstance(params, str):
            try:
                params = json.loads(params)
            except (json.JSONDecodeError, TypeError):
                params = {}
        raw_symbol = str(candidate.get("symbol") or "").strip().upper()
        if not raw_symbol or raw_symbol == "GENERIC":
            inferred_symbol = ""
            if isinstance(params, dict):
                inferred_symbol = str(
                    params.get("_asset")
                    or params.get("asset")
                    or params.get("symbol")
                    or ""
                ).strip().upper()
                if (not inferred_symbol or inferred_symbol == "GENERIC") and isinstance(params.get("assets"), list):
                    for item in params.get("assets"):
                        maybe_symbol = str(item or "").strip().upper()
                        if maybe_symbol and maybe_symbol != "GENERIC":
                            inferred_symbol = maybe_symbol
                            break
            symbol = inferred_symbol or "BTC/USDT"
        else:
            symbol = raw_symbol
        timeframe = _normalize_timeframe(
            str(candidate.get("timeframe") or (params.get("timeframe") if isinstance(params, dict) else "") or "1h").strip(),
            "1h",
        )

        # Fast path: if metrics already satisfy current gate, promote immediately.
        try:
            to_stage = "gauntlet" if stage_name == "quick_screen" else "paper"
            promoted, gate_reason = _attempt_stage_promotion(
                strat_id,
                from_stage=stage_name,
                to_stage=to_stage,
                reason=f"Auto-promoted after {stage_name} gate pass",
                record_failure_event=False,
            )
            gate_results = list(outcome.get("gate_results") or [])
            gate_results.append({"strategy_id": strat_id, "passed": promoted, "reason": gate_reason})
            outcome["gate_results"] = gate_results
            if getattr(gate_reason, "reason_code", "") in {
                "workflow_owns_transition", "operator_promotion_approval_required", "lifecycle_conflict", "approval_required",
            }:
                outcome.setdefault("workflow_deferred_ids", []).append(strat_id)
                continue
            if promoted:
                promoted_count = int(outcome.get("promoted_count") or 0) + 1
                promoted_ids = list(outcome.get("promoted_ids") or [])
                promoted_ids.append(strat_id)
                outcome.update(
                    {
                        "assigned": True,
                        "promoted": True,
                        "promoted_count": promoted_count,
                        "strategy_id": outcome.get("strategy_id") or strat_id,
                        "promoted_ids": promoted_ids,
                        "reason": "promoted_existing_metrics",
                    }
                )
                log_activity("info", "evolution", f"Testing step: auto-promoted {strat_id} to {to_stage}")
                if promoted_count >= max_assignments:
                    break
                continue
        except Exception as exc:
            log.warning("Evolution promotion check failed for %s: %s", strat_id, exc)
            outcome.setdefault("workflow_deferred_ids", []).append(strat_id)
            continue

        # ── Gauntlet pipeline orchestration ──────────────────────────
        # With drain mode, drive each strategy through ALL readiness steps
        # in one pass (up to the time budget).  Without drain, advance one
        # step and let the scheduler call us again later.
        if stage_name == "gauntlet":
            try:
                # Per-strategy deadline: min of 120s or remaining cycle budget.
                # This ensures one slow optimization doesn't starve the others.
                per_strategy_budget = 120  # seconds
                strategy_deadline = min(
                    time.monotonic() + per_strategy_budget,
                    cycle_deadline,
                )
                advance_result = _advance_gauntlet_readiness(
                    strategy_id=strat_id,
                    strategy_type=exec_type,
                    symbol=symbol,
                    timeframe=timeframe,
                    params=params,
                    drain=drain,
                    deadline=strategy_deadline,
                )
                advance_action = advance_result.get("action", "none")
                if advance_action == "ready":
                    # All readiness checks passed — try promotion again
                    promoted_now, gate_reason = _attempt_stage_promotion(
                        strat_id,
                        from_stage="gauntlet",
                        to_stage="paper",
                        reason="Auto-promoted after gauntlet readiness pipeline completed",
                    )
                    if promoted_now:
                        promoted_count = int(outcome.get("promoted_count") or 0) + 1
                        promoted_ids = list(outcome.get("promoted_ids") or [])
                        promoted_ids.append(strat_id)
                        outcome.update({
                            "assigned": True,
                            "promoted": True,
                            "promoted_count": promoted_count,
                            "strategy_id": outcome.get("strategy_id") or strat_id,
                            "promoted_ids": promoted_ids,
                            "reason": "promoted_after_readiness_pipeline",
                        })
                        log_activity("info", "evolution", f"Testing step: promoted {strat_id} after readiness pipeline")
                elif not advance_result.get("error"):
                    log_activity(
                        "info", "evolution",
                        f"Gauntlet pipeline: {strat_id} advanced step={advance_action} — {advance_result.get('detail', '')}",
                    )
                    outcome.update({
                        "assigned": True,
                        "assigned_count": int(outcome.get("assigned_count") or 0) + 1,
                        "strategy_id": outcome.get("strategy_id") or strat_id,
                        "reason": f"gauntlet_readiness_{advance_action}",
                    })
                else:
                    log.warning(
                        "Gauntlet readiness step failed for %s: %s",
                        strat_id, advance_result.get("detail"),
                    )
                completed_work = int(outcome.get("assigned_count") or 0) + int(outcome.get("promoted_count") or 0)
                if completed_work >= max_assignments:
                    break
                continue
            except Exception as exc:
                log.warning("Gauntlet readiness orchestration failed for %s: %s", strat_id, exc)
                # Fall through to existing code-first / agent-assignment path

        if code_first:
            try:
                validation_matrix = _run_backtest_validation_matrix_sync(
                    strategy_id=strat_id,
                    strategy_type=exec_type,
                    symbol=symbol,
                    timeframe=timeframe,
                    params=params,
                )
                best_validation = validation_matrix.get("best") if isinstance(validation_matrix, dict) else None
                if not isinstance(best_validation, dict):
                    contexts = (
                        validation_matrix.get("contexts")
                        if isinstance(validation_matrix, dict)
                        else []
                    )
                    failures = [c for c in contexts if isinstance(c, dict) and c.get("error")]
                    first_failure = failures[0]["error"] if failures else "no_valid_validation_contexts"
                    raise RuntimeError(str(first_failure))

                selected_symbol = str(best_validation.get("symbol") or symbol).strip().upper() or symbol
                # SYMBOL-DUP-2: write-back bypasses the mint normaliser — repair
                # a bare/dashed context symbol so a spelling split cannot
                # re-enter the registry here (strict: unrepairable stays as-is).
                selected_symbol = normalize_strategy_symbol_strict(selected_symbol) or selected_symbol
                selected_timeframe = _normalize_timeframe(str(best_validation.get("timeframe") or timeframe).strip(), timeframe)
                metrics = best_validation.get("metrics") if isinstance(best_validation.get("metrics"), dict) else {}
                context_fitness = _to_float(best_validation.get("fitness"), 0.0)
                publication = _publish_matrix_metrics(
                    candidate, run_id=best_validation["run_id"], symbol=selected_symbol, timeframe=selected_timeframe,
                    metrics=metrics, fitness=context_fitness,
                )
                if publication is None:
                    superseded = list(outcome.get("validation_superseded_ids") or [])
                    superseded.append(strat_id)
                    outcome["validation_superseded_ids"] = superseded
                    outcome["reason"] = outcome.get("reason") or "validation_superseded"
                    continue

                observed, cleanup_review = publication
                promoted_now = False
                gate_reason = "No gate evaluation recorded"
                try:
                    to_stage = "gauntlet" if stage_name == "quick_screen" else "paper"
                    promoted_now, gate_reason = _attempt_stage_promotion(
                        strat_id,
                        from_stage=stage_name,
                        to_stage=to_stage,
                        reason=f"Auto-promoted after {stage_name} validation",
                    )
                except Exception as exc:
                    gate_reason = GateRejection(f"Promotion error: {exc}", reason_code="verification_failure")
                    log.warning("Evolution post-validation promotion failed for %s: %s", strat_id, exc)

                gate_results = list(outcome.get("gate_results") or [])
                gate_results.append({"strategy_id": strat_id, "passed": promoted_now, "reason": gate_reason})

                validated_count = int(outcome.get("validated_count") or 0) + 1
                strategy_ids = list(outcome.get("strategy_ids") or [])
                strategy_ids.append(strat_id)
                validation_results = list(outcome.get("validation_results") or [])
                validation_results.append(
                    {
                        "strategy_id": strat_id,
                        "strategy_type": strat_type,
                        "symbol": selected_symbol,
                        "timeframe": selected_timeframe,
                        "fitness": context_fitness,
                        "metrics": observed,
                        "verdict_status": None,
                        "contexts": validation_matrix.get("contexts") if isinstance(validation_matrix, dict) else [],
                    }
                )
                outcome.update(
                    {
                        "assigned": True,
                        "validated": True,
                        "assigned_count": validated_count,
                        "validated_count": validated_count,
                        "strategy_id": outcome.get("strategy_id") or strat_id,
                        "strategy_ids": strategy_ids,
                        "validation_results": validation_results,
                        "gate_results": gate_results,
                        "reason": "validated_code_first",
                    }
                )
                if promoted_now:
                    promoted_count = int(outcome.get("promoted_count") or 0) + 1
                    promoted_ids = list(outcome.get("promoted_ids") or [])
                    promoted_ids.append(strat_id)
                    outcome.update(
                        {
                            "promoted": True,
                            "promoted_count": promoted_count,
                            "promoted_ids": promoted_ids,
                            "reason": "validated_and_promoted",
                        }
                    )
                    log_activity("info", "evolution", f"Testing step: validated and promoted {strat_id}")
                elif (stage_name in {"quick_screen", "gauntlet"}
                      and not str(gate_reason).lower().startswith("no ")
                      and not _is_pending_evidence_gate_reason(gate_reason)):
                    if (
                        stage_name == "quick_screen"
                        and _is_terminal_quick_screen_gate_failure(gate_reason)
                    ):
                        try:
                            if _archive_terminal_quick_screen_gate_failure(
                                strat_id, gate_reason, cleanup_review=cleanup_review,
                            ):
                                archived_count = int(outcome.get("archived_count") or 0) + 1
                                archived_ids = list(outcome.get("archived_ids") or [])
                                archived_ids.append(strat_id)
                                outcome.update(
                                    {
                                        "archived": True,
                                        "archived_count": archived_count,
                                        "archived_ids": archived_ids,
                                        "reason": "terminal_quick_screen_gate_archived",
                                    }
                                )
                                log_activity(
                                    "info",
                                    "evolution",
                                    f"Testing step: archived terminal quick-screen reject {strat_id}",
                                )
                        except Exception as exc:
                            log.warning("Failed to archive terminal quick-screen reject %s: %s", strat_id, exc)
                    else:
                        # Archive after configurable gate-failure attempts.
                        # Gauntlet gets a lower threshold (2) since retries rarely help.
                        try:
                            base_attempts = _pipeline_gate_failure_archive_attempts()
                            archive_attempts = min(2, base_attempts) if stage_name == "gauntlet" else base_attempts
                            _attempt_count = _merit_attempts(strat_id, archive_attempts)
                            if _attempt_count >= archive_attempts:
                                transition_stage(
                                    strat_id,
                                    "archived",
                                    reason=f"Auto-archived after {_attempt_count} gate failures (threshold: {archive_attempts}): {gate_reason}",
                                    actor="system",
                                    evidence={"cleanup_review": cleanup_review},
                                )
                            else:
                                log.info(
                                    "Gate attempt %d/%d failed for %s: %s — keeping in %s",
                                    _attempt_count,
                                    archive_attempts,
                                    strat_id,
                                    gate_reason,
                                    stage_name,
                                )
                        except Exception as exc:
                            log.warning("Failed to evaluate gate attempts for %s: %s", strat_id, exc)
                log_activity("info", "evolution", f"Testing step: code-first validated {strat_id}")
                if validated_count >= max_assignments:
                    break
                continue
            except Exception as exc:
                log.warning("Code-first testing failed for %s (%s), falling back to agent assignment", strat_id, exc)

        # Load actual pipeline thresholds so the agent respects user settings
        from forven.policy import load_pipeline_config
        pipeline_cfg = load_pipeline_config()
        quick_screen = pipeline_cfg.get("quick_screen", {})
        gauntlet = pipeline_cfg.get("gauntlet", {})
        min_sharpe = quick_screen.get("min_sharpe", 1.0)
        max_dd_pct = quick_screen.get("max_drawdown_pct", 0.25) * 100
        min_return_pct = quick_screen.get("min_total_return_pct", 5.0)
        min_robustness = gauntlet.get("min_robustness_score", 70)
        candidate_symbols = _collect_validation_symbols(symbol, params=params)
        candidate_timeframes = _collect_validation_timeframes(primary_timeframe=timeframe)

        prompt = (
            f"TESTING CYCLE — Rigorously validate strategy {strat_id} ({strat_type} on {symbol}).\n\n"
            f"Parameters: {json.dumps(params)}\n\n"
            "Tasks:\n"
            "1. MANDATORY: Run 1-year baseline backtests across context grid.\n"
            f"   Symbols: {candidate_symbols}\n"
            f"   Timeframes: {candidate_timeframes}\n"
            f"   Use run_backtest with strategy_type={strat_type} and pick the best symbol/timeframe context by robustness + fitness.\n"
            f"2. If baseline Sharpe > 0.5, you MUST run Walk-Forward Analysis (WFA) via the `optimize_strategy` tool.\n"
            "3. If WFA passes without severe degradation, you MUST run the full robustness gauntlet and persist the actual artifacts for walk_forward, monte_carlo, param_jitter, cost_stress, and regime_split. Do not treat synthetic verdict summaries as promotion evidence.\n"
            "4. Summarize: PASS (promote to paper) or FAIL (archive).\n\n"
            f"Quick Screen floor: Return >= {min_return_pct}%, Sharpe >= {min_sharpe}, MaxDD <= {max_dd_pct}%.\n"
            f"Gauntlet floor: Composite robustness >= {min_robustness}/100 plus persisted robustness artifacts for every required test."
        )

        task_id = assign_task(
            agent_id="simulation-agent",
            task_type="backtest",
            title=f"WFA: Validate {strat_id}",
            description=prompt,
            input_data={
                "strategy_id": strat_id,
                "strategy": strat_id,
                "strategy_type": strat_type,
                "symbol": symbol,
                "timeframe": timeframe,
                "candidate_symbols": candidate_symbols,
                "candidate_timeframes": candidate_timeframes,
            },
            strategy_id=strat_id,
        )

        confirmed_assignment = False
        assigned_task_id = None
        try:
            assigned_task_id = int(task_id)
        except Exception:
            assigned_task_id = None

        if assigned_task_id is not None:
            with get_db() as conn:
                task_row = conn.execute(
                    "SELECT status FROM agent_tasks WHERE id = ? AND strategy_id = ? "
                    "AND type = 'backtest' AND agent_id = 'simulation-agent'",
                    (assigned_task_id, strat_id),
                ).fetchone()
            status = str(task_row["status"] or "").strip().lower() if task_row else ""
            confirmed_assignment = status in {"pending", "running", "blocked"}

        if not confirmed_assignment:
            log.warning("Evolution testing assignment skipped for %s: assignment not confirmed", strat_id)
            outcome["reason"] = "assignment_not_confirmed"
            continue

        assigned_count = int(outcome.get("assigned_count") or 0) + 1
        strategy_ids = list(outcome.get("strategy_ids") or [])
        task_ids = list(outcome.get("task_ids") or [])
        strategy_ids.append(strat_id)
        task_ids.append(assigned_task_id)

        outcome.update(
            {
                "assigned": True,
                "assigned_count": assigned_count,
                "strategy_id": outcome.get("strategy_id") or strat_id,
                "task_id": outcome.get("task_id") or assigned_task_id,
                "strategy_ids": strategy_ids,
                "task_ids": task_ids,
                "reason": "assigned",
            }
        )
        log_activity("info", "evolution", f"Testing step: assigned {strat_id} to simulation-agent (task={assigned_task_id})")
        if assigned_count >= max_assignments:
            break

    if not outcome.get("assigned"):
        if not outcome.get("reason"):
            outcome["reason"] = "no_assignment_made"
        log.info("Evolution: testing step completed without assignment (%s)", outcome["reason"])

    # --- STALE CLEANUP RULES ---
    _run_stale_cleanup()

    # --- SUSTAINED GAUNTLET OVERFLOW ALERT ---
    _check_gauntlet_overflow_alert()

    return outcome


def triage_candidates(*, days: int | None = None) -> list[dict]:
    """Shared CLI and scheduler inventory. With no age, check missing implementations."""
    from forven.strategies.params import is_known_runtime_type

    if days is not None and days < 1:
        raise ValueError("A stale screen needs at least one full day without activity")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat() if days is not None else None
    where = ("s.stage='quick_screen' AND julianday(s.stage_changed_at)<julianday(?)"
             if cutoff else "s.stage IN ('quick_screen','gauntlet')")
    output = []
    with get_db() as conn:
        rows = conn.execute(
            f"""SELECT {REVIEW_COLUMNS},s.name FROM strategies s WHERE {where}
                ORDER BY s.stage_changed_at,s.id""", (cutoff,) if cutoff else (),
        ).fetchall()
        for row in rows:
            runtime = str(row["runtime_type"] or row["type"] or "").strip()
            if not cutoff:
                if not runtime or is_known_runtime_type(runtime):
                    continue
                issue = _runtime_unloadable_reason(row["type"], row["runtime_type"])
                if not issue or issue.startswith("runtime resolution error"):
                    continue
            token = review(row, idle_since=cutoff)
            if not still_unclaimed(conn, row, token):
                continue
            output.append({
                "id": row["id"], "type": runtime, "stage": row["stage"], "name": row["name"],
                "stage_changed_at": row["stage_changed_at"], "review": token,
                "code": "inactive_screen" if cutoff else "broken_code",
                "detail": (f"No quick-screen activity for {days} days" if cutoff else
                           f"orphan runtime type '{runtime}': no registered class and not a known param family"),
            })
    return output


def apply_triage(candidate: dict, *, actor: str) -> bool:
    """A candidate can leave the queue during the scan. Count only committed archives."""
    result = archive_untestable(
        candidate["id"], code=candidate["code"], detail=candidate["detail"],
        actor=actor, cleanup_review=candidate["review"],
    )
    return result.get("to") == "archived" and not result.get("reason_code")


def _run_stale_cleanup() -> None:
    """Clean up idle orphans only. A quiet event log can hide an active workflow."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
    with get_db() as conn:
        rows = conn.execute(
            f"""SELECT {REVIEW_COLUMNS} FROM strategies s
                WHERE s.stage='gauntlet' AND julianday(s.stage_changed_at)<julianday(?)
                  AND NOT EXISTS (SELECT 1 FROM backtest_results br
                       LEFT JOIN backtest_result_trash trash ON trash.result_id=br.result_id
                       WHERE br.strategy_id=s.id AND trash.result_id IS NULL AND br.deleted_at IS NULL)""",
            (cutoff,),
        ).fetchall()
    for row in rows:
        try:
            transition_stage(
                strategy_id=row["id"], target_stage="quick_screen",
                reason="Stale gauntlet: no canonical backtest after 48h", actor="system",
                evidence={"cleanup_review": review(row, no_history=True)},
            )
        except Exception as exc:
            log.warning("Stale cleanup failed for %s: %s", row["id"], exc)

    for candidate in triage_candidates(days=7):
        try:
            apply_triage(candidate, actor="pipeline_sweep")
        except Exception as exc:
            log.warning("Stale cleanup failed for %s: %s", candidate["id"], exc)


def _check_gauntlet_overflow_alert():
    """Sustained gauntlet overflow alert: warn if gauntlet > 45 for 7+ consecutive days."""
    from forven.lab_features import GAUNTLET_MAX

    with get_db() as conn:
        count_row = conn.execute(
            "SELECT COUNT(*) AS c FROM strategies WHERE LOWER(TRIM(stage)) = 'gauntlet'"
        ).fetchone()
    gauntlet_count = int(count_row["c"]) if count_row else 0
    alert_threshold = int(GAUNTLET_MAX * 0.9)  # 45

    alert_key = "forven:alert:gauntlet_overflow_start"
    if gauntlet_count > alert_threshold:
        start = kv_get(alert_key)
        if not start:
            kv_set(alert_key, datetime.now(timezone.utc).isoformat())
        else:
            try:
                start_dt = datetime.fromisoformat(start)
                if (datetime.now(timezone.utc) - start_dt).days >= 7:
                    log_activity(
                        "warning", "pipeline",
                        f"Sustained gauntlet overflow: {gauntlet_count} containers for 7+ days. "
                        "Consider reviewing brain quality filters.",
                    )
                    # Reset to avoid spam — fires once per episode
                    kv_set(alert_key, datetime.now(timezone.utc).isoformat())
            except Exception:
                pass
    else:
        # Clear alert when under threshold
        if kv_get(alert_key):
            kv_set(alert_key, None)


def check_paper_graduation() -> dict[str, int]:
    """Legacy schedule. Summarize the current probation review without retuning paper.

    The probation watchdog owns admission checks, held-back submissions, and
    alerts. An independent optimization would invalidate the forward sample.
    """
    from forven.probation import current_ready_entries

    reviewed = current_ready_entries()
    ready = sum(row.get("eligible") is True for row in reviewed)
    log.info("Evolution: %d of %d current paper reviews are ready for probation", ready, len(reviewed))
    return {"reviewed": len(reviewed), "ready": ready}


def run_weekly_review():
    """Step 4/5: Weekly review — retire underperformers, reward top performers, assign post-mortems.

    Actions:
    - Retire bottom 20% of deployed strategies (fitness < threshold)
    - Assign post-mortem analysis for retired strategies
    - Log top performers in evolution journal
    """
    log.info("Evolution: running weekly review")

    strategies = get_strategies()
    deployed = [s for s in strategies if _strategy_stage(s) == "live_graduated"]

    if not deployed:
        log.info("Evolution: no deployed strategies to review")
        return {"retired": [], "top_performers": [], "total_deployed": 0}

    from forven.policy import load_pipeline_config
    config = load_pipeline_config()
    retire_cfg = config.get("retirement", {})
    max_fitness = retire_cfg.get("max_fitness", 40)
    max_dd_limit = retire_cfg.get("max_drawdown_pct", 0.15)
    review_window_hours = 7 * 24

    # Score deployed strategies from recent live execution only.
    scored = []
    for s in deployed:
        metrics = _load_recent_execution_metrics(
            s["id"],
            execution_pattern="live%",
            lookback_hours=review_window_hours,
        )
        if not metrics:
            continue
        fitness = score_strategy(metrics)
        scored.append({"strategy": s, "fitness": fitness, "metrics": metrics})

    scored.sort(key=lambda x: x["fitness"])

    # Retire bottom 20% (minimum 1 if fitness < max_fitness)
    n_retire = len(scored) // 5
    if scored and n_retire == 0 and scored[0]["fitness"] < max_fitness:
        n_retire = 1
    retired = []
    for entry in scored[:n_retire]:
        s = entry["strategy"]
        if entry["fitness"] < max_fitness:
            transition = transition_stage(s["id"], "archived", reason="Weekly review: low fitness", actor="system")
            if str(transition.get("to") or "").strip().lower() == "archived":
                retired.append(s["id"])

    # Also retire any with excessive drawdown
    for entry in scored:
        s = entry["strategy"]
        dd = float(entry["metrics"].get("max_drawdown_pct", 0))
        if dd > max_dd_limit and s["id"] not in retired:
            transition = transition_stage(
                s["id"],
                "archived",
                reason="Weekly review: excessive drawdown",
                actor="system",
            )
            if str(transition.get("to") or "").strip().lower() == "archived":
                retired.append(s["id"])

    # Assign post-mortem for retired strategies
    if retired:
        try:
            assign_task(
                agent_id="quant-researcher",
                task_type="post_mortem",
                title=f"Post-Mortem: {', '.join(retired)}",
                description=(
                    f"WEEKLY REVIEW — Post-mortem analysis for retired strategies: {', '.join(retired)}\n\n"
                    "For each retired strategy:\n"
                    "1. Use forven_get_results to review its backtest history\n"
                    "2. Identify why it failed (regime change? parameter drift? fundamental flaw?)\n"
                    "3. Extract lessons learned\n"
                    "4. write_file the post-mortem under post_mortems/ in the workspace\n"
                    "5. Append key insights to LESSONS.md\n\n"
                    "These lessons should inform future ideation cycles."
                ),
                strategy_id=retired[0],
            )
        except Exception as exc:
            log.warning("Could not queue weekly review post-mortem task(s): %s", exc)
        log_activity("info", "evolution", f"Weekly review: retired {', '.join(retired)}, assigned post-mortem")

    # Log top performers
    top_performers = scored[-3:] if len(scored) >= 3 else scored
    top_performers.reverse()
    top_summary = ", ".join(
        f"{e['strategy']['id']}(fitness={e['fitness']:.0f})" for e in top_performers
    )
    log.info("Evolution: top performers: %s", top_summary)
    log_activity("info", "evolution", f"Weekly review: top performers: {top_summary}")

    return {
        "retired": retired,
        "top_performers": [e["strategy"]["id"] for e in top_performers],
        "total_deployed": len(deployed),
    }


def get_evolution_status() -> dict:
    """Get a summary of the evolution pipeline status."""
    strategies = get_strategies()

    by_status = {}
    for s in strategies:
        status = _strategy_stage(s)
        by_status.setdefault(status, []).append(s["id"])

    return {
        "quick_screen": len(by_status.get("quick_screen", [])),
        "gauntlet": len(by_status.get("gauntlet", [])),
        "paper": len(by_status.get("paper", [])),
        "live_graduated": len(by_status.get("live_graduated", [])),
        "archived": len(by_status.get("archived", [])),
        "rejected": len(by_status.get("rejected", [])),
        "total": len(strategies),
        "strategies_by_status": by_status,
    }


# --- Paper pool: retire, then admit (2026-10 gate plan) ----------------------------
# The rules and the queue live in the leaf forven.paper_pool; admission into paper
# runs inside the gauntlet->paper gate (policy.paper_admission_reason). This is the
# scheduled side: forward retirement and filling free slots from the queue.


def _backtest_trade_gap_days(
    raw_metrics: object, *, start_date: object = None, end_date: object = None,
) -> float | None:
    """Average days between trades in a strategy's stored backtest, or None."""
    from forven import paper_pool, quick_screen_rule

    try:
        metrics = json.loads(raw_metrics) if isinstance(raw_metrics, str) else raw_metrics
    except (TypeError, ValueError):
        return None
    if not isinstance(metrics, dict):
        return None
    # Some confirmation rows keep the window in dedicated columns, others
    # only report elapsed months. Never borrow duration from a different run.
    span = quick_screen_rule.window_span_days(metrics) or quick_screen_rule.window_span_days(
        {"start_date": start_date, "end_date": end_date}
    )
    if not span:
        from forven.policy import _backtest_pace

        pace, _ = _backtest_pace(metrics)
        return 30.44 / pace if pace and pace > 0 else None
    return paper_pool.expected_trade_gap_days(quick_screen_rule.whole_window_trades(metrics), span)


def paper_retire_sweep(config: dict | None = None, *, dry_run: bool = False) -> list[dict]:
    """Archive paper strategies whose forward record retires them. Returns what it did."""
    from forven import live_evidence, paper_pool, paper_revalidation
    from forven.brain import _APPROVED_PROMOTION_INFLIGHT_MINUTES
    from forven.policy import _normalize_pipeline_config, evaluate_live_evidence, live_pool_size, paper_forward_record

    with get_db() as conn:
        stored, rules = paper_pool.retirement_settings(conn)
    config = config if config is not None else _normalize_pipeline_config(stored)
    knobs = paper_pool.settings(config)
    if not knobs["retire_enabled"]:
        return []
    live_knobs = live_evidence.settings(config)
    pool_size = None  # One cohort for the whole sweep, including strategies retired during this pass.
    holdout_cfg = None
    if knobs.get("retire_on_holdout_fail"):
        from forven.robustness.engine import holdout_settings

        holdout_cfg = holdout_settings()
    now = datetime.now(timezone.utc)
    approved_since = now - timedelta(minutes=_APPROVED_PROMOTION_INFLIGHT_MINUTES)
    out: list[dict] = []
    with get_db() as conn:
        for row in paper_pool.paper_rows(conn):
            strategy_id = str(row["id"])
            since = str(row["stage_changed_at"] or "").strip() or str(row["created_at"] or "").strip() or None
            try:
                # Reuse a reader without caching values or holding a transaction.
                # Leave the scope before asking the lifecycle writer to commit.
                with kv_read_scope(connection=conn):
                    version = paper_pool.retirement_version(conn, row, rules, approved_since=approved_since)
                    if not version:
                        continue
                    has_open, last_at = paper_pool.trade_activity(conn, strategy_id, since)
                    record = paper_forward_record(strategy_id, since)
                    # Off-profile exposure still counts for loss and drawdown controls.
                    pnls = record.observed
                    started = paper_pool.parse_ts(row["stage_changed_at"])
                    days_idle = expected_gap = resumed = None
                    if started and not has_open and knobs["retire_idle_days"]:
                        reference = max(paper_pool.parse_ts(last_at) or started, started)
                        elapsed = (now - reference).total_seconds() / 86400.0
                        if elapsed >= knobs["retire_idle_days"] and not paper_pool.idle_scan_held(conn, strategy_id, since):
                            report = record.confirmation
                            if record.error:
                                # An engine recheck lets the paper scanner run
                                # again, but cannot supply probation evidence.
                                replay = paper_revalidation.replay_activity(conn, strategy_id)
                                if replay and paper_pool.replay_scan_quiet(conn, row, replay[0], now):
                                    resumed, expected_gap = replay
                                    days_idle = (now - max(reference, resumed)).total_seconds() / 86400.0
                            elif report is not None:
                                days_idle = elapsed
                                expected_gap = _backtest_trade_gap_days(
                                    report["metrics_json"], start_date=report["start_date"], end_date=report["end_date"],
                                )
                            else:
                                days_idle = elapsed
                                expected_gap = _backtest_trade_gap_days(row["metrics"])
                    seq_state, seq_reason, legacy_report = None, "", None
                    if knobs["retire_on_sequential_fail"] and len(record.matched) >= live_knobs["live_min_forward_trades"]:
                        if pool_size is None:
                            pool_size = live_pool_size(live_knobs["live_pool_lookback_days"], now=now)
                        if not dry_run and record.confirmation is None:
                            legacy_report = paper_pool.retirement_reference(conn, strategy_id)
                        evidence = evaluate_live_evidence(strategy_id, config, forward=record, pool_size=pool_size)
                        # A provisional comparison during warm-up is not a
                        # failure. Independent loss and drawdown stops still run.
                        seq_state = evidence.get("state")
                        seq_reason = str(evidence.get("reason") or "")
                    verdict = paper_pool.retirement_reason(
                        pnls,
                        knobs=knobs,
                        days_idle=days_idle,
                        has_open_trade=has_open,
                        sequential_state=seq_state,
                        sequential_reason=seq_reason,
                        expected_gap_days=expected_gap,
                    )
                    if verdict and not record.retirement_exposure_current(strategy_id, since):
                        # Keep the loss controls active. Unreconciled exposure
                        # cannot supply a merit verdict or erase a separate
                        # measured failure of the original held-back test.
                        verdict = None
                    held_back = None
                    robustness_ver = None
                    if verdict is None:
                        if not dry_run and knobs.get("retire_on_holdout_fail"):
                            held_back = paper_pool.retirement_holdout_version(conn, strategy_id)
                        if not dry_run and knobs.get("retire_on_robustness_fail"):
                            robustness_ver = paper_pool.retirement_robustness_version(conn, strategy_id)
                        verdict = _paper_verdict_beyond_forward(
                            strategy_id, record, knobs, config, since=since, holdout_cfg=holdout_cfg
                        )
                    deferred = verdict and has_open and paper_pool.retirement_position_held(conn, strategy_id, verdict[0])
            except Exception as exc:  # noqa: BLE001 — one unreadable strategy never stops the sweep
                log.warning("Paper retirement check failed for %s: %s", strategy_id, exc)
                continue
            if verdict is None:
                continue
            code, detail = verdict
            entry = {"strategy_id": strategy_id, "code": code, "detail": detail, "trades": len(pnls)}
            if deferred:
                entry["deferred_reason"] = "open_position"
                if not dry_run:
                    entry["result"] = "blocked: waiting for open exposure to clear"
            elif not dry_run:
                review = {"version": version}
                if code == "holdout_fail":
                    review["holdout"] = held_back
                elif code == "robustness_fail":
                    review["robustness"] = robustness_ver
                elif code == "idle" and resumed is not None:
                    review["resumed"] = resumed.isoformat()
                elif code in {"idle", "edge_below_costs", "sequential_fail"} and record.confirmation is not None:
                    review["result_id"] = record.confirmation["result_id"]
                    review["reference"] = paper_pool.retirement_reference(conn, strategy_id, measured=record.confirmation)
                elif code == "sequential_fail":
                    review["reference"] = legacy_report
                entry["result"] = _retire_paper_strategy(strategy_id, code, detail, review=review)
            out.append(entry)
    return out


def _paper_verdict_beyond_forward(
    strategy_id: str,
    record: PaperForwardRecord,
    knobs: dict,
    config: dict,
    *,
    since: str | None,
    holdout_cfg: dict | None = None,
) -> tuple[str, str] | None:
    """Retirements that need more than the forward P&L: a failed held-back test,
    or an edge that covers costs neither in the backtest nor in real paper fills.

    Both are checks the strategy must pass before live and cannot pass again with
    its current parameters, so keeping it in paper only asks the operator about it.
    """
    if knobs.get("retire_on_holdout_fail"):
        from forven.robustness.engine import holdout_state

        try:
            state = holdout_state(strategy_id, holdout_cfg, check_budget=False)
        except TypeError:
            # Compatibility with test monkeypatches that stub holdout_state(sid, settings=None).
            state = holdout_state(strategy_id, holdout_cfg)
        if state.get("state") == "fail":
            reasons = "; ".join(str(r) for r in state.get("reasons") or []) or "no edge on the held-back period"
            return "holdout_fail", f"held-back test failed: {reasons}"
    if knobs.get("retire_on_robustness_fail"):
        from forven import probation, probation_rules

        required = probation_rules.required_robustness_tests(probation_rules.settings(config))
        if required:
            verdicts = probation.robustness_verdicts(strategy_id, [t for t, _ in required], cfg=config)
            failed = [
                f"{label} ({verdicts[t]['detail']})" if verdicts.get(t, {}).get("detail") else label
                for t, label in required
                if verdicts.get(t, {}).get("status") == "fail"
            ]
            if failed:
                return "robustness_fail", f"required live robustness failed: {'; '.join(failed)}"
    min_edge_trades = int(knobs.get("retire_edge_min_trades") or 0)
    if min_edge_trades:
        from forven import probation, probation_rules

        want = float(probation_rules.settings(config)["min_cost_coverage"])
        edge = record.retirement_edge(strategy_id, min_edge_trades)
        if (edge and edge["backtest_coverage"] < want and edge["coverage"] < want
                and record.retirement_exposure_current(strategy_id, since)):
            return "edge_below_costs", (
                f"edge under {want:g}x the round-trip cost in the backtest "
                f"({probation._floor_tenth(edge['backtest_coverage']):.1f}x) and in "
                f"{edge['trades']} paper trades on {edge['coin']} ({probation._floor_tenth(edge['coverage']):.1f}x)"
            )
    return None


def _retire_paper_strategy(strategy_id: str, code: str, detail: str, *, review: dict) -> str:
    from forven.paper_pool import RETIREMENT_ACTOR
    from forven.util import untestable_status_reason

    idle = code == "idle"
    try:
        result = transition_stage(
            strategy_id,
            "archived",
            reason=f"Retired from paper ({code}): {detail}",
            actor=RETIREMENT_ACTOR,
            force=True,
            evidence={
                "merit": not idle,
                "expected_stage": "paper",
                "retirement_review": review,
                "reason_code": f"paper_retired:{code}",
                "status_reason": (untestable_status_reason("paper_idle", detail) if idle
                                  else f"paper_retired:{code}: {detail}"),
            },
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Paper retirement of %s failed: %s", strategy_id, exc)
        return f"error: {exc}"
    to_stage = str((result or {}).get("to") or "")
    if to_stage != "archived" or (result or {}).get("blocked_reason"):
        return f"blocked: {(result or {}).get('blocked_reason') or to_stage}"
    if result.get("reason_code") == "concurrent_idempotent":
        return "blocked: already archived by another transition"
    log.info("Paper retirement: %s archived (%s) — %s", strategy_id, code, detail)
    return to_stage


def paper_admit_from_queue(config: dict | None = None) -> list[dict]:
    """Offer free paper slots to waiting strategies, best evidence first."""
    from forven import paper_pool
    from forven.policy import _paper_pool_family, load_pipeline_config

    config = config if config is not None else load_pipeline_config()
    knobs = paper_pool.settings(config)
    with get_db() as conn:
        paper_pool.prune_queue(conn)
        free, waiting = paper_pool.queue_offers(conn, knobs, _paper_pool_family)
    out: list[dict] = []
    for entry in waiting:
        if free <= 0:
            break
        strategy_id = entry["strategy_id"]
        try:
            # The full door runs again: evidence may have gone stale while waiting.
            result = transition_stage(
                strategy_id,
                "paper",
                reason="Paper slot free: admitted from the evidence-ranked queue",
                actor=paper_pool.ADMISSION_ACTOR,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("Paper queue admission of %s failed: %s", strategy_id, exc)
            continue
        admitted = str((result or {}).get("to") or "") in {"paper", "paper_trading"}
        out.append({"strategy_id": strategy_id, "admitted": admitted, "detail": (result or {}).get("blocked_reason")})
        if admitted or (result or {}).get("approval_id"):
            free -= 1
        elif result and result.get("gate_reason_code") != "paper_queue_full" and result.get("blocked_reason"):
            # Recheck on the next sweep. A stale or otherwise ineligible
            # candidate must not strand a free slot ahead of valid evidence.
            with get_db() as conn:
                paper_pool.defer_waiter(conn, entry, str(result["blocked_reason"]))
    return out


def paper_pool_tick(config: dict | None = None) -> dict:
    """Scheduled pass: retire losing paper strategies, then fill free slots from the queue."""
    from forven.paper_pool import LIVE_RECHECK_KEY
    from forven.policy import load_pipeline_config

    reviewed = paper_retire_sweep(config)
    config = config if config is not None else load_pipeline_config()
    out: dict = {
        "retired": [row for row in reviewed if row["result"] == "archived"],
        "deferred": [row for row in reviewed if row["result"] != "archived"],
        "admitted": paper_admit_from_queue(config),
    }
    try:
        out["breadth_started"] = paper_breadth_tick()
    except Exception as exc:  # noqa: BLE001
        log.warning("Paper breadth tick failed: %s", exc)
    try:
        out["multi_coin_frozen"] = paper_multi_coin_tick(config)
    except Exception as exc:  # noqa: BLE001
        log.warning("Paper multi-coin tick failed: %s", exc)
    try:
        out["auto_ports"] = paper_port_tick(config)
    except Exception as exc:  # noqa: BLE001
        log.warning("Paper auto-port tick failed: %s", exc)
    try:
        out["robustness_refreshed"] = paper_robustness_refresh_tick(config)
    except Exception as exc:  # noqa: BLE001
        log.warning("Paper robustness refresh tick failed: %s", exc)
    # Once per install: report (never act on) how live strategies fare against
    # the new live gate. Re-run on demand with `forven-agent live-recheck`.
    if not kv_get(LIVE_RECHECK_KEY):
        try:
            out["live_recheck"] = paper_live_recheck(config)
        except Exception as exc:  # noqa: BLE001
            log.warning("Live re-check report failed: %s", exc)
    return out


def paper_robustness_refresh_tick(
    config: dict | None = None, *, max_strategies: int = 2, cooldown_hours: float = 6.0,
) -> list[dict]:
    """Re-run missing live-required robustness tests on current-engine PAPER strategies.

    Only acts on strategies whose accepted confirmation baseline is on the
    current engine and whose robustness check shows missing tests without any
    measured failure (failed strategies are handled by paper_retire_sweep).
    Bounded to ``max_strategies`` per tick with a per-strategy cooldown so a
    broken strategy cannot spin the hourly scheduler.
    """
    import os

    if "PYTEST_CURRENT_TEST" in os.environ and config is None:
        return []
    from forven import paper_pool, probation, probation_rules
    from forven.engine_provenance import is_stale_engine_artifact
    from forven.policy import load_pipeline_config
    from forven.robustness.engine import (
        run_cost_stress_inline,
        run_monte_carlo_inline,
        run_param_jitter_inline,
        run_walk_forward_inline,
    )
    from forven.robustness.models import CostStressBody, MonteCarloBody, ParamJitterBody, WalkForwardBody
    from forven.transition_evidence import VALIDATION_PENDING_STATUSES, result_object

    config = config if config is not None else load_pipeline_config()
    required = probation_rules.required_robustness_tests(probation_rules.settings(config))
    if not required or max_strategies <= 0:
        return []
    required_keys = [t for t, _ in required]
    now = datetime.now(timezone.utc)
    wf_cfg = config.get("walk_forward") if isinstance(config.get("walk_forward"), dict) else {}

    with get_db() as conn:
        rows = paper_pool.paper_rows(conn)

    refreshed: list[dict] = []
    for row in rows:
        if len(refreshed) >= int(max_strategies):
            break
        sid = str(row["id"])
        cd_key = f"forven:paper_robustness_refresh:{sid}"
        last_try = kv_get(cd_key)
        if isinstance(last_try, str):
            ts = paper_pool.parse_ts(last_try)
            if ts is not None and (now - ts).total_seconds() < cooldown_hours * 3600.0:
                continue
        try:
            contract, bind_err = probation._binding(row)
            if bind_err or not isinstance(contract, dict) or contract.get("paper_only"):
                continue
            baseline = probation._confirmation_reference(sid, contract)
            if baseline is None:
                continue
            base_cfg = result_object(baseline["config_json"]) or {}
            if is_stale_engine_artifact(base_cfg):
                continue
            verdicts = probation.robustness_verdicts(sid, required_keys, contract=contract, cfg=config)
        except Exception as exc:  # noqa: BLE001
            log.debug("Paper robustness refresh skip %s: %s", sid, exc)
            continue

        if any(verdicts.get(t, {}).get("status") == "fail" for t in required_keys):
            continue
        missing = [t for t in required_keys if verdicts.get(t, {}).get("status") == "missing"]
        if not missing:
            continue

        # Skip if a robustness job for this strategy is already in flight.
        with get_db() as conn:
            pending = conn.execute(
                """SELECT 1 FROM backtest_results
                   WHERE strategy_id = ?
                     AND LOWER(TRIM(result_type)) IN (
                         'walk_forward', 'cost_stress', 'monte_carlo', 'param_jitter', 'parameter_jitter'
                     )
                     AND LOWER(TRIM(COALESCE(json_extract(config_json, '$.status'), ''))) IN ({})
                   LIMIT 1""".format(",".join("?" * len(VALIDATION_PENDING_STATUSES))),
                (sid, *sorted(VALIDATION_PENDING_STATUSES)),
            ).fetchone()
            prior_wf = conn.execute(
                """SELECT config_json FROM backtest_results
                   WHERE strategy_id = ? AND LOWER(TRIM(result_type)) = 'walk_forward'
                   ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                (sid,),
            ).fetchone()
        if pending is not None:
            continue

        kv_set(cd_key, now.isoformat())
        baseline_id = str(baseline["result_id"])
        symbol = str(baseline["symbol"] or row["symbol"] or "BTC/USDT")
        timeframe = str(baseline["timeframe"] or row["timeframe"] or "4h")
        as_of = str(base_cfg.get("as_of") or "").strip() or None
        prior_req = (result_object(prior_wf["config_json"]) or {}).get("request") if prior_wf else None
        prior_req = prior_req if isinstance(prior_req, dict) else {}

        ran: list[str] = []
        failed_runs: list[str] = []
        for test_name in missing:
            try:
                if test_name == "walk_forward":
                    run_walk_forward_inline(
                        WalkForwardBody(
                            strategy_id=sid,
                            symbol=str(prior_req.get("symbol") or symbol),
                            timeframe=str(prior_req.get("timeframe") or timeframe),
                            n_splits=int(prior_req.get("n_splits") or wf_cfg.get("n_folds") or 5),
                            train_ratio=float(prior_req.get("train_ratio") or wf_cfg.get("in_sample_pct") or 0.7),
                            start_date=prior_req.get("start_date") or baseline["start_date"],
                            end_date=prior_req.get("end_date") or baseline["end_date"],
                            as_of=prior_req.get("as_of") or as_of,
                            oos_start=prior_req.get("oos_start"),
                            baseline_result_id=baseline_id,
                        ),
                        source="paper_refresh",
                    )
                elif test_name == "cost_stress":
                    run_cost_stress_inline(
                        CostStressBody(
                            strategy_id=sid,
                            symbol=symbol,
                            timeframe=timeframe,
                            baseline_result_id=baseline_id,
                            as_of=as_of,
                        ),
                        source="paper_refresh",
                    )
                elif test_name == "monte_carlo":
                    run_monte_carlo_inline(MonteCarloBody(result_id=baseline_id), source="paper_refresh")
                elif test_name == "param_jitter":
                    run_param_jitter_inline(
                        ParamJitterBody(strategy_id=sid, result_id=baseline_id, as_of=as_of),
                        source="paper_refresh",
                    )
                ran.append(test_name)
            except Exception as exc:  # noqa: BLE001
                log.warning("Paper robustness refresh %s (%s) failed: %s", sid, test_name, exc)
                failed_runs.append(f"{test_name}: {exc}")
        refreshed.append({"strategy_id": sid, "refreshed": ran, "errors": failed_runs})
    return refreshed


def paper_breadth_tick() -> str | None:
    """Start the breadth test for the paper or queued strategy that most needs it.

    The breadth verdict ranks the paper queue and is required for live, and only
    one breadth run goes at a time, so each tick starts at most one: paper
    strategies first (oldest in paper, closest to the live gate), then the queue
    best first. Returns the strategy id started, or None.
    """
    from forven.policy import paper_queue_snapshot, strategy_breadth

    with get_db() as conn:
        paper = [
            str(row["id"])
            for row in conn.execute(
                "SELECT id FROM strategies WHERE LOWER(TRIM(COALESCE(stage, ''))) IN ('paper', 'paper_trading') "
                "ORDER BY COALESCE(stage_changed_at, created_at) ASC"
            ).fetchall()
        ]
    queued = [str(entry.get("strategy_id")) for entry in paper_queue_snapshot(50) if entry.get("strategy_id")]
    for strategy_id in [*paper, *queued]:
        state = strategy_breadth(strategy_id)
        if state.get("status") == "running":
            return None  # one at a time
        if state.get("status") == "done" and not state.get("stale"):
            continue
        # By name, as in policy.strategy_breadth: keeps breadth out of the import cycle.
        started = importlib.import_module("forven.breadth").start_breadth(
            strategy_id, refresh=bool(state.get("stale"))
        )
        return strategy_id if started.get("status") == "running" and not started.get("busy_with") else None
    return None


def paper_multi_coin_tick(config: dict | None = None) -> list[dict]:
    """Freeze the coin list of each paper strategy whose breadth test supports one.

    forven.multi_coin: a paper strategy with a current ``general`` breadth result
    becomes a multi-coin container (home coin plus the coins where the rule made
    money in the test). The list is set once and never rewritten, so the rule's
    coins are as fixed as its parameters. Returns the containers created.
    """
    from forven import multi_coin
    from forven.policy import load_pipeline_config, strategy_breadth

    config = config if config is not None else load_pipeline_config()
    knobs = multi_coin.settings(config)
    if not knobs["multi_coin_enabled"]:
        return []
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id FROM strategies WHERE LOWER(TRIM(COALESCE(stage, ''))) IN ('paper', 'paper_trading') "
            "ORDER BY COALESCE(stage_changed_at, created_at) ASC"
        ).fetchall()
    created: list[dict] = []
    for row in rows:
        strategy_id = str(row["id"])
        key = multi_coin.kv_key(strategy_id)
        if kv_get(key):
            continue  # frozen once, never rewritten
        state = strategy_breadth(strategy_id)
        coins = multi_coin.choose_coins(state, knobs["multi_coin_max_coins"])
        if not coins:
            continue
        record = multi_coin.frozen_record(coins, state, datetime.now(timezone.utc).isoformat())
        kv_set(key, record)
        log_activity(
            "info",
            "pipeline",
            f"{strategy_id} now paper-trades {len(coins)} coins ({', '.join(coins)}), "
            f"chosen by its breadth test ({record.get('breadth_verdict')})",
            {"strategy_id": strategy_id, **record},
        )
        created.append({"strategy_id": strategy_id, "coins": coins})
    return created


PORT_SOURCE = "paper_port"


def _port_symbol(home_symbol: str, coin: str) -> str:
    """The port's symbol in the parent's format: ``ETH/USDT`` for a ``BTC/USDT`` parent, else ``ETH``."""
    symbol = str(home_symbol or "").strip().upper()
    if "/" in symbol:
        quote = symbol.split("/", 1)[1].split(":", 1)[0] or "USDT"
        return f"{coin}/{quote}"
    return coin


def paper_port_tick(config: dict | None = None) -> list[dict]:
    """Port each paper entrant's frozen rule to the coins its breadth test rates as working.

    A paper strategy whose current breadth result reads ``general`` or
    ``mixed`` gets up to ``paper_pool.auto_port_max`` single-coin siblings: the
    same code, params and timeframe on each coin where the rule traded and made
    money in the test (``paper_pool.port_coins``), best Sharpe first. Each
    sibling starts at quick_screen and earns its own way through the normal
    pipeline; nothing is admitted to paper directly. Ports per strategy are
    also held within its family's free paper slots (``max_per_family``). A
    strategy is ported once (KV ``forven:paper_ports:<id>``), and ports are
    never ported again. A strategy with a multi-coin container (or a
    ``general`` result, which earns one) is skipped while multi-coin paper is
    on: the container already trades those coins under its own id. Off in the
    Strict paper preset. Returns the ports made.
    """
    from forven import multi_coin, paper_pool
    from forven.db import create_strategy_container
    from forven.policy import _paper_pool_family, load_pipeline_config, strategy_breadth

    config = config if config is not None else load_pipeline_config()
    knobs = paper_pool.settings(config)
    multi_coin_on = multi_coin.settings(config)["multi_coin_enabled"]
    door = config.get("paper_door") if isinstance(config, dict) else None
    if not knobs["auto_port_max"] or (
        isinstance(door, dict) and str(door.get("mode") or "").strip().lower() == "strict"
    ):
        return []
    with get_db() as conn:
        paper = conn.execute(
            "SELECT * FROM strategies WHERE LOWER(TRIM(COALESCE(stage, ''))) IN ('paper', 'paper_trading') "
            "ORDER BY COALESCE(stage_changed_at, created_at) ASC"
        ).fetchall()
    family_counts: dict[str, int] = {}
    if knobs["max_per_family"]:
        for row in paper:
            family = _paper_pool_family(row)
            family_counts[family] = family_counts.get(family, 0) + 1
    made: list[dict] = []
    for row in paper:
        strategy_id = str(row["id"])
        key = f"{paper_pool.PORT_KV_PREFIX}{strategy_id}"
        if str(row["source"] or "") == PORT_SOURCE or kv_get(key):
            continue
        state = strategy_breadth(strategy_id)
        if state.get("status") != "done" or state.get("stale"):
            continue  # not judged yet: try again on a later tick
        if multi_coin_on and (
            kv_get(multi_coin.kv_key(strategy_id))
            or str((state.get("summary") or {}).get("verdict") or "") in multi_coin.ELIGIBLE_VERDICTS
        ):
            continue  # a multi-coin container already trades its other coins
        limit = knobs["auto_port_max"]
        family = _paper_pool_family(row) if knobs["max_per_family"] else None
        if family:
            limit = min(limit, max(0, knobs["max_per_family"] - family_counts.get(family, 0)))
        from forven import live_liquidity

        def _port_liquid(asset: str) -> bool:
            try:
                info = live_liquidity.volume_floor(asset)
            except Exception:
                return True
            return not (isinstance(info, dict) and info.get("ok") is False)

        eligible_all = [c for c in paper_pool.port_coins(state, 15) if _port_liquid(c)]
        coins = eligible_all[:limit]
        if not coins and eligible_all[: knobs["auto_port_max"]]:
            continue  # its family has no free paper slots now: try again later
        try:
            params = json.loads(row["params"] or "{}")
        except (TypeError, ValueError):
            params = {}
        params = params if isinstance(params, dict) else {}
        ports: list[dict] = []
        for coin in coins:
            try:
                with get_db() as conn:
                    port_id, _display, _base = create_strategy_container(
                        conn=conn,
                        name=f"{row['name']} port {coin}",
                        type_=str(row["type"] or ""),
                        symbol=_port_symbol(row["symbol"], coin),
                        timeframe=str(row["timeframe"] or "1h"),
                        params={**params, "_asset": coin},
                        stage="quick_screen",
                        source=PORT_SOURCE,
                        source_ref=row["source_ref"],
                        hypothesis_id=row["hypothesis_id"],
                        parent_strategy_id=strategy_id,
                        sandbox_only=bool(row["sandbox_only"]),
                    )
                    conn.execute(
                        "UPDATE strategies SET runtime_type = ? WHERE id = ?",
                        (row["runtime_type"] or row["type"], port_id),
                    )
            except Exception as exc:  # noqa: BLE001 - one coin's failure skips that coin
                log.warning("Auto-port of %s to %s failed: %s", strategy_id, coin, exc)
                continue
            ports.append({"coin": coin, "strategy_id": port_id})
        if family:
            family_counts[family] = family_counts.get(family, 0) + len(ports)
        summary = state.get("summary") if isinstance(state.get("summary"), dict) else {}
        kv_set(key, {
            "ports": ports,
            "breadth_verdict": summary.get("verdict"),
            "ported_at": datetime.now(timezone.utc).isoformat(),
        })
        if ports:
            log_activity(
                "info",
                "pipeline",
                f"{strategy_id} ported to {len(ports)} coin(s) its breadth test rates as working "
                f"({', '.join(p['coin'] for p in ports)}); each starts at quick_screen",
                {"strategy_id": strategy_id, "ports": ports},
            )
            made.append({"strategy_id": strategy_id, "ports": ports})
    return made


def paper_readmit_candidates(*, days: int = 30, limit: int = 100) -> list[dict]:
    """Recent archives the research paper door would no longer have stopped (report only)."""
    from forven import paper_pool

    with get_db() as conn:
        return paper_pool.readmit_candidates(conn, days=days, limit=limit)


_REQUEUE_FROM_STAGES = frozenset({"archived", "rejected", "backtest_failed"})
# Stamped into a re-queued strategy's metrics. Other backtests may merge numbers into
# them before the fresh quick screen runs (the evolution validation matrix does, on its
# own window); the quick screen overwrites the blob, dropping the stamp, when it judges
# the strategy. Until then the hygiene sweep's quick-screen rules leave the numbers alone.
REQUEUE_STALE_METRICS_KEY = "_stale_since_requeue"


def paper_requeue(strategy_ids: list[str], *, actor: str = "triage-cli") -> list[dict]:
    """Operator action: send listed archives back through the pipeline under today's rules.

    Each one re-enters at the quick screen (the only way back from the graveyard)
    and gets a fresh gauntlet run under the CURRENT settings, so the paper door it
    meets at the end is today's door, not the one it originally failed.
    """
    from forven.brain import _ArchiveRequeue

    out: list[dict] = []
    for raw_id in strategy_ids:
        strategy_id = str(raw_id or "").strip()
        entry: dict = {"strategy_id": strategy_id}
        try:
            with get_db() as conn:
                row = conn.execute(
                    "SELECT stage, stage_changed_at FROM strategies WHERE id=?", (strategy_id,),
                ).fetchone()
            if not row:
                entry["error"] = "strategy not found"
            elif str(row["stage"] or "").strip().lower() not in _REQUEUE_FROM_STAGES:
                entry["stage"] = row["stage"]
                entry["detail"] = f"not re-queued: already {row['stage']}"
            else:
                moved = transition_stage(
                    strategy_id,
                    "quick_screen",
                    reason="Re-queued for the research paper door (2026-10 gate plan)",
                    actor=actor,
                    _archive_requeue=_ArchiveRequeue(strategy_id, row["stage"], row["stage_changed_at"]),
                )
                entry["stage"] = moved.get("to") or row["stage"]
                if moved.get("to") == "quick_screen" and moved.get("workflow_id"):
                    entry["workflow_id"] = moved["workflow_id"]
                    entry["detail"] = "re-running the quick screen and gauntlet under current settings"
                else:
                    entry["detail"] = moved.get("blocked_reason") or "re-queue was blocked"
        except Exception as exc:  # noqa: BLE001
            entry["error"] = str(exc)
        out.append(entry)
    return out


def paper_live_recheck(config: dict | None = None, *, store: bool = True) -> dict:
    """Report-only: how today's live strategies fare against the new live gate.

    Nothing is demoted. Each live strategy's paper forward record (every paper
    stay) is run through the sequential evidence test and the checks the paper
    door now only records, and the result is stored for the gate report.
    """
    from forven.paper_pool import LIVE_RECHECK_KEY
    from forven.policy import (
        _load_metrics_blob,
        _paper_door_checks_at_live,
        evaluate_live_evidence,
        live_forward_pnls,
        load_pipeline_config,
    )

    config = config if config is not None else load_pipeline_config()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM strategies WHERE LOWER(TRIM(COALESCE(stage, ''))) IN ('live_graduated', 'deployed')"
        ).fetchall()
    report: list[dict] = []
    for row in rows:
        strategy_id = str(row["id"])
        entry: dict = {"strategy_id": strategy_id, "symbol": row["symbol"]}
        try:
            pnls = live_forward_pnls(strategy_id, None)
            evidence = evaluate_live_evidence(strategy_id, config, forward=pnls)
            entry["forward_trades"] = len(pnls)
            entry["sequential"] = evidence.get("decision_if_old_enough") or evidence.get("state")
            entry["sequential_reason"] = evidence.get("reason")
            moved = _paper_door_checks_at_live(strategy_id, row, _load_metrics_blob(row) or {}, config)
            entry["moved_checks"] = str(moved) if moved else "pass"
        except Exception as exc:  # noqa: BLE001
            entry["error"] = str(exc)
        report.append(entry)
    result = {"checked_at": datetime.now(timezone.utc).isoformat(), "strategies": report}
    if store:
        try:
            kv_set(LIVE_RECHECK_KEY, result)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not store the live re-check report: %s", exc)
    return result
