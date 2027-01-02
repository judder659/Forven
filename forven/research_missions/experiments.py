"""One declared, paired, selection-only experiment. No registration or parameter search."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any

import pandas as pd

from forven import creation_experiment
from forven.creation_trials import preview_fingerprint
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.market_data import local_market_replay
from forven.research_missions import strategy_checks
from forven.research_missions.experiment_inputs import (
    MARKET,
    STEP,
    TIMEFRAME,
    ExperimentBlocked,
    load_inputs,
    resolve_inputs,
)
from forven.strategies.builtin.rule_engine import RuleEngineStrategy, spec_feed_columns, validate_rule_spec
from forven.strategies.execution_contract import make_contract
from forven.strategies.experiment_evidence import frame_fingerprint
from forven.strategies.identity import source_identity
from forven.strategies.paired_receipt import RECEIPT_SOURCES
from forven.work_budget import WorkDeadlineExceeded, check_work_budget

CLAIM = "Adding a volume filter improves net return on sideways pullbacks."
CONTROL = "The same pullback rule without the volume filter."
MINIMUM_TRADES = 30
RULE_DESCRIPTION = (
    "Trade a turn back toward the weekly trend after a 3-bar pullback. "
    "Sideways means the prior 12 bars moved at most half their total price path. "
    "The filter requires volume above the prior 42 bars’ 75th percentile."
)
_LEGS = ("proposed", "control")
_SCENARIOS = (("normal", 1), ("double_cost", 2))
_ORDER = tuple((scenario, multiplier, leg) for scenario, multiplier in _SCENARIOS for leg in _LEGS)
_SOURCES = (
    "research_missions/experiments.py", "research_missions/experiment_inputs.py", "creation_experiment.py",
    "creation_declaration.py", *RECEIPT_SOURCES,
    "research_missions/strategy_checks.py", "research_missions/declarations.py", "research_missions/models.py",
    "research_missions/references.py",
    "discovery.py", "strategies/indicators.py", "baseline_hurdle.py",
)


def plan_digest(plan: dict) -> str:
    """Bind nested JSON by value, independently of storage key order."""
    try:
        payload = json.dumps(plan, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ExperimentBlocked("inputs_changed", "The experiment declaration is invalid.") from exc
    return hashlib.sha256(payload.encode()).hexdigest()


def _identity() -> dict:
    identity = source_identity("rule_engine", RuleEngineStrategy)
    if not identity.get("source_sha256") or identity["source_sha256"] != identity.get("loaded_source_sha256"):
        raise ExperimentBlocked("inputs_changed", "Reload the built-in rule engine before planning a comparison.")
    return identity


def _rules() -> tuple[dict, dict]:
    """Generate the control and independently verify that only activity was removed."""
    try:
        proposed = creation_experiment.assigned_prototype("pullback_activity")
        spec = proposed["spec"]
        expected = deepcopy(spec)
        for side, sign in (("entry_long", 1), ("entry_short", -1)):
            base = [{"left": "probe_pullback", "op": "==", "right": sign},
                    {"left": "probe_efficiency", "op": "==", "right": 0}]
            expected[side] = {"logic": "and", "conditions": base}
            spec[side]["conditions"].insert(1, deepcopy(base[1]))
            if spec[side] != {"logic": "and", "conditions": [*base, {"left": "probe_activity", "op": "==", "right": 1}]}:
                raise ValueError
        control, mode = creation_experiment.without_entry_filter(deepcopy(spec))
        if mode != "both" or control != expected or proposed["trade_mode"] != mode or proposed["leverage"] != 1.0:
            raise ValueError
        if any(validate_rule_spec(rule) or spec_feed_columns(rule) for rule in (spec, control)):
            raise ValueError
        return proposed, {**deepcopy(proposed), "spec": control}
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise ExperimentBlocked("implementation_defect", "Could not isolate just the volume filter on both sides.") from exc


def _scope() -> dict:
    proposed, control = _rules()
    try:
        root = Path(__file__).resolve().parents[1]
        signatures = {path: hashlib.sha256((root / path).read_bytes()).hexdigest() for path in _SOURCES}
    except OSError as exc:
        raise ExperimentBlocked("inputs_changed", "Cannot verify the installed comparison code.") from exc
    return {
        "market": MARKET, "timeframe": TIMEFRAME, "scope": "selection_only", "claim": CLAIM, "control": CONTROL,
        "rule": RULE_DESCRIPTION, "params": proposed, "control_params": control,
        "initial_capital": strategy_checks.INITIAL_CAPITAL,
        "code_digest": plan_digest({**signatures, "identity": _identity(), "engine": BACKTEST_ENGINE_VERSION}),
        "causal_timing": "Observe the completed 4h bar and prior closes. Enter no earlier than the next open.",
        "minimum_trades": MINIMUM_TRADES, "metric": "later_net_return_difference", "units": "percentage_points",
        "sample_basis": "closed_trades",
        "primary": "Later 30% of selection at normal costs. Subtract control net return from filtered net return.",
        "diagnostics": "Earlier 70% and both slices at doubled fees and slippage. Funding stays unchanged.",
        "disproof": "Zero or negative primary difference with complete costs and at least 30 closes per later leg.",
        "stop": "Stop after the single paired comparison, including an inconclusive or negative outcome.",
        "variants": list(_LEGS), "cost_multipliers": dict(_SCENARIOS),
    }


def run_order() -> tuple[tuple[str, str], ...]:
    """The declared receipt sequence, independent of JSON key ordering."""
    return tuple((scenario, leg) for scenario, _, leg in _ORDER)


def rule_digest() -> str:
    """Operator intent can be bound without looking up profile settings or candle data."""
    return plan_digest(_scope())


def _manifest(*, market: str, timeframe: str, source: str, as_of: str) -> dict:
    scope = _scope()
    inputs = resolve_inputs(market=market, timeframe=timeframe, source=source, as_of=as_of)
    return {**scope, **inputs, "rule_digest": plan_digest(scope), "prior_evidence_ids": []}


def _input_digests(plan: dict, candles: pd.DataFrame) -> dict[str, str]:
    """Keep the frame hash stable for prior observations. Also bind its local feed."""
    from forven.data import get_dataset_source

    digests = {"data_digest": frame_fingerprint(candles)}
    if plan["source"] == "local":
        symbol = candles.attrs["forven_candle_source"]["symbol"]
        digests["feed_digest"] = plan_digest({"symbol": symbol, "source": get_dataset_source(symbol, TIMEFRAME)})
    return digests


def prepare(*, market: str, timeframe: str, source: str, as_of: str) -> dict:
    """Build the JSON declaration. Its immutable receipt must commit before execute."""
    plan = _manifest(market=market, timeframe=timeframe, source=source, as_of=as_of)
    return {**plan, **_input_digests(plan, load_inputs(plan))}


def _slice(measurement: dict) -> dict:
    if not isinstance(measurement, dict) or set(measurement) not in (
        {"trades", "net_pct"}, {"trades", "marked_open", "net_pct"},
    ):
        raise ExperimentBlocked("implementation_defect", "The engine did not return a complete measurement.")
    count, marked, net = measurement["trades"], measurement.get("marked_open", 0), measurement["net_pct"]
    # The hedged rule can hold one long and one short at the end of a slice.
    valid = type(count) is int and count >= 0 and type(marked) is int and 0 <= marked <= 2
    if valid and (net is None if not (count or marked) else type(net) in (int, float) and math.isfinite(net)):
        return dict(measurement)
    raise ExperimentBlocked("implementation_defect", "The engine did not establish a complete net result.")


def classify(proposed: dict, control: dict) -> dict:
    """Classify verified later, normal-cost legs only. Both net values are percentages."""
    a, b = _slice(proposed), _slice(control)
    difference = None
    if a["net_pct"] is not None and b["net_pct"] is not None:
        difference = round(a["net_pct"] - b["net_pct"], 6)
        if not math.isfinite(difference):
            raise ExperimentBlocked("implementation_defect", "The net difference could not be measured.")
    if min(a["trades"], b["trades"]) < MINIMUM_TRADES:
        conclusion, reason = "inconclusive", "insufficient_sample"
        summary = f"The later sample needs at least {MINIMUM_TRADES} closed trades per leg."
    elif difference > 0:
        conclusion, reason = "supported_in_scope", "positive_difference"
        summary = f"The filter improved later net return by {difference:g} percentage points at normal costs."
    else:
        conclusion, reason = "contradicted", "no_improvement"
        summary = f"The filter did not improve later net return at normal costs ({difference:+g} percentage points)."
    return {
        "conclusion": conclusion, "reason": reason, "summary": summary,
        "proposed": a, "control": b, "difference_pp": difference,
    }


def _verify(
    result: dict, plan: dict, params: dict, multiplier: int, candles: pd.DataFrame,
) -> pd.Timestamp | None:
    """Check the actual engine receipt, including both partitions and unscored inputs."""
    metrics = result["metrics"]
    early, later = metrics["in_sample"], metrics["out_of_sample"]
    contract = make_contract(
        runtime_type="rule_engine", asset=MARKET, timeframe=TIMEFRAME, params=params, identity=_identity(),
        leverage=1., fee_bps=plan["fee_bps"] * multiplier, slippage_bps=plan["slippage_bps"] * multiplier,
        initial_capital=plan["initial_capital"], execution_controls=None, trade_mode="both",
        regime_gate=False, include_funding=True, warmup=plan["warmup"],
    )
    if not (result["is_trades"] or result["trades"]):
        contract["execution_model"] = "unverified"
    if (result.get("error") or result.get("is_remote") or metrics["execution_contract"] != contract
            or metrics["scored_input_sha256"] != plan["data_digest"] or metrics["scored_window"] != "split"
            or metrics["funding_complete"] is not True or metrics["funding_coverage_pct"] != 100
            or pd.Timestamp(early["start_date"]) != pd.Timestamp(plan["start"])
            or pd.Timestamp(early["end_date"]) + STEP != pd.Timestamp(plan["later_start"])
            or pd.Timestamp(later["start_date"]) != pd.Timestamp(plan["later_start"])
            or pd.Timestamp(later["end_date"]) != pd.Timestamp(plan["end"])):
        raise ExperimentBlocked("inputs_changed", "The engine did not use the declared inputs, dates or costs.")
    feed = {"symbol": result.get("candle_symbol"), "source": result.get("data_source")}
    if plan["source"] == "local":
        matches = plan_digest(feed) == plan["feed_digest"]
    else:
        matches = feed == {"symbol": MARKET, "source": "synthetic"}
    if not matches:
        raise ExperimentBlocked("inputs_changed", "The candle source changed.")
    if "declaration" in plan:
        try:
            return creation_experiment.verify_split_receipt(
                result, candles, contract=contract, market=MARKET, decisions=strategy_checks._decisions,
                start=pd.Timestamp(plan["start"]),
                later=pd.Timestamp(plan["later_start"]), end=pd.Timestamp(plan["end"]),
            )
        except ValueError as exc:
            raise ExperimentBlocked("inputs_changed", str(exc)) from exc
    return None


def _diagnostic(value: dict) -> bool:
    """Only the bounded baseline observations emitted by the paired helper may be replayed."""
    if not isinstance(value, dict) or type(value.get("n_days")) is not int or value["n_days"] < 0:
        return False
    fields = set(value) - {"n_days"}
    if fields == {"alpha_pct", "alpha_t", "alpha_se_pct"}:
        return all(value[k] is None or (type(value[k]) in (int, float) and math.isfinite(value[k])) for k in fields)
    return any(fields == {k} and isinstance(value[k], str) and 0 < len(value[k]) <= 256
               for k in ("measurement_error", "insufficient_reason"))


def _receipt(digest: str, index: int, measurement: dict) -> dict:
    scenario, _, leg = _ORDER[index]
    identity = {"plan_digest": digest, "scenario": scenario, "leg": leg}
    preview_id = preview_fingerprint("mission_entry_filter", identity)
    early, later = _slice(measurement.get("early")), _slice(measurement.get("later"))
    body = {"preview_id": preview_id, **identity, "early": early, "later": later}
    if "facts" in measurement:
        body["facts"] = strategy_checks.validate(measurement["facts"], later, normal=scenario == "normal")
    if scenario == "normal" and later["net_pct"] is not None:
        diagnostic = measurement.get("later_vs_market_and_trend")
        if not _diagnostic(diagnostic):
            raise ExperimentBlocked("implementation_defect", "The normal-cost preview is missing its baseline.")
        body["later_vs_market_and_trend"] = diagnostic
    if not preview_id:
        raise ExperimentBlocked("implementation_defect", "Could not identify the preview.")
    return {**body, "receipt_digest": plan_digest(body)}


def _restore(completed: list[dict], digest: str, *, plan: dict | None = None) -> dict[tuple[str, str], dict]:
    """Trust only an ordered prefix from the service's private, immutable evidence rows."""
    invalid = ExperimentBlocked("inputs_changed", "The prior preview receipts do not match the frozen comparison.")
    if not isinstance(completed, list) or len(completed) > len(_ORDER):
        raise invalid
    # Historical Phase 1 reports predate the split. Never infer closes from
    # their record count. New runs in either pilot use the same sample floor.
    declared = "declaration" in plan if plan is not None else None
    separate_open = (declared or plan.get("sample_basis") == "closed_trades") if plan is not None else None
    cache = {}
    for index, saved in enumerate(completed):
        if not isinstance(saved, dict) or saved != _receipt(digest, index, saved):
            raise invalid
        if separate_open is None:
            separate_open = "marked_open" in saved["early"]
            declared = "facts" in saved
        if any(("marked_open" in saved[part]) != separate_open for part in ("early", "later")):
            raise invalid
        if declared:
            if not separate_open or "facts" not in saved:
                raise ExperimentBlocked("preview_unknown", "The declared timing and concentration receipts are missing.")
            if plan is not None:
                strategy_checks.check_window(saved, plan)
        elif "facts" in saved:
            raise invalid
        cache[saved["scenario"], saved["leg"]] = {
            key: saved[key] for key in ("early", "later", "later_vs_market_and_trend") if key in saved
        }
    return cache


