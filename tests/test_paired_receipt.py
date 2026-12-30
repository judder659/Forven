"""A matching execution contract cannot certify an inconsistent Phase 2 ledger."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from forven import creation_declaration, discovery, strategy_creation as creation
from forven.agents import tools_backtesting as tools
from forven.creation_experiment import assigned_prototype, verify_receipt
from forven.db import get_db, kv_get
from forven.research_missions import declarations, experiments
from forven.strategies import backtest, candidate_checks, execution_kernel, paired_receipt, sizing
from forven.strategies.base import DirectionalSignals
from forven.strategies.execution_contract import EXECUTION_WARMUP
from forven.strategies.funding import align_funding
from tests.test_creation_declaration import _declare, challenge as challenge
from tests.test_research_mission_experiments import REQUEST
from tests.test_research_mission_timing import declared as declared
from tests.test_strategy_discovery import END


def test_both_declarations_pin_the_repricing_code(monkeypatch: pytest.MonkeyPatch) -> None:
    scheduled = creation_declaration.code_digest()
    directed = experiments.rule_digest()
    read = Path.read_bytes

    def changed(path: Path) -> bytes:
        return read(path) + (b"# changed" if path.name == "paired_receipt.py" else b"")

    monkeypatch.setattr(Path, "read_bytes", changed)
    assert scheduled != creation_declaration.code_digest()
    assert directed != experiments.rule_digest()


@pytest.mark.parametrize("full_margin", [False, True])
def test_entry_checks_respect_existing_margin_gap_exits_and_intrabar_stops(full_margin: bool) -> None:
    """Opening exits release capital for re-entry, intrabar exits cannot."""
    warmup = EXECUTION_WARMUP
    dates = pd.date_range("2020-01-01", periods=warmup + 10, freq="4h", tz="UTC")
    frame = pd.DataFrame({
        "open": 100., "high": 100.5, "low": 99.5, "close": 100., "volume": 100., "funding_rate": .00001,
    }, index=dates)
    signals = DirectionalSignals.empty(dates)
    if full_margin:
        frame["high"], frame["low"] = 100.1, 99.9
        signals.long_entries.iloc[warmup] = True
        # The first short is unaffordable. The second can use the proceeds
        # from the long's opening exit at exactly the same timestamp.
        signals.short_entries.iloc[[warmup + 1, warmup + 6]] = True
    else:
        frame.loc[dates[warmup + 3], ["open", "low"]] = (96., 93.)
        # An already occupied side and a decision on the last bar cannot add fills.
        signals.long_entries.iloc[[warmup, warmup + 1, warmup + 2, warmup + 6, warmup + 9]] = True
        signals.short_entries.iloc[[warmup, warmup + 6]] = True
    params = assigned_prototype("range_break_activity")
    contract = {
        "initial_capital": 10000., "fee_bps": 4.5, "slippage_bps": 2., "warmup": warmup,
        "leverage": 1., "timeframe": "4h", "params": params, "trade_mode": "both",
    }
    costs = dict(round_trip_drag=execution_kernel.round_trip_drag(4.5, 2., 1.), leverage=1., trade_mode="both",
                 funding=backtest._build_funding_context(frame, 1., "4h"))
    book = execution_kernel.simulate(
        frame, signals, warmup, regimes=None, allowed_modes=("long", "short"), initial_capital=10000.,
        ec=sizing.normalize_execution_controls(params["execution_profile"]), **costs,
    )
    trades = execution_kernel.force_close(book, frame, **costs)
    if full_margin:
        assert len(trades) == 2 and trades[0]["size_fraction_raw"] == 1.
        assert trades[0]["exit_time"] == trades[1]["entry_time"]
    else:
        assert [(row["direction"], row["exit_reason"], row.get("exit_at_open")) for row in trades] == [
            ("long", "stop_loss", True), ("long", "stop_loss", False), ("short", "time_stop", True),
            ("long", "signal", None), ("short", "signal", None),
        ]
        assert trades[0]["exit_time"] == trades[1]["entry_time"] == trades[1]["exit_time"]
        assert trades[0]["funding_cost_pct_raw"] < 0 < trades[2]["funding_cost_pct_raw"]
        assert trades[1]["funding_cost_pct_raw"] == 0 and all(t["open_at_end"] for t in trades[-2:])
    curve = backtest._build_equity_curve_from_trades(trades, frame, 10000., timeframe="4h")

    def decisions(frame: pd.DataFrame, params: dict) -> dict[str, pd.Series]:
        return {"long_entries": signals.long_entries, "short_entries": signals.short_entries}

    net, mismatch = paired_receipt.verify_ledger(trades, frame, contract, decisions)
    assert mismatch is None and net == round(curve[-1]["equity"] / 10000. - 1, 5)
    with pytest.raises(ValueError):
        paired_receipt.verify_ledger([trades[1], trades[0], *trades[2:]], frame, contract, decisions)


def _funded(case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """Use true sub-bar accrual, including a rate change within each four-hour hold."""
    for market, frame in case["frames"].items():
        hours = pd.date_range(frame.index[0], frame.index[-1], freq="h")
        rates = pd.Series((hours.hour % 4 - 1.) * .0000125, index=hours)
        funding = align_funding(frame.index, rates, pd.Timedelta(hours=1))
        case["frames"][market] = frame.drop(columns="funding_rate").join(funding)
    monkeypatch.setattr("forven.data.get_dataset_source", lambda *a: "paper-fixture")


def test_reprice_both_ledgers_from_the_pinned_frame_without_another_preview(
    challenge: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _funded(challenge, monkeypatch)
    plan = _declare(challenge)
    experiment = plan.experiment
    inputs = candidate_checks.entry_filter_inputs(
        None, target=experiment.market, peer=experiment.peer, timeframe=experiment.timeframe,
        created=experiment.as_of, assigned=plan.study,
    )
    frames, _ = inputs.preflight()
    frame = frames["registration"]
    original, check = candidate_checks.check_declared_trades(experiment, frame)
    assert check.status == "ok" and original["data_source"] == "paper-fixture"

    def forbid(*args: Any, **kwargs: Any) -> None:
        pytest.fail("receipt validation cannot open another trial")

    monkeypatch.setattr(backtest, "backtest_strategy", forbid)
    monkeypatch.setattr(backtest, "load_backtest_candles", forbid)
    monkeypatch.setattr(backtest._kernel, "simulate", forbid)
    verify_receipt(experiment, original, 8, frame)
    with pytest.raises(ValueError):
        verify_receipt(experiment, original, 8)
    with pytest.raises(ValueError):
        verify_receipt(experiment, original, 8, frames[experiment.peer])
    changed = frame.copy()
    changed.iloc[0, 4] += 1
    with pytest.raises(ValueError):
        verify_receipt(experiment, original, 8, changed)

    def refuse(**fields: Any) -> None:
        with pytest.raises(ValueError, match="changed"):
            verify_receipt(experiment, {**original, **fields}, 8, frame)

    refuse(ok=False)
    metrics = original["metrics"]
    refuse(metrics={**metrics, "funding_applied": False})
    refuse(metrics={**metrics, "window_risk": {**metrics["window_risk"], "sharpe": 50.}})
    for name in ("equity_curve", "equity_curve_full"):
        curve = original[name]
        for amount in ("equity", "drawdown_equity", "initial_equity"):
            refuse(**{name: [*curve[:5], {**curve[5], amount: 1.}, *curve[6:]]})
    for name, ledger in (("in_sample", "is_trades"), ("out_of_sample", "trades")):
        trades = original[ledger]
        first = trades[0]
        assert first["funding_cost_pct_raw"] and first["cost_drag_pct"]
        refuse(**{ledger: [first, first, *trades[2:]]})
        refuse(**{ledger: [trades[1], first, *trades[2:]]})
        for amount in (
            "cost_drag_pct", "entry_drag_pct_raw", "funding_cost_pct_raw", "funding_cost_pct",
            "pnl_pct_raw", "pnl_pct", "pnl_usd", "margin_usd", "size_units", "size_fraction_raw",
            "equity_at_entry", "entry_price", "exit_price", "entry_bar", "bars_held", "leverage",
        ):
            refuse(**{ledger: [{**first, amount: first[amount] + 1}, *trades[1:]]})
        for flag in ("funding_applied", "funding_complete", "_funding_from_kernel"):
            refuse(**{ledger: [{**first, flag: False}, *trades[1:]]})
        for key in ("funding_cost_pct_raw", "funding_applied", "cost_drag_pct", "pnl_usd"):
            refuse(**{ledger: [{k: v for k, v in first.items() if k != key}, *trades[1:]]})
        for key, value in (("funding_applied", False), ("funding_complete", False),
                           ("total_return_pct", 100.), ("total_trades", len(trades) + 1), ("gross_profit", 5.)):
            refuse(metrics={**metrics, name: {**metrics[name], key: value}})


@pytest.mark.parametrize("attempt", [1, 7, 9])
def test_actual_cost_omission_stops_before_another_scheduled_preview_or_registration(
    challenge: dict, monkeypatch: pytest.MonkeyPatch, attempt: int,
) -> None:
    _funded(challenge, monkeypatch)
    plan = _declare(challenge)
    run = backtest.backtest_strategy
    calls = []

    def no_drag(**kwargs: Any) -> dict:
        calls.append(kwargs["asset"])
        if len(calls) == attempt:
            monkeypatch.setattr(backtest._kernel, "round_trip_drag", lambda *a: 0.)
        return run(**kwargs)

    monkeypatch.setattr(backtest, "backtest_strategy", no_drag)
    report = json.loads(tools._tool_run_backtest(challenge["request"]))
    request = dict(
        hypothesis_id=plan.hypothesis_id, kind="rule_engine", params=plan.experiment.params,
        market=plan.market, timeframe="4h", parent_strategy_id=None, stage="quick_screen",
    )
    if attempt == 9:
        assert report["ok"]
        with pytest.raises(ValueError, match="costs"):
            creation.verify_challenge_registration(challenge["ref"], **request)
        saved = kv_get(plan.key)["registration_preview"]
        assert saved["state"] == "incomplete" and "strategy_id" not in saved
    else:
        assert not report["ok"] and "costs" in report["markets"][calls[-1]]["unavailable"]
        saved = kv_get(plan.key)["measurement"]
        assert saved["state"] == "incomplete" and len(saved["completed_legs"]) == attempt - 1
    with pytest.raises(ValueError):
        creation.verify_challenge_registration(challenge["ref"], **request)
    assert len(calls) == attempt
    with get_db() as conn:
        assert not conn.execute("SELECT 1 FROM strategies").fetchone()


def test_each_partition_can_independently_have_no_trades(challenge: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _funded(challenge, monkeypatch)
    split = END - discovery.FIT + int((discovery.FIT // discovery.BAR) * .7) * discovery.BAR
    challenge["frames"][challenge["target"]].loc[:split, "volume"] = 100.
    challenge["frames"][challenge["peer"]].loc[split:, "volume"] = 100.
    plan = _declare(challenge)
    report = json.loads(tools._tool_run_backtest(challenge["request"]))
    assert report["ok"]
    for market, empty, active in ((plan.market, "early", "later"), (plan.experiment.peer, "later", "early")):
        for scenario in ("normal", "double_cost"):
            proposed = report["markets"][market][scenario]["proposed"]
            assert proposed[empty] == {"trades": 0, "marked_open": 0, "net_pct": None}
            assert proposed[active]["trades"] and proposed[active]["net_pct"] is not None


@pytest.mark.parametrize("fault", ["advanced", "copied_filter", "missing_registration"])
def test_scheduled_entry_decisions_match_the_frozen_variant(
    challenge: dict, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    plan = _declare(challenge)
    simulate = execution_kernel.simulate
    calls = []

    def changed(
        frame: pd.DataFrame, signals: DirectionalSignals, warmup: int, leverage: float, **kwargs: Any,
    ) -> execution_kernel.KernelResult:
        calls.append(kwargs["round_trip_drag"])
        if fault == "advanced":
            signals.long_entries = signals.long_entries.shift(-1, fill_value=False)
            signals.short_entries = signals.short_entries.shift(-1, fill_value=False)
        elif fault == "copied_filter" and len(calls) in (3, 4):
            activity = frame.volume > frame.volume.shift(1).rolling(42).quantile(.75)
            signals.long_entries &= activity
            signals.short_entries &= activity
        elif fault == "missing_registration" and len(calls) > 16:
            signals = DirectionalSignals.empty(frame.index)
        return simulate(frame, signals, warmup, leverage, **kwargs)

    monkeypatch.setattr(execution_kernel, "simulate", changed)
    report = json.loads(tools._tool_run_backtest(challenge["request"]))
    if fault == "missing_registration":
        assert report["ok"] and len(calls) == 16
        with pytest.raises(ValueError, match="entry fills changed"):
            creation.verify_challenge_registration(
                challenge["ref"], hypothesis_id=plan.hypothesis_id, kind="rule_engine", params=plan.experiment.params,
                market=plan.market, timeframe="4h", parent_strategy_id=None, stage="quick_screen",
            )
        assert len(calls) == 18 and kv_get(plan.key)["registration_preview"]["state"] == "incomplete"
    else:
        assert not report["ok"] and "entry fills changed" in report["markets"][plan.market]["unavailable"]
        saved = kv_get(plan.key)["measurement"]
        assert saved["state"] == "incomplete" and len(saved["completed_legs"]) == (1 if fault == "copied_filter" else 0)
        assert len(calls) == (4 if fault == "copied_filter" else 2)
        assert creation.declared_registration_error(challenge["ref"], plan.hypothesis_id)


def test_matching_control_fills_are_valid_when_the_filter_excludes_nothing(challenge: dict) -> None:
    for frame in challenge["frames"].values():
        frame.loc[frame["close"] == 102., "volume"] = 200.
    plan = _declare(challenge)
    report = json.loads(tools._tool_run_backtest(challenge["request"]))
    assert report["ok"]
    for market in (plan.market, plan.experiment.peer):
        normal = report["markets"][market]["normal"]
        assert normal["control"]["later"]["trades"] and normal["control"] == normal["proposed"]


@pytest.mark.parametrize("fault", [
    "drag", "funding", "sizing", "source", "same_bar", "equity", "worker_curve", "early_return", "duplicate", "failed",
])
def test_directed_comparison_refuses_unreconciled_engine_results(
    declared: dict, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    run = backtest.backtest_strategy
    receipts, calls = [], []
    if fault == "drag":
        monkeypatch.setattr(backtest._kernel, "round_trip_drag", lambda *a: 0.)
    elif fault == "funding":
        # The ledger and summaries still claim funding was applied in full.
        monkeypatch.setattr(backtest._kernel, "_accrue_funding_gross", lambda *a: (0., True))
    elif fault == "sizing":
        simulate = backtest._kernel.simulate

        def wrong_size(*args: Any, **kwargs: Any) -> backtest._kernel.KernelResult:
            kwargs["ec"] = {**kwargs["ec"], "risk_per_trade": .001}
            return simulate(*args, **kwargs)

        monkeypatch.setattr(backtest._kernel, "simulate", wrong_size)
    elif fault == "worker_curve":
        score = backtest._score_backtest_legs

        def wrong_curve(*args: Any, **kwargs: Any) -> dict:
            result = score(*args, **kwargs)
            result["oos_equity_curve"][5]["equity"] = 1.
            return result

        monkeypatch.setattr(backtest, "_score_backtest_legs", wrong_curve)

    def damaged(**kwargs: Any) -> dict:
        calls.append(kwargs["fee_bps"])
        result = run(**kwargs)
        if fault == "source":
            result["data_source"] = result["metrics"]["data_source"] = "different-feed"
        elif fault == "same_bar":
            trade = result["is_trades"][0]
            stamp = pd.Timestamp(trade["entry_time"]) - discovery.BAR
            trade.update(entry_time=str(stamp), entry_bar=trade["entry_bar"] - 1,
                         entry_price=kwargs["candles_df"].at[stamp, "open"])
        elif fault == "equity":
            result["equity_curve"][5]["equity"] = 1.
        elif fault == "early_return":
            result["metrics"]["in_sample"]["total_return_pct"] = 10.
        elif fault == "duplicate":
            result["trades"][1] = dict(result["trades"][0])
        elif fault == "failed":
            result["ok"] = False
        return result

    monkeypatch.setattr(backtest, "backtest_strategy", damaged)
    with pytest.raises(experiments.ExperimentBlocked) as caught:
        experiments.execute(declared, expected_digest=experiments.plan_digest(declared),
                            boundary=lambda: None, record_preview=receipts.append)
    assert caught.value.code == "inputs_changed" and len(calls) == 1 and not receipts


def test_declared_zero_fees_are_valid_with_nonzero_funding(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {"backtest_fee_bps": 0., "backtest_slippage_bps": 0.})
    plan = experiments.prepare(**REQUEST)
    plan["declaration"] = declarations.declare(plan)
    report = experiments.execute(plan, expected_digest=experiments.plan_digest(plan), boundary=lambda: None)
    assert report["simulation_count"] == 4
    for leg in ("proposed", "control"):
        for period in ("early", "later"):
            assert report["measurements"]["normal"][leg][period] == report["measurements"]["double_cost"][leg][period]
