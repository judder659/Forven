"""Risk-engine (execution_profile) SELECTION + persistence.

Proves the backtest picks the best sizing/stop engine per strategy by a
risk-adjusted objective, and that the gauntlet freezes it onto the strategy so
paper/live adhere to it.
"""

from __future__ import annotations

import json

import pytest

from forven.strategies import execution_selection as sel


def test_candidate_profiles_cover_all_engines():
    grid = sel.candidate_profiles(max_risk=0.05)
    assert None in grid  # the shared default engine is always a candidate
    modes = {p["sizing_mode"] for p in grid if isinstance(p, dict)}
    assert modes == {"fraction", "atr", "kelly", "full"}
    # lean grid is a strict subset but still covers every engine
    lean = sel.candidate_profiles(max_risk=0.05, lean=True)
    assert None in lean
    assert {p["sizing_mode"] for p in lean if isinstance(p, dict)} == {"fraction", "atr", "kelly", "full"}
    assert len(lean) < len(grid)


def test_objective_score_prefers_requested_then_falls_back():
    m = {"sharpe_ratio": 1.2, "sortino_ratio": 1.8, "calmar_ratio": 0.9, "total_return": 0.4, "max_drawdown": 0.2}
    assert sel.objective_score(m, "sharpe_ratio") == 1.2
    assert sel.objective_score(m, "sortino") == 1.8
    assert sel.objective_score(m, "calmar") == 0.9
    # missing sharpe -> falls back to the next available risk-adjusted ratio
    assert sel.objective_score({"sortino_ratio": 2.0}, "sharpe_ratio") == 2.0
    # no ratios at all -> Calmar proxy (return / |dd|)
    assert sel.objective_score({"total_return": 0.5, "max_drawdown": 0.25}, "sharpe_ratio") == pytest.approx(2.0)


def _fake_backtest(metrics_by_mode_risk):
    """Return a backtest_strategy stand-in that maps execution_controls → metrics."""

    def _bt(strategy_id, asset, strategy_type, params, *, execution_controls=None, **kwargs):
        if execution_controls is None:
            key = "default"
        else:
            key = (execution_controls.get("sizing_mode"), execution_controls.get("risk_per_trade"))
        return {"metrics": metrics_by_mode_risk.get(key, {"sharpe_ratio": 0.0, "total_trades": 0, "max_drawdown": 0.1})}

    return _bt


def test_select_picks_best_risk_adjusted(monkeypatch):
    # atr@2% has the best Sharpe and passes guards → it must win over a higher-return
    # but huge-drawdown fraction profile and over the default.
    metrics = {
        "default": {"sharpe_ratio": 0.5, "total_trades": 40, "max_drawdown": 0.2, "total_return": 0.1},
        ("atr", 0.02): {"sharpe_ratio": 1.9, "total_trades": 35, "max_drawdown": 0.25, "total_return": 0.3},
        ("fraction", 0.05): {"sharpe_ratio": 0.8, "total_trades": 30, "max_drawdown": 0.92, "total_return": 0.9},
    }
    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", _fake_backtest(metrics))

    candidates = [None, {"sizing_mode": "atr", "risk_per_trade": 0.02, "atr_stop_multiplier": 2.0},
                  {"sizing_mode": "fraction", "risk_per_trade": 0.05, "stop_loss_pct": 3.0}]
    out = sel.select_execution_profile(
        strategy_id="S1", asset="BTC", strategy_type="rsi_momentum", params={}, timeframe="1h",
        candidates=candidates, objective="sharpe_ratio", max_dd=0.50, min_trades=10,
    )
    assert out["chosen"] == {"sizing_mode": "atr", "risk_per_trade": 0.02, "atr_stop_multiplier": 2.0}
    # the 0.92-drawdown fraction profile was guard-rejected despite higher return
    frac = next(s for s in out["scored"] if s["profile"] and s["profile"]["sizing_mode"] == "fraction")
    assert frac["eligible"] is False


