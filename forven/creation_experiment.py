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
from forven.creation_declaration import PairedDesign, is_marked_open, scored_digest
from forven.creation_trials import preview_fingerprint
from forven.discovery import HORIZON, HORIZONS, PROBE_PAIRS, valid_ohlcv
from forven.gauntlet.preview import verify_preview_end
from forven.strategies.execution_contract import EXECUTION_WARMUP, make_contract
from forven.strategies.experiment_evidence import frame_fingerprint
from forven.strategies.funding import funding_intervals
from forven.strategies.paired_receipt import EntryDecisions, amounts_match, verify_ledger
from forven.strategies.sizing import default_controls
from forven.symbols import normalize_symbol
from forven.transition_evidence import evidence_timestamp
from forven.work_budget import check_work_budget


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


def _verify_partition(
    leg: dict, trades: list[dict], padded: pd.DataFrame, contract: dict, decisions: EntryDecisions, *, later: bool,
) -> tuple[list[dict], pd.Timestamp | None]:
    """Rebuild the ledger from the frozen frame independently of the worker's split and score."""
    from forven.strategies import backtest

    if (type(leg["total_trades"]) is not int or leg["total_trades"] != len(trades)
            or (trades and (leg["funding_complete"] is not True or leg["funding_applied"] is not True))):
        raise ValueError
    net, mismatch = verify_ledger(trades, padded, contract, decisions)
    if not amounts_match(leg, total_return_pct=net):
        raise ValueError
    scored = padded.iloc[contract["warmup"]:]
    # The worker marks the padded later path before removing the context
    # points. Earlier marks start directly on the first scored candle.
    curve = backtest._build_equity_curve_from_trades(
        trades, padded if later else scored, contract["initial_capital"], timeframe=contract["timeframe"],
    )
    if later:
        curve = curve[contract["warmup"]:]
    if len(curve) != len(scored) or leg != backtest.compute_metrics(
        trades, len(scored), timeframe=contract["timeframe"], trade_mode=contract["trade_mode"],
        start_date=scored.index[0].isoformat(), end_date=scored.index[-1].isoformat(), equity_curve=curve,
    ):
        raise ValueError
    return curve, mismatch


def verify_split_receipt(
    result: dict, frame: pd.DataFrame, *, contract: dict, market: str,
    start: pd.Timestamp, later: pd.Timestamp, end: pd.Timestamp, decisions: EntryDecisions,
) -> pd.Timestamp | None:
    """Reject invalid accounting and return the first missing or unexpected fill, if any."""
    from forven.quick_screen_rule import window_risk
    from forven.strategies import backtest

    check_work_budget()
    try:
        metrics = result["metrics"]
        warmup, timeframe, capital = contract["warmup"], contract["timeframe"], contract["initial_capital"]
        step = pd.Timedelta(timeframe)
        feed = {
            "asset": market, "symbol": market, "market": market, "timeframe": timeframe,
            "candle_symbol": frame.attrs["forven_candle_source"]["symbol"], "data_source": result["data_source"],
        }
        expected = preview_fingerprint("paired_contract", contract)
        if (not expected or preview_fingerprint("paired_contract", metrics["execution_contract"]) != expected
                or result.get("ok", True) is not True or result.get("is_remote") or result.get("error")
                or result["asset"] != market or result["candle_symbol"] != feed["candle_symbol"]
                or result["position_model"] != "hedged"
                or metrics.get("data_source") != result["data_source"]
                or any(row[k] != feed[k] for row in (result, metrics, metrics["in_sample"], metrics["out_of_sample"])
                       for k in row.keys() & feed.keys())
                or metrics["scored_input_sha256"] != frame_fingerprint(frame)
                or metrics["execution_identity"] != contract["execution_identity"]
                or metrics["scored_window"] != "split" or result["trade_mode"] != contract["trade_mode"]
                or metrics["funding_complete"] is not True or metrics["funding_coverage_pct"] != 100
                or metrics["funding_applied"] is not bool(result["is_trades"] or result["trades"])
                or not frame.index.equals(pd.date_range(start - warmup * step, end, freq=step))
                or pd.Timestamp(result["start_date"]) != start or pd.Timestamp(result["end_date"]) != end
                or result["bars"] != len(frame) - warmup):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("The scored discovery inputs or execution contract changed.") from exc

    try:
        split = frame.index.get_loc(later)
        first, last = frame.iloc[:split], frame.iloc[split - warmup:]
        early, late = result["is_trades"], result["trades"]
        head, tail = metrics["in_sample"], metrics["out_of_sample"]
        _, early_mismatch = _verify_partition(head, early, first, contract, decisions, later=False)
        later_curve, late_mismatch = _verify_partition(tail, late, last, contract, decisions, later=True)
        # The legacy headline is the later slice, except for the two funding
        # flags which refer to all held positions across the full comparison.
        shared = (metrics.keys() & tail.keys()) - {"funding_applied", "funding_complete"}
        if (not amounts_match(metrics, total_return_pct=tail["total_return_pct"])
                or type(metrics["total_trades"]) is not int or any(metrics[key] != tail[key] for key in shared)
                or not {"start_date", "end_date", "total_return_pct"}.issubset(shared)):
            raise ValueError
        full = backtest._build_equity_curve_from_trades(early + late, frame.iloc[warmup:], capital, timeframe=timeframe)
        risk = backtest._compute_basic_metrics(early + late, len(full), timeframe=timeframe, equity_curve=full)
        if metrics["window_risk"] != window_risk(head, tail, risk):
            raise ValueError
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise ValueError("The scored discovery dates, trade partitions, costs or returns changed.") from exc
    if (result.get("equity_curve") != later_curve
            or result.get("equity_curve_full") != backtest._downsample_curve(full)):
        raise ValueError("The scored equity history changed.")
    check_work_budget()
    return early_mismatch if early_mismatch is not None else late_mismatch