def verify_previews(completed: list[dict], digest: str) -> None:
    """Require the same verified ordered prefix at storage, replay and publication."""
    _restore(completed, digest)


def report_from_receipts(plan: dict, completed: list[dict], digest: str) -> dict:
    """Derive the entire operator answer from its bound measurements, including diagnostics."""
    if len(completed) != len(_ORDER):
        raise ExperimentBlocked("preview_unknown", "All four paired preview receipts are required.")
    cache = _restore(completed, digest, plan=plan)
    measurements = {
        scenario: creation_experiment.compare_legs({leg: cache[scenario, leg] for leg in _LEGS})
        for scenario, _ in _SCENARIOS
    }
    primary = measurements["normal"]
    outcome = classify(primary["proposed"]["later"], primary["control"]["later"])
    if "declaration" in plan and any(item["facts"]["first_affected_bar"] for item in completed):
        outcome.update(conclusion="untested", reason="timing_defect",
                       summary="Signals or entry fills failed the timing checks. The comparison is invalid.")
    if plan["source"] == "synthetic":
        outcome["summary"] = "Synthetic demo. " + outcome["summary"]
    return {
        **outcome, "measurements": measurements, "previews": completed, "preview_trials": len(_LEGS),
        "simulation_count": len(completed), "selection_end": plan["cutoff"], "source": plan["source"],
    }