def test_select_keeps_default_when_nothing_beats_it(monkeypatch):
    metrics = {
        "default": {"sharpe_ratio": 2.5, "total_trades": 50, "max_drawdown": 0.15, "total_return": 0.4},
        ("atr", 0.02): {"sharpe_ratio": 1.0, "total_trades": 35, "max_drawdown": 0.25, "total_return": 0.3},
    }
    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", _fake_backtest(metrics))
    out = sel.select_execution_profile(
        strategy_id="S1", asset="BTC", strategy_type="rsi_momentum", params={}, timeframe="1h",
        candidates=[None, {"sizing_mode": "atr", "risk_per_trade": 0.02, "atr_stop_multiplier": 2.0}],
        objective="sharpe_ratio",
    )
    assert out["chosen"] is None  # default engine wins → no profile imposed
    assert out["n_alternatives"] == 1


def test_dd_guard_uses_backtest_metric_key(monkeypatch):
    """The drawdown guard must read the SAME key the backtest actually emits
    (``max_drawdown_pct``); otherwise a catastrophic-drawdown profile with the best
    Sharpe slips through (the dead-guard bug)."""
    metrics = {
        "default": {"sharpe_ratio": 0.4, "total_trades": 40, "max_drawdown_pct": 0.20, "total_return_pct": 0.1},
        ("fraction", 0.05): {"sharpe_ratio": 2.5, "total_trades": 30, "max_drawdown_pct": 0.92, "total_return_pct": 1.4},
    }
    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", _fake_backtest(metrics))
    out = sel.select_execution_profile(
        strategy_id="S1", asset="BTC", strategy_type="rsi_momentum", params={}, timeframe="1h",
        candidates=[None, {"sizing_mode": "fraction", "risk_per_trade": 0.05, "stop_loss_pct": 3.0}],
        objective="sharpe_ratio", max_dd=0.50, min_trades=10,
    )
    frac = next(s for s in out["scored"] if s["profile"])
    assert frac["max_drawdown"] == pytest.approx(0.92)  # read from max_drawdown_pct
    assert frac["eligible"] is False  # 92% DD disqualified despite best Sharpe
    assert out["chosen"] is None  # default kept


def test_no_eligible_candidate_falls_back_to_default(monkeypatch):
    """When nothing clears the DD guard, keep the conservative default engine rather
    than freezing the highest-drawdown Sharpe winner."""
    metrics = {
        "default": {"sharpe_ratio": 0.3, "total_trades": 40, "max_drawdown_pct": 0.60, "total_return_pct": 0.08},
        ("fraction", 0.05): {"sharpe_ratio": 3.0, "total_trades": 30, "max_drawdown_pct": 0.95, "total_return_pct": 2.0},
    }
    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", _fake_backtest(metrics))
    out = sel.select_execution_profile(
        strategy_id="S1", asset="BTC", strategy_type="rsi_momentum", params={}, timeframe="1h",
        candidates=[None, {"sizing_mode": "fraction", "risk_per_trade": 0.05, "stop_loss_pct": 3.0}],
        objective="sharpe_ratio", max_dd=0.50, min_trades=10,
    )
    assert not [s for s in out["scored"] if s.get("eligible")]  # both exceed max_dd
    assert out["chosen"] is None  # the 95%-DD profile is NOT frozen
    assert out["n_alternatives"] == 1


