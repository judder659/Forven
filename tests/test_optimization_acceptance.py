"""Phase 1 tests for the optimizer-param acceptance chokepoint.

Proves the invariant: no optimizer path mutates strategies.params unless the
candidate beats the current baseline out-of-sample, and the write happens only
after that decision (never speculatively). Covers the gate logic directly
(mocked walk_forward) and the two real apply paths (gauntlet + evolution).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from forven.strategies.optimization_acceptance import (
    apply_optimized_params_if_accepted,
    evaluate_optimization_candidate,
)

_OK_OPT = {
    "status": "succeeded", "validated": True, "wfa_verdict": "PASS", "holdout_applied": True,
    "selection_window": {"start": "2024-01-01", "end": "2024-06-30"},
    "validation_window": {"start": "2024-07-01", "end": "2024-08-30", "bars": 1440},
    "as_of": "2024-08-31", "fee_bps": 5., "slippage_bps": 3., "initial_capital": 10000.,
    "validation_dataset_fingerprint": "fixture-dataset",
}


def _wfa(fold_sharpes, *, pf=2.0, dd=0.10, trades=40, verdict="PASS"):
    """Build a walk_forward-shaped result with the keys the gate reads."""
    splits = [
        {
            "split": i, "oos_bars": 24,
            "date_range": {"split_at": f"2024-08-{i:02}T00:00:00Z", "end": f"2024-08-{i:02}T23:00:00Z"},
            "out_of_sample": {"sharpe": s, "profit_factor": pf, "max_drawdown_pct": dd, "total_trades": trades},
        }
        for i, s in enumerate(fold_sharpes, start=1)
    ]
    return {
        "dataset_fingerprint": "fixture-dataset",
        "splits": splits,
        "aggregate_oos": {
            "sharpe": sum(fold_sharpes) / len(fold_sharpes),
            "profit_factor": pf,
            "max_drawdown_pct": dd,
            "total_trades": trades,
            "total_return_pct": .04,
        },
        "verdict": verdict,
    }


def _patch_walk_forward(baseline, candidate):
    """Patch walk_forward to return baseline first (current params), then candidate."""
    mock = MagicMock(side_effect=[baseline, candidate])
    return patch("forven.strategies.backtest.walk_forward", mock), mock


# ---------------------------------------------------------------------------
# Gate logic (mocked walk_forward)
# ---------------------------------------------------------------------------

def test_candidate_accepted_when_beats_baseline_oos():
    ctx, mock = _patch_walk_forward(_wfa([0.5, 0.5, 0.5]), _wfa([1.1, 1.0, 1.2]))
    with ctx:
        decision = evaluate_optimization_candidate(
            strategy_id="S", asset="BTC", strategy_type="rsi_momentum",
            current_params={"rsi_entry": 30}, candidate_params={"rsi_entry": 35},
            optimization_metrics=_OK_OPT,
        )
    assert decision.accepted is True
    assert decision.code == "accepted"
    assert mock.call_count == 2  # baseline + candidate bake-off
    for call in mock.call_args_list:
        assert call.kwargs["start_date"] == _OK_OPT["validation_window"]["start"]
        assert call.kwargs["end_date"] == _OK_OPT["validation_window"]["end"]
        assert call.kwargs["as_of"] == _OK_OPT["as_of"]
        assert call.kwargs["fee_bps"] == 5.
        assert call.kwargs["slippage_bps"] == 3.


def test_pass_without_holdout_cannot_trigger_comparison_or_write():
    out, writes, mock = _apply(
        {"rsi_entry": 30}, {"rsi_entry": 35}, _wfa([.1]), _wfa([3.]),
        opt={**_OK_OPT, "holdout_applied": False},
    )
    assert not out["applied"]
    assert writes == []
    mock.assert_not_called()


def test_changed_validation_data_cannot_replace_parameters():
    baseline = _wfa([.1, .1])
    candidate = {**_wfa([2., 2.]), "dataset_fingerprint": "revised-data"}
    out, writes, _ = _apply({"rsi_entry": 30}, {"rsi_entry": 35}, baseline, candidate)
    assert not out["applied"]
    assert out["code"] == "insufficient_data"
    assert writes == []


def test_baseline_retained_when_candidate_worse_oos():
    ctx, _ = _patch_walk_forward(_wfa([0.8, 0.8, 0.8]), _wfa([0.2, 0.1, 0.3]))
    with ctx:
        decision = evaluate_optimization_candidate(
            strategy_id="S", asset="BTC", strategy_type="rsi_momentum",
            current_params={"rsi_entry": 30}, candidate_params={"rsi_entry": 35},
            optimization_metrics=_OK_OPT,
        )
    assert decision.accepted is False
    assert decision.code == "worse_oos"
    assert decision.rule_results["improvement_clears_noise"]["passed"] is False


def test_baseline_retained_when_improvement_within_noise():
    # The mean per-fold OOS-Sharpe gain CLEARS the absolute floor (0.10), but the
    # per-fold DELTAS have real variance, so the noise band (IMPROVE_NOISE_K * std)
    # is the binding constraint. baseline [0.5,0.5,0.5] vs candidate [0.25,0.65,1.05]
    # -> deltas [-0.25, 0.15, 0.55]: mean 0.15 (> 0.10 floor), sample std 0.40 ->
    # noise margin 0.5*0.40 = 0.20 > 0.15, so the candidate is rejected BY THE NOISE
    # BAND. (With IMPROVE_NOISE_K=0 the same candidate would be ACCEPTED, so unlike
    # the old constant-delta fixture this actually exercises the anti-overfit term.)
    ctx, _ = _patch_walk_forward(_wfa([0.5, 0.5, 0.5]), _wfa([0.25, 0.65, 1.05]))
    with ctx:
        decision = evaluate_optimization_candidate(
            strategy_id="S", asset="BTC", strategy_type="rsi_momentum",
            current_params={"rsi_entry": 30}, candidate_params={"rsi_entry": 35},
            optimization_metrics=_OK_OPT,
        )
    assert decision.accepted is False
    assert decision.rule_results["improvement_clears_noise"]["passed"] is False
    # fold_consistency PASSES here (2/3 folds not-worse), proving the noise band —
    # not fold consistency or the absolute floor — is what rejected the candidate.
    assert decision.rule_results["fold_consistency"]["passed"] is True


def test_baseline_retained_when_fold_consistency_fails():
    # Mean gain clears BOTH the floor and the noise band, but the candidate is
    # worse in 2/3 folds (a single lucky fold drives the mean) -> fold_consistency
    # must reject it. baseline [0.5,0.5,0.5] vs candidate [0.45,0.45,3.0].
    ctx, _ = _patch_walk_forward(_wfa([0.5, 0.5, 0.5]), _wfa([0.45, 0.45, 3.0]))
    with ctx:
        decision = evaluate_optimization_candidate(
            strategy_id="S", asset="BTC", strategy_type="rsi_momentum",
            current_params={"rsi_entry": 30}, candidate_params={"rsi_entry": 35},
            optimization_metrics=_OK_OPT,
        )
    assert decision.accepted is False
    assert decision.rule_results["fold_consistency"]["passed"] is False
    assert decision.rule_results["improvement_clears_noise"]["passed"] is True


def test_baseline_retained_when_oos_profit_factor_worse():
    # Better OOS Sharpe but a worse OOS profit factor -> rejected.
    ctx, _ = _patch_walk_forward(
        _wfa([0.5, 0.5, 0.5], pf=2.0),
        _wfa([1.1, 1.0, 1.2], pf=1.4),
    )
    with ctx:
        decision = evaluate_optimization_candidate(
            strategy_id="S", asset="BTC", strategy_type="rsi_momentum",
            current_params={"rsi_entry": 30}, candidate_params={"rsi_entry": 35},
            optimization_metrics=_OK_OPT,
        )
    assert decision.accepted is False
    assert decision.rule_results["oos_profit_factor"]["passed"] is False


def test_baseline_retained_when_trade_count_collapses():
    # Better OOS Sharpe but the OOS trade count collapses below 75% of baseline.
    ctx, _ = _patch_walk_forward(
        _wfa([0.5, 0.5, 0.5], trades=40),
        _wfa([1.1, 1.0, 1.2], trades=10),
    )
    with ctx:
        decision = evaluate_optimization_candidate(
            strategy_id="S", asset="BTC", strategy_type="rsi_momentum",
            current_params={"rsi_entry": 30}, candidate_params={"rsi_entry": 35},
            optimization_metrics=_OK_OPT,
        )
    assert decision.accepted is False
    assert decision.rule_results["oos_trade_count"]["passed"] is False


def test_baseline_retained_when_candidate_not_robust():
    # Better OOS Sharpe but the candidate's own WFA verdict is not PASS -> rejected.
    ctx, _ = _patch_walk_forward(
        _wfa([0.5, 0.5, 0.5], verdict="PASS"),
        _wfa([1.1, 1.0, 1.2], verdict="FAIL"),
    )
    with ctx:
        decision = evaluate_optimization_candidate(
            strategy_id="S", asset="BTC", strategy_type="rsi_momentum",
            current_params={"rsi_entry": 30}, candidate_params={"rsi_entry": 35},
            optimization_metrics=_OK_OPT,
        )
    assert decision.accepted is False
    assert decision.rule_results["candidate_robust"]["passed"] is False


def test_baseline_retained_when_drawdown_worsens():
    # Candidate has better Sharpe but materially worse drawdown -> rejected.
    ctx, _ = _patch_walk_forward(
        _wfa([0.5, 0.5, 0.5], dd=0.10),
        _wfa([1.2, 1.2, 1.2], dd=0.30),
    )
    with ctx:
        decision = evaluate_optimization_candidate(
            strategy_id="S", asset="BTC", strategy_type="rsi_momentum",
            current_params={"rsi_entry": 30}, candidate_params={"rsi_entry": 35},
            optimization_metrics=_OK_OPT,
        )
    assert decision.accepted is False
    assert decision.rule_results["oos_drawdown"]["passed"] is False


def test_bakeoff_sources_and_shares_one_execution_profile():
    """The gate sources the execution profile from the baseline and judges BOTH
    legs on the SAME one (the optimizer never sweeps execution controls)."""
    ctx, mock = _patch_walk_forward(_wfa([0.5, 0.5, 0.5]), _wfa([1.1, 1.0, 1.2]))
    with ctx:
        evaluate_optimization_candidate(
            strategy_id="S", asset="BTC", strategy_type="rsi_momentum",
            current_params={
                "rsi_entry": 30,
                "execution_profile": {"sizing_mode": "fraction", "risk_per_trade": 0.02, "stop_loss_pct": 1.5},
            },
            candidate_params={"rsi_entry": 35},
            optimization_metrics=_OK_OPT,
        )
    ecs = [c.kwargs.get("execution_controls") for c in mock.call_args_list]
    assert len(ecs) == 2, "baseline + candidate walk_forward runs"
    assert ecs[0] == ecs[1], "both legs judged on the identical profile"
    assert ecs[0] == {"sizing_mode": "fraction", "risk_per_trade": 0.02, "stop_loss_pct": 1.5}


def test_resolver_does_not_source_legacy_top_level_fields():
    """REGRESSION GUARD (critical): pre-existing strategies carry INERT honored
    fields (stop_loss_pct, take_profit_pct, risk_per_trade, ...) at the top level
    of params. The resolver must NOT activate a profile from them — that would
    silently re-baseline ~74 strategies. Only an explicit params['execution_profile']
    sources a profile."""
    from forven.strategies.backtest import execution_controls_from_params as resolve

    assert resolve({"stop_loss_pct": 3.0, "take_profit_pct": 6.0, "rsi_period": 14}) == {}
    assert resolve({"rsi_period": 14}) == {}
    assert resolve(None) == {}
    assert resolve({"execution_profile": {"sizing_mode": "fraction", "stop_loss_pct": 2.0}}) == {
        "sizing_mode": "fraction", "stop_loss_pct": 2.0,
    }


def test_bakeoff_legacy_profile_passes_empty_controls():
    """A strategy with no execution profile passes an empty/no-op profile (which
    the engine normalizes back to the legacy full-notional path)."""
    ctx, mock = _patch_walk_forward(_wfa([0.5, 0.5, 0.5]), _wfa([1.1, 1.0, 1.2]))
    with ctx:
        evaluate_optimization_candidate(
            strategy_id="S", asset="BTC", strategy_type="rsi_momentum",
            current_params={"rsi_entry": 30}, candidate_params={"rsi_entry": 35},
            optimization_metrics=_OK_OPT,
        )
    ecs = [c.kwargs.get("execution_controls") for c in mock.call_args_list]
    assert ecs == [{}, {}]


def test_precheck_blocks_unvalidated_without_running_bakeoff():
    ctx, mock = _patch_walk_forward(_wfa([1.0]), _wfa([2.0]))
    with ctx:
        decision = evaluate_optimization_candidate(
            strategy_id="S", asset="BTC", strategy_type="rsi_momentum",
            current_params={"rsi_entry": 30}, candidate_params={"rsi_entry": 35},
            optimization_metrics={"status": "succeeded", "validated": False, "wfa_verdict": "FAIL"},
        )
    assert decision.accepted is False
    assert decision.code == "precheck_failed"
    assert mock.call_count == 0  # never reached the expensive bake-off


def test_no_material_change_short_circuit():
    ctx, mock = _patch_walk_forward(_wfa([1.0]), _wfa([2.0]))
    with ctx:
        decision = evaluate_optimization_candidate(
            strategy_id="S", asset="BTC", strategy_type="rsi_momentum",
            current_params={"rsi_entry": 30}, candidate_params={"rsi_entry": 30},
            optimization_metrics=_OK_OPT,
        )
    assert decision.accepted is False
    assert decision.code == "no_material_change"
    assert mock.call_count == 0  # no compute burned


def test_bakeoff_error_retains_baseline():
    # walk_forward returns an error -> cannot prove better -> retain (do no harm).
    mock = MagicMock(side_effect=[{"error": "insufficient data"}, _wfa([2.0, 2.0])])
    with patch("forven.strategies.backtest.walk_forward", mock):
        decision = evaluate_optimization_candidate(
            strategy_id="S", asset="BTC", strategy_type="rsi_momentum",
            current_params={"rsi_entry": 30}, candidate_params={"rsi_entry": 35},
            optimization_metrics=_OK_OPT,
        )
    assert decision.accepted is False
    assert decision.code == "bakeoff_error"
    # The engine's own error reaches the record, so a code-path failure is not
    # indistinguishable from a fair loss.
    assert "insufficient data" in decision.reason


# ---------------------------------------------------------------------------
# apply_optimized_params_if_accepted: decide-before-apply + param lock
# ---------------------------------------------------------------------------

def _apply(current, candidate, baseline_wfa, candidate_wfa, *, from_state=None, opt=_OK_OPT):
    writes: list = []

    def write_fn(decision):
        writes.append(decision)

    ctx, mock = _patch_walk_forward(baseline_wfa, candidate_wfa)
    with ctx:
        out = apply_optimized_params_if_accepted(
            strategy_id="S", asset="BTC", strategy_type="rsi_momentum",
            current_params=current, candidate_params=candidate,
            write_fn=write_fn, optimization_metrics=opt, from_state=from_state,
        )
    return out, writes, mock


def test_decide_before_apply_writes_only_on_accept():
    out, writes, _ = _apply({"rsi_entry": 30}, {"rsi_entry": 35}, _wfa([0.5, 0.5, 0.5]), _wfa([1.2, 1.1, 1.3]))
    assert out["applied"] is True
    assert len(writes) == 1  # write_fn invoked exactly once, after acceptance


def test_decide_before_apply_no_speculative_write_on_reject():
    out, writes, _ = _apply({"rsi_entry": 30}, {"rsi_entry": 35}, _wfa([0.9, 0.9, 0.9]), _wfa([0.1, 0.1, 0.1]))
    assert out["applied"] is False
    assert writes == []  # rejected candidate never touches the strategy


@pytest.mark.parametrize("bad", [
    "fewer_folds", "missing_fold", "bad_sharpe", "missing_baseline_sharpe", "single_active_fold",
    "different_dates", "partial_funding", "missing_candidate_dd", "unknown_pf", "bad_trade_count",
])
def test_incomplete_or_unpaired_comparison_never_changes_parameters(bad: str) -> None:
    baseline, candidate = _wfa([.1, .1, .1]), _wfa([2., 2., 2.])
    if bad == "fewer_folds":
        candidate["splits"].pop()
    elif bad == "missing_fold":
        candidate["splits"][1].pop("out_of_sample")
    elif bad == "bad_sharpe":
        candidate["splits"][1]["out_of_sample"]["sharpe"] = float("inf")
    elif bad == "missing_baseline_sharpe":
        baseline["splits"][0]["out_of_sample"].pop("sharpe")
    elif bad == "single_active_fold":
        for fold in candidate["splits"][1:]:
            fold["out_of_sample"].update(total_trades=0, sharpe=0)
    elif bad == "different_dates":
        candidate["splits"][1]["date_range"]["end"] = "2024-08-30T00:00:00Z"
    elif bad == "partial_funding":
        candidate["aggregate_oos"]["funding_complete"] = False
    elif bad == "missing_candidate_dd":
        candidate["aggregate_oos"].pop("max_drawdown_pct")
    elif bad == "unknown_pf":
        baseline["aggregate_oos"].pop("profit_factor")
    elif bad == "bad_trade_count":
        candidate["aggregate_oos"]["total_trades"] = 99.5
    out, writes, _ = _apply({"period": 10}, {"period": 5}, baseline, candidate)
    assert not out["applied"] and out["code"] == "insufficient_data"
    assert not writes


def test_better_sharpe_cannot_justify_a_negative_net_return() -> None:
    baseline, candidate = _wfa([.4, .4]), _wfa([2., 2.])
    candidate["aggregate_oos"]["total_return_pct"] = -.02
    out, writes, _ = _apply({"period": 10}, {"period": 5}, baseline, candidate)
    assert out["code"] == "worse_oos" and not writes
    assert not out["decision"]["rules"]["positive_net_return"]["passed"]


@pytest.mark.parametrize("change", [
    {"minimum_validation_bars": 420},  # previous Gauntlet without a separate comparison slice
    {"validation_not_before": "2024-07-05"},
    {"leverage": 5.0},
])
def test_old_or_incompatible_optimizer_context_never_spends_confirmation(
    change: dict,
) -> None:
    out, writes, mock = _apply(
        {"period": 10, "leverage": 1.}, {"period": 5, "leverage": 1.},
        _wfa([.1, .1]), _wfa([2., 2.]), opt={**_OK_OPT, **change},
    )
    assert out["code"] == "precheck_failed" and not writes
    mock.assert_not_called()


def test_param_locked_strategy_not_mutated():
    with patch("forven.brain.stage_is_param_locked", return_value=True):
        out, writes, mock = _apply(
            {"rsi_entry": 30}, {"rsi_entry": 35}, _wfa([0.5]), _wfa([2.0]), from_state="paper",
        )
    assert out["applied"] is False
    assert out["code"] == "param_locked"
    assert writes == []
    assert mock.call_count == 0  # locked -> no bake-off, no write


def test_param_lock_check_error_fails_closed():
    with patch("forven.brain.stage_is_param_locked", side_effect=RuntimeError("lock state unavailable")):
        out, writes, mock = _apply(
            {"rsi_entry": 30},
            {"rsi_entry": 35},
            _wfa([0.5]),
            _wfa([2.0]),
            from_state="paper",
        )
    assert out["applied"] is False
    assert out["code"] == "param_lock_unavailable"
    assert writes == []
    assert mock.call_count == 0


# ---------------------------------------------------------------------------
# Integration: both real apply paths route through the chokepoint
# ---------------------------------------------------------------------------

def _insert_strategy(strategy_id="SOPT1", params='{"rsi_entry": 30}', stage="gauntlet"):
    from forven.db import get_db

    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id, name, type, symbol, timeframe, params, metrics, stage, status, created_at, updated_at) "
            "VALUES (?, ?, 'rsi_momentum', 'BTC', '1h', ?, '{}', ?, ?, datetime('now'), datetime('now'))",
            (strategy_id, f"RSI-{strategy_id}", params, stage, stage),
        )


def _strategy_params(strategy_id):
    from forven.db import get_db

    with get_db() as conn:
        row = conn.execute("SELECT params FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
    return json.loads(row["params"]) if row and row["params"] else {}


def test_gauntlet_uses_optimization_acceptance_chokepoint(forven_db):
    from forven.gauntlet import tasks as gt

    _insert_strategy("SOPT_G")
    spy = MagicMock(return_value={"applied": False, "code": "worse_oos", "reason": "spy reject", "decision": {}})

    with patch("forven.gauntlet.tasks._latest_step_output", return_value={"best_params": {"rsi_entry": 99}, "result_id": None}), \
         patch("forven.strategies.optimization_acceptance.apply_optimized_params_if_accepted", spy):
        result = gt.run_apply_optimized_defaults({"id": "W1", "strategy_id": "SOPT_G"}, {"id": "st1"})

    assert spy.call_count == 1, "gauntlet must delegate the apply decision to the chokepoint"
    assert result["status"] == "passed"
    assert result.get("baseline_retained") is True
    assert _strategy_params("SOPT_G") == {"rsi_entry": 30}, "rejected candidate must not mutate params"


def test_evolution_uses_optimization_acceptance_chokepoint(forven_db):
    from forven.api_core import _persist_backtest_result_row
    from forven.evolution import _execute_gauntlet_step

    _insert_strategy("SOPT_E")
    _persist_backtest_result_row(
        result_id="optE1", strategy_id="SOPT_E", result_type="optimization",
        symbol="BTC", timeframe="1h", start_date=None, end_date=None,
        metrics={}, config={"status": "succeeded", "validated": True, "wfa_verdict": "PASS", "best_params": {"rsi_entry": 99}},
        created_at="2026-01-01T00:00:00+00:00",
    )
    spy = MagicMock(return_value={"applied": False, "code": "worse_oos", "reason": "spy reject", "decision": {}})

    with patch("forven.strategies.optimization_acceptance.apply_optimized_params_if_accepted", spy):
        result = _execute_gauntlet_step(
            "apply_best_params", "SOPT_E", "rsi_momentum", "BTC", "1h", {"rsi_entry": 30}, "gauntlet",
        )

    assert spy.call_count == 1, "evolution must delegate the apply decision to the chokepoint"
    assert result.get("baseline_retained") is True
    assert _strategy_params("SOPT_E") == {"rsi_entry": 30}, "rejected candidate must not mutate params"


_DZ_TYPE = "zz_dz_bakeoff_s99999"
_DZ_RUNTIME = "imported__dropzone_zz_dz_bakeoff_s99999_deadbeef0000"


def _sandbox_apply_step(strategy_id: str, monkeypatch: pytest.MonkeyPatch) -> tuple[dict, dict, dict]:
    """A gauntlet-stage dropzone row whose workflow holds a validated optimization."""
    from forven.api_core import _persist_backtest_result_row
    from forven.db import get_db
    from forven.gauntlet.settings import build_settings_snapshot
    from forven.gauntlet.store import create_or_get_workflow, get_workflow_detail, update_step_status
    from tests.test_gauntlet_research_calendar import CREATED, SEAL, _optimizer_config, _plan

    plan = _plan()
    monkeypatch.setattr("forven.research_contract.research_read_cutoff", lambda: SEAL)
    config = {**_OK_OPT, **_optimizer_config(plan), "as_of": CREATED, "best_params": {"lookback": 30}}
    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id, name, type, runtime_type, sandbox_only, symbol, timeframe, params, metrics, "
            "stage, status, created_at, updated_at) VALUES (?, ?, ?, ?, 1, 'SOL', '4h', '{\"lookback\": 20}', '{}', "
            "'gauntlet', 'gauntlet', datetime('now'), datetime('now'))",
            (strategy_id, f"DZ-{strategy_id}", _DZ_TYPE, _DZ_RUNTIME),
        )
    _persist_backtest_result_row(
        result_id=f"opt-{strategy_id}", strategy_id=strategy_id, result_type="optimization",
        symbol="SOL", timeframe="4h", start_date=None, end_date=None,
        metrics={"status": "succeeded"}, config=config, created_at=CREATED,
    )
    workflow = create_or_get_workflow(
        strategy_id=strategy_id, created_by="pytest", settings_snapshot=build_settings_snapshot(),
    )
    steps = {step["step_key"]: step for step in get_workflow_detail(workflow["id"])["steps"]}
    update_step_status(
        steps["quick_screen"]["id"], "passed", output={"research_calendar": plan.as_dict()},
    )
    update_step_status(
        steps["validation_optimization"]["id"], "passed",
        output={"result_id": f"opt-{strategy_id}", "timeframe": "4h"},
    )
    return workflow, steps["apply_optimized_defaults"], config


def _sandbox_wfa(config: dict, sharpes: list[float]) -> dict:
    """Pair the two mock runs over the actual 4h comparison slice."""
    comparison = config["optimizer_validation_window"]
    result = _wfa(sharpes)
    result["oos_start"] = comparison["start"]
    first = datetime.fromisoformat(comparison["start"])
    bars = comparison["bars"] // comparison["n_splits"]
    for fold in result["splits"]:
        last = first + timedelta(hours=4 * (bars - 1))
        fold.update(oos_bars=bars, date_range={"split_at": first.isoformat(), "end": last.isoformat()})
        first = last + timedelta(hours=4)
    return result


def test_gauntlet_bakeoff_runs_sandbox_strategy_under_runtime_type(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REGRESSION (S11388, 2026-10-01): the gauntlet passed the bare container
    type, an orphan in this process, so no drop-zone candidate was ever judged."""
    from forven.gauntlet.tasks import run_apply_optimized_defaults

    workflow, apply_step, config = _sandbox_apply_step("SOPT_DZ", monkeypatch)
    ctx, mock = _patch_walk_forward(_sandbox_wfa(config, [0.5, 0.5, 0.5]), _sandbox_wfa(config, [1.2, 1.1, 1.3]))
    with ctx:
        result = run_apply_optimized_defaults(workflow, apply_step)

    assert mock.call_count == 2, "baseline + candidate bake-off must actually run"
    assert [call.kwargs["strategy_type"] for call in mock.call_args_list] == [_DZ_RUNTIME, _DZ_RUNTIME]
    for call in mock.call_args_list:
        assert call.kwargs["oos_start"] == config["optimizer_validation_window"]["start"]
        assert call.kwargs["end_date"] == config["selection_window"]["end"] < config["validation_not_before"]
    assert result["status"] == "passed"
    assert not result.get("baseline_retained")
    assert _strategy_params("SOPT_DZ") == {"lookback": 30}


