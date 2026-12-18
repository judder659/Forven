"""Compare a newly proposed entry filter with exactly the same rule without it.

This is an internal research preview. It uses the Strategy Creator's declarative
rules, local selection data and the normal backtest kernel. There is no strategy
registration, parameter search, gate decision or grant of confirmation evidence.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from copy import deepcopy
from typing import Any

import numpy as np
import pandas as pd

from forven.baseline_hurdle import compute_baseline_hurdle
from forven.discovery import HORIZON, HORIZONS, PROBE_PAIRS, valid_ohlcv
from forven.gauntlet.preview import verify_preview_end
from forven.strategies.funding import funding_intervals
from forven.strategies.sizing import default_controls
from forven.symbols import normalize_symbol
from forven.transition_evidence import evidence_timestamp


def assigned_prototype(mechanism_id: str, *, horizon: int = HORIZON) -> dict:
    """Fixed Rule Engine reference, with the kernel's normal protective sizing."""
    if type(horizon) is not int or horizon not in HORIZONS:
        raise ValueError("Unknown discovery horizon.")
    if mechanism_id not in PROBE_PAIRS:
        raise ValueError("Unknown discovery mechanism.")
    event, flag = PROBE_PAIRS[mechanism_id]
    spec = {"indicators": [{"id": "probe", "kind": "discovery_v1"}]}
    for side, sign in (("long", 1), ("short", -1)):
        spec[f"entry_{side}"] = {"logic": "and", "conditions": [
            {"left": f"probe_{event}", "op": "==", "right": sign},
            {"left": f"probe_{flag}", "op": "==", "right": sign if flag == "btc_rel_strength" else 1},
        ]}
    # A time stop on its own activates full sizing and drops the default ATR stop.
    defaults = default_controls()
    profile = {key: defaults[key] for key in ("sizing_mode", "risk_per_trade", "atr_stop_multiplier")}
    profile["time_stop_bars"] = horizon
    return {"spec": spec, "trade_mode": "both", "leverage": 1., "execution_profile": profile}


def without_entry_filter(spec: dict) -> tuple[dict, str]:
    """Remove one declared filter per active side without changing exits or knobs."""
    control = deepcopy(spec)
    active: list[str] = []
    for side in ("long", "short"):
        tree = control.get(f"entry_{side}") or {}
        terms = tree.get("conditions") or []
        if not terms:
            continue
        if (str(tree.get("logic", "and")).strip().lower() != "and"
                or not isinstance(terms, list) or len(terms) < 2):
            raise ValueError("Each active entry needs an AND group with a base signal and a final filter.")
        terms.pop()
        active.append(side)
    if not active:
        raise ValueError("The prototype needs at least one active entry.")
    return control, "both" if len(active) == 2 else f"{active[0]}_only"


def _leg(metrics: dict, trades: list[dict]) -> dict[str, Any]:
    count = metrics.get("total_trades")
    value = metrics.get("total_return_pct")
    if type(count) is not int or count != len(trades):
        raise ValueError("Missing or inconsistent trade count in a selection slice.")
    if not count:
        return {"trades": 0, "net_pct": None}
    if (metrics.get("funding_complete") is not True or metrics.get("funding_applied") is not True
            or any(t.get("funding_complete") is not True for t in trades)):
        raise ValueError("Funding is incomplete during an open position.")
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        raise ValueError("Missing net performance in a selection slice.")
    return {"trades": count, "net_pct": round(value * 100., 6)}


def _measure(
    result: dict, candles: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp, step: pd.Timedelta,
    *, mode: str, fee: float, slippage: float, baseline: bool,
) -> dict[str, Any]:
    if result.get("error"):
        raise ValueError(str(result["error"])[:300])
    verify_preview_end(result, end)
    if (evidence_timestamp(result.get("start_date")) != start or evidence_timestamp(result.get("end_date")) != end
            or result.get("trade_mode") != mode or result.get("bars") != (end - start) // step + 1):
        raise ValueError("The engine could not verify the same dates, bars and directions.")
    metrics = result["metrics"]
    early = _leg(metrics["in_sample"], result["is_trades"])
    late = _leg(metrics["out_of_sample"], result["trades"])
    measured = {"early": early, "later": late}
    if early["trades"] + late["trades"] and metrics["execution_contract"].get("execution_model") != "shared_kernel":
        raise ValueError("Cannot verify execution of the proposed rule.")
    if baseline and late["trades"]:
        curve = result.get("equity_curve") or []
        stamps = pd.to_datetime([p["timestamp"] for p in curve], utc=True)
        if (not len(stamps) or stamps[0] < start or stamps[-1] != end
                or not stamps.equals(pd.date_range(stamps[0], end, freq=step))):
            raise ValueError("The later equity history is incomplete.")
        block = compute_baseline_hurdle(
            oos_curves=[curve], candles=candles, trade_mode=mode, fee_bps=fee,
            slippage_bps=slippage, timeframe_hours=step / pd.Timedelta(hours=1),
        )
        measured["later_vs_market_and_trend"] = {key: round(block[key], 5) if isinstance(block[key], float) else block[key] for key in (
            "alpha_pct", "alpha_t", "alpha_se_pct", "n_days", "insufficient_reason", "measurement_error",
        ) if key in block}
    return measured


def market_test(
    market: str, timeframe: str, rules: dict[str, dict], mode: str, created: str, *,
    candles: pd.DataFrame, required: set[str], simulate: Callable[..., dict],
    start: pd.Timestamp, end: pd.Timestamp, step: pd.Timedelta, fee: float, slippage: float, leverage: float,
) -> dict[str, Any]:
    dates = dict(start_date=start.isoformat(), end_date=end.isoformat(), as_of=created, timeframe=timeframe)
    source = (candles.attrs.get("forven_candle_source") or {}).get("symbol")
    expected = pd.date_range(start - 210 * step, end, freq=step)
    if normalize_symbol(source).symbol != market or not candles.index.equals(expected):
        raise ValueError("No complete local candle history on the common dates and warmup.")
    required = required | {"open", "high", "low", "close", "volume"}
    # A late settlement can cover a held interval without being knowable at
    # its opening signal. Require that signal only when the rule reads it.
    _, covered = funding_intervals(candles, step / pd.Timedelta(hours=1))
    if (not covered[:-1].all() or not required.issubset(candles.columns)
            or not np.isfinite(candles[sorted(required)].to_numpy(float)).all()):
        raise ValueError("An input or funding series is incomplete on the common history.")
    if not valid_ohlcv(candles).all():
        raise ValueError("Invalid OHLC bounds or negative volume on the common history.")
    observations = {}
    for multiplier, scenario in ((1, "normal"), (2, "double_cost")):
        legs = {}
        for name, params in rules.items():
            run = simulate(
                strategy_id="entry-filter-preview", asset=market, strategy_type="rule_engine",
                params=deepcopy(params), trade_mode=mode, regime_gate=False, leverage=leverage,
                candles_df=candles.copy(), fee_bps=fee * multiplier, slippage_bps=slippage * multiplier,
                sync_strategy_state=False, persist_legacy_run=False, offline_example=True, **dates,
            )
            legs[name] = _measure(run, candles, start, end, step, mode=mode, fee=fee * multiplier,
                                  slippage=slippage * multiplier, baseline=multiplier == 1)
        # A zero-trade leg cannot establish whether a filter added edge.
        lift = {}
        for period in ("early", "later"):
            a, b = (legs[name][period]["net_pct"] for name in ("proposed", "control"))
            lift[period] = round(a - b, 6) if a is not None and b is not None else None
        observations[scenario] = {**legs, "difference_percentage_points": lift}
    return observations