def test_degenerate_zero_size_candidate_not_chosen(monkeypatch):
    """A zero-size kelly (score 0, return 0) must not outrank a real (negative-Sharpe)
    candidate and be frozen as the engine."""
    metrics = {
        "default": {"sharpe_ratio": -0.5, "total_trades": 40, "max_drawdown_pct": 0.20, "total_return_pct": -0.1},
        ("kelly", None): {"sharpe_ratio": 0.0, "total_trades": 12, "max_drawdown_pct": 0.0, "total_return_pct": 0.0},
    }
    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", _fake_backtest(metrics))
    out = sel.select_execution_profile(
        strategy_id="S1", asset="BTC", strategy_type="rsi_momentum", params={}, timeframe="1h",
        candidates=[None, {"sizing_mode": "kelly", "kelly_multiplier": 0.5}],
        objective="sharpe_ratio", max_dd=0.50, min_trades=10,
    )
    kelly = next(s for s in out["scored"] if s["profile"])
    assert kelly["eligible"] is False  # degenerate zero-exposure rejected
    assert out["chosen"] is None


def test_calmar_objective_uses_proxy_not_silent_sharpe():
    """objective='calmar' with no calmar_ratio surfaced must score by return/|dd|,
    not silently by Sharpe."""
    m = {"sharpe_ratio": 1.5, "total_return_pct": 0.6, "max_drawdown_pct": 0.30}
    assert sel.objective_score(m, "calmar") == pytest.approx(0.6 / 0.30)


@pytest.mark.parametrize("bad_metrics", [
    {"max_drawdown_pct": .92}, {"max_drawdown_pct": -.92}, {"total_trades": 1},
    {"sharpe": float("nan"), "sortino": 20}, {"total_return_pct": -.01},
    {"total_return_pct": None}, {"funding_complete": False},
])
def test_ineligible_profile_cannot_win_a_sweep_with_no_usable_default(
    monkeypatch: pytest.MonkeyPatch, bad_metrics: dict,
) -> None:
    metrics = {"sharpe": 3, "max_drawdown_pct": .2, "total_trades": 22, "total_return_pct": .4}
    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", _fake_backtest({
        "default": {}, ("atr", .02): {**metrics, **bad_metrics},
    }))
    out = sel.select_execution_profile(
        strategy_id="S1", asset="BTC", strategy_type="rsi_momentum", params={},
        candidates=[None, {"sizing_mode": "atr", "risk_per_trade": .02}],
    )
    assert out["n_eligible"] == 0
    assert out["status"] == "baseline_unavailable"
    assert out["chosen"] is out["best"] is out["chosen_score"] is None


def test_profile_comparison_uses_one_cost_snapshot_and_checks_explicit_profiles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def backtest(*args: object, **kwargs: object) -> dict:
        calls.append((kwargs["fee_bps"], kwargs["slippage_bps"], kwargs["leverage"]))
        return {"metrics": {
            "sharpe": len(calls), "total_return_pct": .2, "total_trades": 30, "max_drawdown_pct": .1,
        }}

    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", backtest)
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {
        "default_leverage": 2 + len(calls), "backtest_fee_bps": 5 + len(calls), "backtest_slippage_bps": 1,
    })
    out = sel.select_execution_profile(
        strategy_id="S1", asset="BTC", strategy_type="rsi_momentum", params={}, bars=2000,
        max_risk=.02, slippage_bps=0, candidates=[
            None, {"sizing_mode": "full", "stop_loss_pct": 5},
            {"sizing_mode": "kelly", "kelly_multiplier": .25, "stop_loss_pct": 5},
            {"sizing_mode": "fraction", "risk_per_trade": .03, "stop_loss_pct": 3},
        ],
    )
    assert calls == [(5, 0, 2)] * 4
    assert out["chosen"] is None and out["n_eligible"] == 1
    assert out["status"] == "selected"
    assert out["best"]["is_default"]
    assert [s["stop_risk"] for s in out["scored"]] == pytest.approx([.01, .10, .025, .03])