def test_gauntlet_bakeoff_for_sandbox_strategy_clears_the_orphan_guard(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The REAL walk_forward, stopped at the step after its orphan guard."""
    from forven.gauntlet.tasks import run_apply_optimized_defaults
    from forven.strategies import backtest as bt

    monkeypatch.setattr(bt, "resolve_backtest_trade_mode", lambda *a, **k: (None, "sentinel: guard cleared"))
    # The pre-fix input: the bare container type dies on the guard.
    assert "orphan" in bt.walk_forward("S", "SOL", _DZ_TYPE, {"lookback": 20})["error"]

    workflow, apply_step, _ = _sandbox_apply_step("SOPT_DZG", monkeypatch)
    result = run_apply_optimized_defaults(workflow, apply_step)

    reason = result["acceptance"]["reason"]
    assert "sentinel: guard cleared" in reason
    assert "orphan" not in reason
    assert _strategy_params("SOPT_DZG") == {"lookback": 20}


@pytest.mark.parametrize("missing", ["screen", "metrics"])
def test_sandbox_bakeoff_requires_dated_screen_and_measured_optimizer(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, missing: str,
) -> None:
    from forven.db import get_db
    from forven.gauntlet.tasks import run_apply_optimized_defaults

    workflow, step, _ = _sandbox_apply_step("SOPT_MISSING", monkeypatch)
    with get_db() as conn:
        if missing == "screen":
            conn.execute(
                "UPDATE gauntlet_steps SET output_json='{}' WHERE workflow_id=? AND step_key='quick_screen'",
                (workflow["id"],),
            )
        else:
            conn.execute("UPDATE backtest_results SET metrics_json='{}' WHERE result_id='opt-SOPT_MISSING'")
    with patch("forven.strategies.backtest.walk_forward") as walk_forward:
        result = run_apply_optimized_defaults(workflow, step)
    walk_forward.assert_not_called()
    assert result["status"] == "blocked_operator" and result["reason_code"] == "missing_evidence"
    assert _strategy_params("SOPT_MISSING") == {"lookback": 20}


def test_unvalidated_optimization_never_writes_params(forven_db):
    """End-to-end through evolution with the REAL gate: precheck fail -> no write, no bake-off."""
    from forven.api_core import _persist_backtest_result_row
    from forven.evolution import _execute_gauntlet_step

    _insert_strategy("SOPT_U")
    _persist_backtest_result_row(
        result_id="optU1", strategy_id="SOPT_U", result_type="optimization",
        symbol="BTC", timeframe="1h", start_date=None, end_date=None,
        metrics={}, config={"status": "succeeded", "validated": False, "wfa_verdict": "FAIL", "best_params": {"rsi_entry": 99}},
        created_at="2026-01-01T00:00:00+00:00",
    )

    # If the gate were bypassed it would run a real walk_forward; make that loud.
    with patch("forven.strategies.backtest.walk_forward", side_effect=AssertionError("bake-off must not run for an unvalidated candidate")):
        result = _execute_gauntlet_step(
            "apply_best_params", "SOPT_U", "rsi_momentum", "BTC", "1h", {"rsi_entry": 30}, "gauntlet",
        )

    assert result.get("baseline_retained") is True
    assert _strategy_params("SOPT_U") == {"rsi_entry": 30}