def _declared_entries(frame: pd.DataFrame, params: dict) -> dict[str, pd.Series]:
    """Evaluate the frozen trees directly, independently of the submitted signal payload."""
    from forven.strategies.builtin.rule_engine import RuleEngineStrategy, build_series_table, eval_tree

    spec = params["spec"]
    values = RuleEngineStrategy("entry-filter-preview", params=params)._effective_spec_params(spec)
    table = build_series_table(frame, spec)
    return {f"{side}_entries": eval_tree(spec[f"entry_{side}"], table, values, frame.index)
            for side in ("long", "short")}


def verify_receipt(
    experiment: PairedDesign, result: dict, index: int, frame: pd.DataFrame | None = None,
) -> None:
    """Verify the measured contract, scored data and fills for one scheduled preview."""
    if not isinstance(result, dict) or not 0 <= index < experiment.declaration.preview_limit:
        raise ValueError("No declared discovery preview remains.")
    registration = index == 8
    if registration and experiment.registration_block:
        raise ValueError(experiment.registration_block)
    market = experiment.market if registration or index < 4 else experiment.peer
    params = experiment.params if index % 2 == 0 else experiment.control_params
    multiplier = 1 if index % 4 < 2 else 2
    metrics = result.get("metrics")
    expected = make_contract(
        runtime_type="rule_engine", asset=market, timeframe=experiment.timeframe, params=params,
        identity=experiment.execution_identity, leverage=1., initial_capital=experiment.initial_capital,
        execution_controls=None, trade_mode="both", regime_gate=False, include_funding=True, warmup=EXECUTION_WARMUP,
        fee_bps=experiment.fee_bps * multiplier, slippage_bps=experiment.slippage_bps * multiplier,
    )
    if not (result.get("is_trades") or result.get("trades")):
        expected["execution_model"] = "unverified"
    if (frame is None or not isinstance(metrics, dict)
            or scored_digest(metrics.get("scored_input_sha256"), result.get("candle_symbol"), result.get("data_source"))
            != experiment.data_digests["registration" if registration else market]):
        raise ValueError("The scored discovery inputs or execution contract changed.")
    mismatch = verify_split_receipt(
        result, frame, contract=expected, market=market, decisions=_declared_entries,
        start=pd.Timestamp(experiment.registration_window["start_date"] if registration else experiment.start),
        later=pd.Timestamp(experiment.registration_later_start if registration else experiment.later_start),
        end=pd.Timestamp(experiment.registration_window["end_date"] if registration else experiment.last_open),
    )
    if mismatch is not None:
        raise ValueError(f"The scored discovery entry fills changed at {mismatch.isoformat()}.")