@pytest.mark.parametrize("trades,sharpe,min_trades,eligible,default", [
    (10, 4., 20, 1, True), (40, 1., 20, 2, True), (10, 4., 10, 2, False),
])
def test_apply_sample_floor_then_configured_objective_and_prefer_default_for_ties(
    monkeypatch: pytest.MonkeyPatch, trades: int, sharpe: float, min_trades: int, eligible: int, default: bool,
) -> None:
    metrics = {"sharpe": 1., "total_trades": 40, "max_drawdown_pct": .1, "total_return_pct": .1}
    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", _fake_backtest({
        "default": metrics, ("atr", .02): {**metrics, "total_trades": trades, "sharpe": sharpe},
    }))
    out = sel.select_execution_profile(
        strategy_id="S1", asset="BTC", strategy_type="rsi_momentum", params={},
        candidates=[{"sizing_mode": "atr", "risk_per_trade": .02}, None], min_trades=min_trades,
    )
    assert out["n_eligible"] == eligible and out["best"]["is_default"] is default


def test_profile_duration_uses_the_actual_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("forven.api_core.stage_backtest_duration_days", lambda stage: 365)
    assert sel._resolve_bars("12h", None) == 730


# ── gauntlet persistence ────────────────────────────────────────────────────

def _insert_strategy(db_path, sid, params, *, type_="rsi_momentum", runtime_type=None):
    from forven.db import get_db

    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id, name, type, runtime_type, symbol, timeframe, params, metrics, stage, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sid, sid, type_, runtime_type, "BTC", "1h", json.dumps(params), "{}", "gauntlet", "active"),
        )


def test_gauntlet_persists_selected_profile(forven_db, monkeypatch):
    from forven.db import get_db
    from forven.gauntlet import tasks

    _insert_strategy(forven_db, "SEL1", {"rsi_period": 14})

    chosen = {"sizing_mode": "atr", "risk_per_trade": 0.02, "atr_stop_multiplier": 3.0}
    monkeypatch.setattr(tasks, "_execution_profile_selection_enabled", lambda: True)
    monkeypatch.setattr(tasks, "_workflow_optimization_windows", lambda _: (
        {"start": "2025-01-01", "end": "2025-05-01"}, {"start": "2025-05-02", "end": "2025-10-01"},
    ))
    monkeypatch.setattr(
        "forven.strategies.execution_selection.select_execution_profile",
        lambda **kw: {"chosen": chosen, "chosen_label": "atr r2%", "chosen_score": 1.7,
                      "objective": "sharpe_ratio", "n_candidates": 12, "n_eligible": 5, "n_alternatives": 11},
    )

    result = tasks._select_and_persist_execution_profile({"id": "wf1"}, "SEL1")
    assert result.get("skipped") is not True

    with get_db() as conn:
        row = dict(conn.execute("SELECT params, metrics FROM strategies WHERE id = ?", ("SEL1",)).fetchone())
    params = json.loads(row["params"])
    metrics = json.loads(row["metrics"])
    assert params["execution_profile"]["sizing_mode"] == "atr"
    assert params["execution_profile"]["risk_per_trade"] == 0.02
    assert metrics["gauntlet_selected_execution_profile"]["chosen_label"] == "atr r2%"
    again = tasks._select_and_persist_execution_profile({"id": "wf1"}, "SEL1")
    assert again["skipped"] and again["selection"]["n_alternatives"] == 11
    assert "selection" not in tasks._select_and_persist_execution_profile({"id": "different"}, "SEL1")


def test_gauntlet_scores_sandbox_strategy_under_runtime_type(forven_db, monkeypatch):
    """A dropzone row's bare type is an orphan here: every candidate backtest
    errored and selection froze the default "over 0 candidates" (47 strategies
    by 2026-10-01, three of them in paper)."""
    from forven.gauntlet import tasks

    runtime = "imported__dropzone_zz_dz_sel_s99998_deadbeef0001"
    _insert_strategy(forven_db, "SEL_DZ", {"lookback": 20}, type_="zz_dz_sel_s99998", runtime_type=runtime)
    seen: dict = {}
    monkeypatch.setattr(tasks, "_execution_profile_selection_enabled", lambda: True)
    monkeypatch.setattr(tasks, "_workflow_optimization_windows", lambda _: (
        {"start": "2025-01-01", "end": "2025-05-01"}, {"start": "2025-05-02", "end": "2025-10-01"},
    ))
    monkeypatch.setattr(
        "forven.strategies.execution_selection.select_execution_profile",
        lambda **kw: seen.update(kw) or {"chosen": None, "objective": "sharpe_ratio", "n_candidates": 12, "n_eligible": 3},
    )

    tasks._select_and_persist_execution_profile({"id": "wf1"}, "SEL_DZ")
    assert seen["strategy_type"] == runtime
    assert (seen["start_date"], seen["end_date"]) == ("2025-01-01", "2025-05-01")