def verify_policy(plan: dict) -> None:
    """Re-read the local research window and settings. Never load candle data in a writer."""
    request = {k: plan[k] for k in ("market", "timeframe", "source", "as_of")}
    if any(plan.get(k) != value for k, value in resolve_inputs(**request).items()):
        raise ExperimentBlocked("inputs_changed", "The permitted dates, cutoff or costs changed.")


def _reconstruct(plan: dict, expected_digest: str) -> tuple[dict, pd.DataFrame]:
    keys = ("market", "timeframe", "source", "as_of")
    if not isinstance(plan, dict) or not all(k in plan for k in keys) or plan_digest(plan) != expected_digest:
        raise ExperimentBlocked("inputs_changed", "The frozen declaration could not be verified.")
    # A later change may have widened the research calendar. Recheck the
    # declaration before loading anything outside the originally approved dates.
    current = _manifest(**{k: plan[k] for k in keys})
    current["data_digest"] = plan.get("data_digest")
    if current["source"] == "local":
        if not isinstance(plan.get("feed_digest"), str):
            raise ExperimentBlocked("inputs_changed", "The local candle source was not frozen. Review a new revision.")
        current["feed_digest"] = plan["feed_digest"]
    # Authority verifies the IDs against the private history in the same
    # transaction as each new trial. No receipt content is passed to the engine.
    current["prior_evidence_ids"] = plan.get("prior_evidence_ids")
    if "declaration" in plan:
        from forven.research_missions.declarations import declare

        if "registered_sources" in plan:
            # Rechecked through the owning SQLite transaction at every preview.
            current["registered_sources"] = plan["registered_sources"]
            current["registration_digest"] = plan["registration_digest"]
        current["declaration"] = declare(current)
    if plan_digest(current) != expected_digest:
        raise ExperimentBlocked("inputs_changed", "The declared rule, data, cutoff or costs changed. Review a new revision.")
    candles = load_inputs(current)
    if any(current[k] != v for k, v in _input_digests(current, candles).items()):
        raise ExperimentBlocked("inputs_changed", "The pinned candles, feed or funding changed. Review a new revision.")
    return current, candles


