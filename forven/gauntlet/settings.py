from __future__ import annotations

from typing import Any

from forven.gauntlet.limits import minimum_fold_trades as minimum_fold_trades
from forven.gauntlet.limits import positive_int as _positive_int
from forven.gauntlet.models import normalize_step_key
from forven.validation_gaps import DEFAULT_EMBARGO_PCT, DEFAULT_PURGE_GAP, normalize_saved_gaps


def _as_bool(value: object, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if value is None:
        return default
    return bool(value)


def _as_string_list(value: object, default: list[str]) -> list[str]:
    if isinstance(value, list):
        items = value
    elif isinstance(value, tuple):
        items = list(value)
    elif isinstance(value, str):
        items = [part.strip() for part in value.split(",")]
    else:
        items = default
    return [str(item).strip() for item in items if str(item).strip()]


def normalize_required_tests(value: object) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in _as_string_list(value, []):
        normalized = normalize_step_key(item)
        if normalized and normalized not in seen:
            seen.add(normalized)
            out.append(normalized)
    return out


PARAM_JITTER_MIN_BARS = 720
PARAM_JITTER_DEFAULT_ITERATIONS = 30


def jitter_max_iterations(robustness: dict) -> int:
    """Retain the historical zero-as-default convention without raising an operator's positive cap."""
    return _positive_int(robustness.get("param_jitter_max_iterations"), PARAM_JITTER_DEFAULT_ITERATIONS)


def step_stale_minutes(pipeline: object, legacy: object) -> int:
    """Use the Settings page value first, including on upgraded installs."""
    key = "gauntlet_step_stale_minutes"
    fallback = legacy.get(key) if isinstance(legacy, dict) else None
    value = pipeline.get(key, fallback) if isinstance(pipeline, dict) else fallback
    return _positive_int(value, 30)


def build_settings_snapshot() -> dict[str, Any]:
    from forven.api_core import _load_pipeline_settings_payload
    from forven.db import kv_get
    from forven.policy import load_pipeline_config

    pipeline_config = load_pipeline_config()
    pipeline_settings = _load_pipeline_settings_payload()
    runtime_settings = kv_get("forven:settings", {})
    runtime_settings = dict(runtime_settings) if isinstance(runtime_settings, dict) else {}
    normalize_saved_gaps(runtime_settings)
    walk_forward = dict(pipeline_config.get("walk_forward") or {})
    walk_forward["purge_gap"] = runtime_settings.get("walkforward_purge_gap", DEFAULT_PURGE_GAP)
    walk_forward["embargo_pct"] = runtime_settings.get("walkforward_embargo_pct", DEFAULT_EMBARGO_PCT)

    quick_screen = dict(pipeline_config.get("quick_screen") or {})
    gauntlet = dict(pipeline_config.get("gauntlet") or {})
    gauntlet["required_tests"] = normalize_required_tests(gauntlet.get("required_tests"))

    return {
        "quick_screen": quick_screen,
        "gauntlet": gauntlet,
        "walk_forward": walk_forward,
        "robustness_thresholds": dict(pipeline_config.get("robustness_thresholds") or {}),
        "workflow": {
            "auto_quick_screen_enabled": _as_bool(
                pipeline_settings.get("gauntlet_auto_quick_screen_enabled"),
                True,
            ),
            "sweep_timeframes": _as_string_list(
                pipeline_settings.get("gate_sweep_timeframes"),
                ["15m", "1h", "4h", "1d"],
            ),
            "auto_approve_promotions": _as_bool(
                pipeline_settings.get("auto_approve_promotions"),
                False,
            ),
            "quick_screen_max_attempts": _positive_int(pipeline_settings.get("gauntlet_quick_screen_max_attempts"), 3),
            "step_stale_minutes": step_stale_minutes(pipeline_settings, runtime_settings),
        },
        "pipeline_settings": pipeline_settings,
    }


def selection_inputs(
    symbol: str, timeframe: str, *, created_at: str, settings: dict | None,
    screen_days: int | None, include_sweep: bool,
    stage_days: dict[str, int] | None = None,
) -> tuple[dict[str, Any], dict[str, object]]:
    """Snapshot the planner inputs and first candle dates without reading returns."""
    from forven.api_core import stage_backtest_duration_days
    from forven.data import coverage_entry, parquet_path
    from forven.dataeng.coverage import canonical_market_symbol
    from forven.research_contract import get_effective_research_settings
    from forven.research_holdout import current_cutoff, normalize_settings

    holdout = normalize_settings(get_effective_research_settings().get("research_holdout"))
    cutoff = current_cutoff(holdout, now=created_at)
    if holdout["enabled"] and cutoff is None:
        raise ValueError("No valid cutoff for the protected research period")
    snapshot = build_settings_snapshot() if settings is None else settings
    intervals = {timeframe}
    if include_sweep:
        sweep = (snapshot.get("workflow") or {}).get("sweep_timeframes")
        intervals.update(tf.lower() for tf in _as_string_list(sweep or None, ["15m", "1h", "4h", "1d"]))
    market = canonical_market_symbol(symbol) or symbol
    first_bars = {
        tf: (coverage_entry(parquet_path(market, tf)) or {}).get("from") for tf in intervals
    }

    def duration(stage: str) -> int:
        return stage_days[stage] if stage_days is not None else stage_backtest_duration_days(stage)

    return {
        "created_at": created_at, "cutoff": cutoff, "settings": snapshot,
        "screen_days": screen_days or duration("quick_screen"),
        "optimization_days": duration("optimization"),
        "sweep_days": duration("timeframe_sweep"),
    }, first_bars