def _leg(metrics: dict, trades: list[dict], *, separate_open: bool = False) -> dict[str, Any]:
    count = metrics.get("total_trades")
    value = metrics.get("total_return_pct")
    if type(count) is not int or count != len(trades):
        raise ValueError("Missing or inconsistent trade count in a selection slice.")
    marked = sum(is_marked_open(t) for t in trades) if separate_open else 0
    sample = {"trades": count - marked, **({"marked_open": marked} if separate_open else {})}
    if not count:
        return {**sample, "net_pct": None}
    if (metrics.get("funding_complete") is not True or metrics.get("funding_applied") is not True
            or any(t.get("funding_complete") is not True for t in trades)):
        raise ValueError("Funding is incomplete during an open position.")
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        raise ValueError("Missing net performance in a selection slice.")
    return {**sample, "net_pct": round(value * 100., 6)}


def _measure(
    result: dict, candles: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp, step: pd.Timedelta,
    *, mode: str, fee: float, slippage: float, baseline: bool, separate_open: bool = False,
) -> dict[str, Any]:
    if result.get("error"):
        raise ValueError(str(result["error"])[:300])
    verify_preview_end(result, end)
    if (evidence_timestamp(result.get("start_date")) != start or evidence_timestamp(result.get("end_date")) != end
            or result.get("trade_mode") != mode or result.get("bars") != (end - start) // step + 1):
        raise ValueError("The engine could not verify the same dates, bars and directions.")
    metrics = result["metrics"]
    early = _leg(metrics["in_sample"], result["is_trades"], separate_open=separate_open)
    late = _leg(metrics["out_of_sample"], result["trades"], separate_open=separate_open)
    measured = {"early": early, "later": late}
    if (result["is_trades"] or result["trades"]) and metrics["execution_contract"].get("execution_model") != "shared_kernel":
        raise ValueError("Cannot verify execution of the proposed rule.")
    if baseline and result["trades"]:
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


def compare_legs(legs: dict[str, dict]) -> dict[str, Any]:
    """Return the same distinction between no measurement and zero lift on replay."""
    lift = {}
    for period in ("early", "later"):
        a, b = (legs[name][period]["net_pct"] for name in ("proposed", "control"))
        lift[period] = round(a - b, 6) if a is not None and b is not None else None
    return {**legs, "difference_percentage_points": lift}


def validate_comparison_frame(
    market: str, candles: pd.DataFrame, required: set[str], *,
    start: pd.Timestamp, end: pd.Timestamp, step: pd.Timedelta,
) -> None:
    """Preflight both markets before a frozen challenge and recheck each input at measurement."""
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


def market_test(
    market: str, timeframe: str, rules: dict[str, dict], mode: str, created: str, *,
    candles: pd.DataFrame, required: set[str], simulate: Callable[..., dict],
    start: pd.Timestamp, end: pd.Timestamp, step: pd.Timedelta, fee: float, slippage: float, leverage: float,
    completed: dict[tuple[str, str], dict] | None = None,
    record_measurement: Callable[[str, str, dict], None] | None = None,
    separate_open: bool = False,
) -> dict[str, Any]:
    """Compare both rules. A resuming caller must verify its frozen inputs and completed leg receipts first."""
    dates = dict(start_date=start.isoformat(), end_date=end.isoformat(), as_of=created, timeframe=timeframe)
    validate_comparison_frame(market, candles, required, start=start, end=end, step=step)
    observations = {}
    for multiplier, scenario in ((1, "normal"), (2, "double_cost")):
        legs = {}
        for name, params in rules.items():
            if completed is not None and (scenario, name) in completed:
                legs[name] = deepcopy(completed[scenario, name])
                continue
            run = simulate(
                strategy_id="entry-filter-preview", asset=market, strategy_type="rule_engine",
                params=deepcopy(params), trade_mode=mode, regime_gate=False, leverage=leverage,
                candles_df=candles.copy(), fee_bps=fee * multiplier, slippage_bps=slippage * multiplier,
                sync_strategy_state=False, persist_legacy_run=False, offline_example=True, **dates,
            )
            legs[name] = _measure(run, candles, start, end, step, mode=mode, fee=fee * multiplier,
                                  slippage=slippage * multiplier, baseline=multiplier == 1, separate_open=separate_open)
            if record_measurement is not None:
                record_measurement(scenario, name, deepcopy(legs[name]))
        observations[scenario] = compare_legs(legs)
    return observations