def test_gauntlet_skips_when_profile_already_present(forven_db, monkeypatch):
    from forven.gauntlet import tasks

    existing = {"sizing_mode": "kelly", "kelly_multiplier": 0.5}
    _insert_strategy(forven_db, "SEL2", {"rsi_period": 14, "execution_profile": existing})

    # If selection ran it would raise (proving idempotency means it must NOT run).
    monkeypatch.setattr(tasks, "_execution_profile_selection_enabled", lambda: True)
    monkeypatch.setattr(
        "forven.strategies.execution_selection.select_execution_profile",
        lambda **kw: (_ for _ in ()).throw(AssertionError("selection must not run when a profile exists")),
    )
    result = tasks._select_and_persist_execution_profile({"id": "wf1"}, "SEL2")
    assert result == {"skipped": True, "reason": "execution_profile already present"}


@pytest.mark.parametrize("selection,validation", [
    ({}, {}),
    ({"start": "2025-01-01"}, {"start": "2025-02-01", "end": "2025-06-01"}),
    ({"start": "2025-01-01", "end": "2025-02-01"}, {"start": "2025-02-01", "end": "2025-06-01"}),
])
def test_gauntlet_never_selects_execution_on_validation_bars(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, selection: dict, validation: dict,
) -> None:
    from forven.db import get_db
    from forven.gauntlet import tasks

    _insert_strategy(forven_db, "SEL3", {"period": 8})
    monkeypatch.setattr(tasks, "_execution_profile_selection_enabled", lambda: True)
    monkeypatch.setattr(tasks, "_workflow_optimization_windows", lambda _: (selection, validation))
    monkeypatch.setattr(
        sel, "select_execution_profile", lambda **kw: pytest.fail("profile search would leak validation bars"),
    )
    result = tasks._select_and_persist_execution_profile({"id": "wf1"}, "SEL3")
    assert result["skipped"] and result["reason_code"] == "insufficient_evidence"
    with get_db() as conn:
        row = conn.execute("SELECT params, metrics FROM strategies WHERE id='SEL3'").fetchone()
    assert json.loads(row["params"]) == {"period": 8} and json.loads(row["metrics"]) == {}


@pytest.mark.parametrize("defect", [
    {"funding_complete": False}, {"funding_complete": None},
    {"in_sample": {"funding_complete": "false"}}, {"out_of_sample": {"funding_complete": False}},
])
def test_risk_profile_keeps_default_if_reference_costs_were_incomplete(
    monkeypatch: pytest.MonkeyPatch, defect: dict,
) -> None:
    metrics = {"sharpe": 3, "max_drawdown_pct": .2, "total_trades": 22, "total_return_pct": .4}
    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", _fake_backtest({
        "default": {**metrics, **defect}, ("atr", .02): {**metrics, "sharpe": 4, "funding_complete": True},
    }))
    out = sel.select_execution_profile(
        strategy_id="S1", asset="BTC", strategy_type="rsi_momentum", params={},
        candidates=[None, {"sizing_mode": "atr", "risk_per_trade": .02}],
    )
    assert out["n_eligible"] == 1
    assert out["n_alternatives"] == 1
    assert out["status"] == "baseline_unavailable"
    assert out["chosen"] is out["best"] is out["chosen_score"] is None
