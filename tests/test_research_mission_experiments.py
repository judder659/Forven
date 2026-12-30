"""Directed comparisons use the normal engine on selection data only."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from forven import creation_experiment, research_contract
from forven.db import get_db
from forven.research_missions import declarations
from forven.research_missions import experiment_inputs as inputs
from forven.research_missions import experiments as exp
from forven.strategies import backtest, candidate_checks
from forven.strategies.builtin.rule_engine import RuleEngineStrategy
from tests.test_data_next_readiness import _ohlcv, _stream
from tests.test_data_next_readiness import consumer_index as consumer_index
from tests.test_data_next_readiness import lake_root as lake_root

REQUEST = {"market": "BTC/USDT", "timeframe": "4h", "source": "synthetic", "as_of": "2026-12-29T00:00:00+00:00"}
LOCAL = {**REQUEST, "source": "local"}


def _forbid(*args: Any, **kwargs: Any) -> None:
    pytest.fail("unexpected access outside this comparison")


def _counts() -> tuple[int, ...]:
    with get_db() as db:
        return tuple(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in (
            "strategies", "backtest_runs", "backtest_results", "agent_tasks", "agent_model_calls",
        ))


def test_shared_reference_and_directional_controls() -> None:
    proposed = {"trades": 42, "net_pct": .8}
    control = {"trades": 45, "net_pct": 1.1}
    negative = exp.classify(proposed, control)
    assert (negative["conclusion"], negative["difference_pp"]) == ("contradicted", -.3)
    assert exp.classify(proposed, proposed)["conclusion"] == "contradicted"
    positive = exp.classify({**control, "trades": 30}, proposed)
    assert (positive["conclusion"], positive["difference_pp"]) == ("supported_in_scope", .3)
    for count in (0, 12, 29):
        small = {"trades": count, "net_pct": 2. if count else None}
        assert exp.classify(proposed, small)["conclusion"] == exp.classify(small, control)["conclusion"] == "inconclusive"


@pytest.mark.parametrize("trades,net", [(1, None), (True, 0), (-1, 1), (30, True), (0, 0.), (42, float("nan"))])
def test_missing_or_invalid_comparison_is_untested(trades: Any, net: Any) -> None:
    with pytest.raises(exp.ExperimentBlocked):
        exp.classify({"trades": trades, "net_pct": net}, {"trades": 45, "net_pct": 1.1})


def test_rule_is_causal_and_only_removes_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("forven.api_core.get_settings", _forbid)
    monkeypatch.setattr(backtest, "load_backtest_candles", _forbid)
    assert len(exp.rule_digest()) == 64
    proposed, control = exp._rules()
    removed = deepcopy(proposed)
    for side in ("entry_long", "entry_short"):
        assert removed["spec"][side]["conditions"].pop() == {"left": "probe_activity", "op": "==", "right": 1}
    assert removed == control
    bars = inputs._synthetic(pd.date_range("2020-01-01", periods=1000, freq="4h", tz="UTC"), REQUEST["as_of"])
    close = bars.close
    prior = close.shift()
    trend = prior - prior.shift(42)
    sideways = (prior - prior.shift(12)).abs() <= .5 * prior.diff().abs().rolling(12).sum()
    activity = bars.volume > bars.volume.shift().rolling(42).quantile(.75)
    for rule, extra in ((proposed, activity), (control, True)):
        engine = RuleEngineStrategy("directed-comparison", params=rule)
        signals = engine.generate_signals(bars)
        truncated = engine.generate_signals(bars.iloc[:650])
        for key, sign in (("long_entries", 1), ("short_entries", -1)):
            turn = (trend * sign > 0) & (prior.diff(3) * sign < 0) & (close.diff() * sign > 0)
            actual = getattr(signals, key)
            assert actual.iloc[210:].any()
            assert actual.iloc[210:].equals((turn & sideways & extra).iloc[210:])
            assert actual.iloc[:650].equals(getattr(truncated, key))


def test_bad_generated_control_cannot_be_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    original = creation_experiment.without_entry_filter

    def wrong(spec: dict) -> tuple[dict, str]:
        control, mode = original(spec)
        control["entry_long"]["conditions"].pop()
        return control, mode

    monkeypatch.setattr(creation_experiment, "without_entry_filter", wrong)
    monkeypatch.setattr(exp, "load_inputs", _forbid)
    with pytest.raises(exp.ExperimentBlocked, match="isolate just the volume"):
        exp.prepare(**REQUEST)


def test_synthetic_demo_uses_real_kernel_and_receipts(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = _counts()
    monkeypatch.setattr(backtest, "load_backtest_candles", _forbid)
    monkeypatch.setattr("forven.data.get_dataset_source", _forbid)
    monkeypatch.setattr(candidate_checks, "candidate_window", _forbid)
    monkeypatch.setattr("forven.research_holdout.unsealed", _forbid)
    run = backtest.backtest_strategy
    calls, receipts = [], []

    def capture(**kwargs: Any) -> dict:
        assert calls[-1] == "boundary"
        assert kwargs["offline_example"] and not kwargs["persist_legacy_run"] and not kwargs["sync_strategy_state"]
        assert kwargs["initial_capital"] == plan["initial_capital"]
        assert kwargs["candles_df"].attrs["forven_candle_source"]["venue"] == "synthetic"
        calls.append((kwargs["fee_bps"], kwargs["slippage_bps"]))
        return run(**kwargs)

    monkeypatch.setattr(backtest, "backtest_strategy", capture)
    plan = exp.prepare(**REQUEST)
    assert not calls and plan["rule_digest"] == exp.rule_digest()
    digest = exp.plan_digest(plan)
    assert exp.plan_digest(json.loads(json.dumps(plan, sort_keys=True, allow_nan=False))) == digest

    class Paused(Exception):
        pass

    def pause_on_next_launch() -> None:
        if len(receipts) == 2:
            raise Paused
        calls.append("boundary")

    with pytest.raises(Paused):
        exp.execute(plan, expected_digest=digest, boundary=pause_on_next_launch, record_preview=receipts.append)
    saved = json.loads(json.dumps(receipts, allow_nan=False))
    assert len(saved) == 2 and all("later_vs_market_and_trend" in receipt for receipt in saved)
    report = exp.execute(
        plan, expected_digest=digest, boundary=lambda: calls.append("boundary"), record_preview=receipts.append,
        completed=saved,
    )
    assert saved == receipts[:2]
    assert exp.plan_digest(plan) == digest
    assert report["summary"].startswith("Synthetic demo.")
    assert report["conclusion"] == "contradicted"
    assert plan["sample_basis"] == "closed_trades"
    assert [report[leg]["trades"] for leg in ("proposed", "control")] == [32, 80]
    assert [report[leg]["marked_open"] for leg in ("proposed", "control")] == [1, 1]
    assert report["difference_pp"] < 0
    assert report["source"] == "synthetic" and report["selection_end"] == plan["cutoff"]
    assert report["simulation_count"] == 4 and report["preview_trials"] == 2
    assert report["previews"] == receipts and len({p["preview_id"] for p in receipts}) == 4
    assert [(p["scenario"], p["leg"]) for p in receipts] == [
        (scenario, leg) for scenario in ("normal", "double_cost") for leg in ("proposed", "control")
    ]
    assert calls[1::2] == [(4.5, 2.), (4.5, 2.), (9., 4.), (9., 4.)]
    for preview in receipts:
        for period in ("early", "later"):
            assert preview[period] == report["measurements"][preview["scenario"]][preview["leg"]][period]
    assert len(json.dumps(report, allow_nan=False)) < 8192
    assert exp.execute(plan, expected_digest=digest, boundary=_forbid,
                       completed=receipts, record_preview=_forbid) == report
    assert _counts() == before


@pytest.mark.parametrize("declared", [False, True])
def test_local_canonical_window_with_real_funding_and_no_signals(
    lake_root: Path, monkeypatch: pytest.MonkeyPatch, declared: bool,
) -> None:
    monkeypatch.setattr("forven.research_holdout.unsealed", _forbid)
    monkeypatch.setattr("forven.market_data.fetch_market_candles", _forbid)
    monkeypatch.setattr("forven.market_data.fetch_binance_funding_series", _forbid)
    monkeypatch.setattr(research_contract, "research_holdout_settings", lambda: {"roll": "manual", "cutoff": "2026-01-01"})
    first = pd.Timestamp("2018-01-01", tz="UTC")
    last = pd.Timestamp("2026-01-01", tz="UTC") - inputs.STEP
    _ohlcv(lake_root, "BTC-USDT", "4h", first, last, freq="4h")
    _stream(lake_root, "funding/BTC-USDT/history.parquet", "funding_rate", first, last, freq="8h", value=.00008)
    before = _counts()
    plan = exp.prepare(**LOCAL)
    if declared:
        plan["declaration"] = declarations.declare(plan)
    assert plan["source"] == "local" and plan["demo_seed"] is None
    assert pd.Timestamp(plan["cutoff"]) <= pd.Timestamp(plan["protected_cutoff"])
    assert pd.Timestamp(plan["end"]) + inputs.STEP == pd.Timestamp(plan["cutoff"])
    report = exp.execute(plan, expected_digest=exp.plan_digest(plan), boundary=lambda: None)
    assert report["conclusion"] == "inconclusive" and report["difference_pp"] is None
    expected = {"trades": 0, "marked_open": 0, "net_pct": None}
    assert report["proposed"] == report["control"] == expected
    assert _counts() == before
    # The same bars with a changed dataset label are no longer the declared feed.
    with monkeypatch.context() as alternate:
        alternate.setattr("forven.data.get_dataset_source", lambda *_: "replacement")
        renamed = exp.prepare(**LOCAL)
        assert renamed["data_digest"] == plan["data_digest"] and renamed["feed_digest"] != plan["feed_digest"]
        with pytest.raises(exp.ExperimentBlocked, match="feed"):
            exp.revalidate(plan, expected_digest=exp.plan_digest(plan))
        with pytest.raises(exp.ExperimentBlocked, match="feed"):
            exp.execute(plan, expected_digest=exp.plan_digest(plan), boundary=_forbid, completed=report["previews"])
    # Changing only the paid funding stream is a material input change.
    _stream(lake_root, "funding/BTC-USDT/history.parquet", "funding_rate", first, last, freq="8h", value=.00009)
    with pytest.raises(exp.ExperimentBlocked, match="changed"):
        exp.execute(plan, expected_digest=exp.plan_digest(plan), boundary=_forbid, completed=report["previews"])


def test_bad_holdout_blocks_local_before_candles(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(research_contract, "research_holdout_settings", lambda: {"roll": "manual", "cutoff": "broken"})
    monkeypatch.setattr(backtest, "load_backtest_candles", _forbid)
    with pytest.raises(exp.ExperimentBlocked) as caught:
        exp.prepare(**LOCAL)
    assert caught.value.code == "policy_changed"


def test_missing_data_cannot_fall_back_to_demo(lake_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inputs, "_synthetic", _forbid)
    monkeypatch.setattr(backtest, "backtest_strategy", _forbid)
    with pytest.raises(exp.ExperimentBlocked) as caught:
        exp.prepare(**LOCAL)
    assert caught.value.code == "data_gap"
    assert str(lake_root) not in str(caught.value)


def test_both_seals_checked_before_attempted_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(research_contract, "research_holdout_settings", lambda: {"enabled": True})
    monkeypatch.setattr(candidate_checks, "candidate_window", lambda *a, **k: {
        "start_date": "2023-05-01T00:00:00Z", "end_date": "2024-06-01T00:00:00Z",
    })
    monkeypatch.setattr(backtest, "load_backtest_candles", _forbid)
    for test_current in (True, False):
        def seal(settings: dict, now: Any = None) -> pd.Timestamp:
            restrictive = (now is None) == test_current
            return pd.Timestamp("2024-06-01" if restrictive else "2025-01-01", tz="UTC")

        monkeypatch.setattr("forven.research_holdout.protected_cutoff", seal)
        with pytest.raises(exp.ExperimentBlocked, match="selection period"):
            exp.prepare(**LOCAL)


def test_execution_refuses_mutated_plan_even_if_rehashed(forven_db: Path) -> None:
    plan = exp.prepare(**REQUEST)
    digest = exp.plan_digest(plan)
    plan["control_params"]["execution_profile"]["time_stop_bars"] += 1
    for attempted in (digest, exp.plan_digest(plan)):
        with pytest.raises(exp.ExperimentBlocked) as caught:
            exp.execute(plan, expected_digest=attempted, boundary=_forbid)
        assert caught.value.code == "inputs_changed"


def test_changed_declaration_rejected_before_new_reads(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pinned = "2026-12-29T00:00:00.000000+00:00"
    plan = exp.prepare(**{**REQUEST, "as_of": pinned})
    assert plan["as_of"] == pinned
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {"backtest_fee_bps": 10.})
    monkeypatch.setattr(exp, "load_inputs", _forbid)
    with pytest.raises(exp.ExperimentBlocked, match="costs changed"):
        exp.revalidate(plan, expected_digest=exp.plan_digest(plan))


@pytest.mark.parametrize("key", ["sync_strategy_state", "persist_legacy_run", "offline_example"])
def test_unsafe_kernel_request_fails_before_dispatch(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, key: str,
) -> None:
    plan = exp.prepare(**REQUEST)
    original = creation_experiment.market_test

    def altered(*args: Any, **kwargs: Any) -> dict:
        simulate = kwargs["simulate"]

        def inject(**run: Any) -> dict:
            run[key] = not run[key]
            return simulate(**run)

        return original(*args, **{**kwargs, "simulate": inject})

    monkeypatch.setattr(creation_experiment, "market_test", altered)
    monkeypatch.setattr(backtest, "backtest_strategy", _forbid)
    with pytest.raises(exp.ExperimentBlocked) as result:
        exp.execute(plan, expected_digest=exp.plan_digest(plan), boundary=_forbid)
    assert result.value.code == "inputs_changed"


def test_no_work_until_all_persisted_receipts_verified(forven_db: Path) -> None:
    plan = exp.prepare(**REQUEST)
    digest = exp.plan_digest(plan)
    legacy = {key: {"trades": 0, "net_pct": None} for key in ("early", "later")}
    old = exp._receipt(digest, 0, legacy)
    exp.verify_previews([old], digest)  # Historical records remain readable.
    zeros = {key: {"trades": 0, "marked_open": 0, "net_pct": None} for key in ("early", "later")}
    first, second = (exp._receipt(digest, index, zeros) for index in range(2))
    damaged = [
        [old], [old, second], [second], [first, first], [first, second, first], [first] * 5,
        [first, {**second, "preview_id": first["preview_id"]}],
        [{**first, "scenario": "double_cost"}], [{**first, "leg": "control"}],
        [{**first, "plan_digest": "x" * 64}], [{**first, "receipt_digest": "y" * 64}],
        [{**first, "early": {"trades": 42, "net_pct": 1.1}}],
        [{**first, "later": {"trades": 1, "net_pct": float("nan")}}],
        [{**first, "unknown": []}], [{**first, "later_vs_market_and_trend": {}}], [{}],
    ]
    for completed in damaged:
        with pytest.raises(exp.ExperimentBlocked):
            exp.execute(plan, expected_digest=digest, boundary=_forbid, completed=completed, record_preview=_forbid)


@pytest.mark.parametrize("change", [
    {"backtest_include_funding": False}, {"kernel_intrabar_resolution": True},
    {"backtest_fee_bps": -1}, {"backtest_slippage_bps": float("inf")}, {"backtest_fee_bps": False},
])
def test_invalid_costs_and_unapproved_feeds_block_before_read(
    monkeypatch: pytest.MonkeyPatch, change: dict,
) -> None:
    monkeypatch.setattr("forven.api_core.get_settings", lambda: change)
    monkeypatch.setattr(exp, "load_inputs", _forbid)
    with pytest.raises(exp.ExperimentBlocked) as caught:
        exp.prepare(**REQUEST)
    assert caught.value.code == "policy_changed"


def test_changed_settings_after_last_trial_block_publication(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = exp.prepare(**REQUEST)
    digest = exp.plan_digest(plan)
    zeros = {key: {"trades": 0, "marked_open": 0, "net_pct": None} for key in ("early", "later")}
    completed = [exp._receipt(digest, index, zeros) for index in range(3)]
    persisted = []

    def changed(receipt: dict) -> None:
        persisted.append(receipt)
        monkeypatch.setattr("forven.api_core.get_settings", lambda: {"backtest_fee_bps": 9.})

    with pytest.raises(exp.ExperimentBlocked, match="costs changed"):
        exp.execute(plan, expected_digest=digest, boundary=lambda: None, completed=completed, record_preview=changed)
    assert len(persisted) == 1 and persisted[0]["scenario"] == "double_cost" and persisted[0]["leg"] == "control"