def revalidate(plan: dict, *, expected_digest: str) -> None:
    """Fail closed if a deferred result no longer matches the permitted data or code."""
    _reconstruct(plan, expected_digest)


def execute(
    plan: dict, *, expected_digest: str, boundary: Callable[[], None],
    record_preview: Callable[[dict], None] | None = None,
    completed: list[dict] | None = None,
) -> dict:
    """Reconstruct the declaration, then check the lease immediately before each real trial."""
    from forven.strategies.backtest import backtest_strategy

    plan, candles = _reconstruct(plan, expected_digest)
    request = {k: plan[k] for k in ("market", "timeframe", "source", "as_of")}
    previews = [] if completed is None else deepcopy(completed)
    cache = _restore(previews, expected_digest, plan=plan)
    rules = {"proposed": plan["params"], "control": plan["control_params"]}
    facts: dict[str, dict] = {}

    def simulate(**kwargs: Any) -> dict:
        if len(previews) >= len(_ORDER):
            raise ExperimentBlocked("implementation_defect", "The comparison requested an undeclared variant.")
        _, multiplier, leg = _ORDER[len(previews)]
        expected = {
            "strategy_id": "entry-filter-preview", "strategy_type": "rule_engine", "params": rules[leg],
            "asset": MARKET, "timeframe": TIMEFRAME, "trade_mode": "both", "regime_gate": False, "leverage": 1.,
            "start_date": plan["start"], "end_date": plan["end"], "as_of": plan["as_of"],
            "fee_bps": plan["fee_bps"] * multiplier, "slippage_bps": plan["slippage_bps"] * multiplier,
            "offline_example": True, "sync_strategy_state": False, "persist_legacy_run": False,
        }
        submitted = {k: v for k, v in kwargs.items() if k != "candles_df"}
        if (plan_digest(submitted) != plan_digest(expected)
                or any(plan[k] != v for k, v in _input_digests(plan, kwargs["candles_df"]).items())
                or rule_digest() != plan["rule_digest"]
                or any(plan[key] != value for key, value in resolve_inputs(**request).items())):
            raise ExperimentBlocked("inputs_changed", "The declared inputs changed between previews.")
        boundary()
        check_work_budget()
        try:
            result = backtest_strategy(**kwargs, initial_capital=plan["initial_capital"])
            mismatch = _verify(result, plan, rules[leg], multiplier, candles)
            if "declaration" in plan:
                facts[leg] = strategy_checks.observe(
                    candles, rules[leg], result, plan, normal=multiplier == 1, fill_mismatch=mismatch,
                )
        except (ExperimentBlocked, WorkDeadlineExceeded):
            raise
        except Exception as exc:
            raise ExperimentBlocked("implementation_defect", "Could not verify the paired preview and its costs.") from exc
        return result

    def record(scenario: str, leg: str, measurement: dict) -> None:
        if "declaration" in plan:
            measurement = {**measurement, "facts": facts.pop(leg)}
        receipt = _receipt(expected_digest, len(previews), measurement)
        if scenario != receipt["scenario"] or leg != receipt["leg"]:
            raise ExperimentBlocked("implementation_defect", "An undeclared comparison was measured.")
        previews.append(receipt)
        if record_preview is not None:
            record_preview(deepcopy(receipt))

    try:
        with local_market_replay():
            measurements = creation_experiment.market_test(
                MARKET, TIMEFRAME, rules, "both", plan["as_of"], candles=candles, required=set(), simulate=simulate,
                start=pd.Timestamp(plan["start"]), end=pd.Timestamp(plan["end"]), step=STEP,
                fee=plan["fee_bps"], slippage=plan["slippage_bps"], leverage=1.,
                completed=cache, record_measurement=record, separate_open=True,
            )
        report = report_from_receipts(plan, previews, expected_digest)
        if plan_digest(measurements) != plan_digest(report["measurements"]):
            raise ValueError
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise ExperimentBlocked("implementation_defect", "The paired comparison could not be verified.") from exc
    revalidate(plan, expected_digest=expected_digest)
    return report
