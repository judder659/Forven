"""Regression tests for Phase 7 statistical and calibration tightening."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from forven import baseline_hurdle, policy, settings_apply
from forven.db import get_db
from forven.gauntlet.deflated_sharpe import _swarm_cluster_attempts, _swarm_cluster_breakdown
from forven.gauntlet.limits import valid_optimization_windows
from forven.strategies import backtest, optimizer
from forven.strategies.optimization_acceptance import evaluate_optimization_candidate
from tests.test_optimization_acceptance import _wfa


def _trial(sharpe: float, *, trades: int = 30, funding_complete: bool = True) -> dict:
    return {
        "metrics": {
            "sharpe": sharpe,
            "total_trades": trades,
            "total_return_pct": 0.1,
            "funding_complete": funding_complete,
        },
    }


def _dated_frame(n: int = 1000) -> pd.DataFrame:
    dates = pd.date_range("2025-01-01", periods=n, freq="h", tz="UTC")
    return pd.DataFrame(
        {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 10.0},
        index=dates,
    )


def _stub_walk_forward_ok(frame: pd.DataFrame):
    def _walk(**kw: object) -> dict:
        result = _wfa([1.2] * int(kw["n_splits"]))
        result["dataset_fingerprint"] = "fp-ok"
        oos_start = kw.get("oos_start")
        if oos_start:
            result["oos_start"] = oos_start
            dates = frame.loc[str(oos_start) : str(kw["end_date"])].index
            for split, fold in zip(result["splits"], np.array_split(dates.to_numpy(), int(kw["n_splits"]))):
                split["date_range"] = {"split_at": fold[0].isoformat(), "end": fold[-1].isoformat()}
        return result

    return _walk


# --- 1. Settings defaults & unchanged guards --------------------------------


def test_walkforward_defaults_and_unchanged_guards() -> None:
    defaults = settings_apply._DEFAULT_SETTINGS_PAYLOAD
    assert defaults["walkforward_purge_gap"] == 6
    assert defaults["walkforward_embargo_pct"] == 0.02
    assert defaults["walkforward_cv_method"] == "rolling"
    # Intentionally unchanged in Phase 7.
    assert defaults["backtest_slippage_bps"] == 2.0
    assert baseline_hurdle.DEFAULT_THRESHOLDS["min_alpha_t"] == 0.0
    assert policy.DEFAULT_PIPELINE_CONFIG["gauntlet"]["wfa_baseline_min_alpha_t"] == 0.0


# --- 2. walk_forward cv_method fallback & default purge/embargo -------------


def test_walk_forward_cv_method_fallback_is_rolling(
    forven_db: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _dated_frame(1200)
    captured: dict[str, object] = {}

    def _fake_worker(*args: object) -> dict:
        captured["cv_method"] = args[18]
        captured["purge_gap"] = args[19]
        captured["embargo_pct"] = args[20]
        return {"splits": [], "all_oos_trades": [], "all_oos_curves": []}

    monkeypatch.setattr("forven.api_core.get_settings", lambda: {})
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **_kw: frame)
    monkeypatch.setattr(backtest, "_should_use_process_isolation", lambda: False)
    monkeypatch.setattr(backtest, "_isolated_walk_forward_worker", _fake_worker)

    result = backtest.walk_forward(
        strategy_id="S-cv-fallback",
        asset="BTC/USDT",
        strategy_type="rsi_momentum",
        params={},
        total_bars=1200,
        n_splits=3,
        timeframe="1h",
    )
    assert "error" not in result, result
    assert captured["cv_method"] == "rolling"
    assert captured["purge_gap"] == 6
    assert captured["embargo_pct"] == 0.02


def test_walk_forward_applies_default_purge_and_embargo(
    forven_db: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = _dated_frame(1200)
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **_kw: frame)
    monkeypatch.setattr(backtest, "_should_use_process_isolation", lambda: False)
    monkeypatch.setattr(backtest, "_run_signal_walk", lambda *_a, **_k: [])

    result = backtest.walk_forward(
        strategy_id="S-wf-defaults",
        asset="BTC/USDT",
        strategy_type="rsi_momentum",
        params={},
        total_bars=1200,
        n_splits=3,
        timeframe="1h",
    )
    assert "error" not in result, result
    assert result["purge_bars"] == 6
    assert result["embargo_bars"] > 0
    assert result["cv_method"] == "rolling"


# --- 3. Optimizer selection/validation purge gap ----------------------------


def test_optimize_strategy_selection_validation_purge_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = _dated_frame(1000)
    boundary = frame.index[-420]
    wfa_calls: list[dict] = []

    monkeypatch.setattr(
        "forven.api_core.get_settings",
        lambda: {"walkforward_purge_gap": 6, "backtest_fee_bps": 4.5, "backtest_slippage_bps": 2.0},
    )
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **_kw: frame)
    monkeypatch.setattr(optimizer, "backtest_strategy", lambda **_kw: _trial(1.5, trades=25))
    monkeypatch.setattr(optimizer, "score_strategy", lambda _: 50.0)
    monkeypatch.setattr(
        optimizer,
        "walk_forward",
        lambda **kw: wfa_calls.append(kw) or _stub_walk_forward_ok(frame)(**kw),
    )
    monkeypatch.setattr("forven.quant_skills_extractor.record_backtest_for_learning", lambda **_kw: None)

    result = optimizer.optimize_strategy(
        "S-purge",
        asset="BTC",
        strategy_type="rsi_momentum",
        base_params={"period": 14},
        param_space={"period": [12, 14]},
        timeframe="1h",
        bars=len(frame),
        minimum_validation_bars=420,
        start_date=frame.index[0].isoformat(),
        end_date=frame.index[-1].isoformat(),
        validation_not_before=boundary.isoformat(),
    )
    assert "error" not in result, result
    assert result["selection_purge_bars"] == 6
    assert result["selection_window"]["bars"] == 1000 - 420 - 6
    assert result["validation_window"]["start"] == boundary.isoformat()
    assert result["validation_window"]["bars"] == 420
    # 6 strictly excluded bars -> 7 bar steps between selection_end and validation_start.
    gap = pd.Timestamp(result["validation_window"]["start"]) - pd.Timestamp(result["selection_window"]["end"])
    assert gap == pd.Timedelta(hours=7)
    assert valid_optimization_windows(result)
    assert wfa_calls[0]["end_date"] == result["selection_window"]["end"]


def test_optimize_strategy_purge_gap_zero_and_clamping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {})
    monkeypatch.setattr(optimizer, "score_strategy", lambda _: 50.0)
    monkeypatch.setattr("forven.quant_skills_extractor.record_backtest_for_learning", lambda **_kw: None)

    # A 420 + 420 window cannot fit a six-bar gap. Preserve both evidence floors.
    tight = _dated_frame(840)
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **_kw: tight)
    monkeypatch.setattr(optimizer, "backtest_strategy", lambda **_kw: _trial(1.5, trades=25))
    monkeypatch.setattr(optimizer, "walk_forward", _stub_walk_forward_ok(tight))
    res_tight = optimizer.optimize_strategy(
        "S-tight",
        asset="BTC",
        strategy_type="rsi_momentum",
        base_params={"period": 14},
        param_space={"period": [14]},
        timeframe="1h",
        bars=840,
        minimum_validation_bars=420,
        purge_gap=6,
    )
    assert res_tight["reason_code"] == "insufficient_evidence"
    assert res_tight["required_bars"] == 846
    assert res_tight["available_bars"] == 840

    # Explicit purge_gap=0 overrides settings default.
    frame = _dated_frame(1000)
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {"walkforward_purge_gap": 6})
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **_kw: frame)
    monkeypatch.setattr(optimizer, "walk_forward", _stub_walk_forward_ok(frame))
    res_zero = optimizer.optimize_strategy(
        "S-zero",
        asset="BTC",
        strategy_type="rsi_momentum",
        base_params={"period": 14},
        param_space={"period": [14]},
        timeframe="1h",
        bars=1000,
        purge_gap=0,
    )
    assert res_zero["selection_purge_bars"] == 0
    assert res_zero["selection_window"]["bars"] == 580

    # Standalone window with huge purge_gap preserves safety floor (>= 2 bars).
    res_huge = optimizer.optimize_strategy(
        "S-huge",
        asset="BTC",
        strategy_type="rsi_momentum",
        base_params={"period": 14},
        param_space={"period": [14]},
        timeframe="1h",
        bars=1000,
        purge_gap=10_000,
    )
    assert res_huge["selection_window"]["bars"] >= 2
    assert (
        pd.Timestamp(res_huge["selection_window"]["start"])
        < pd.Timestamp(res_huge["selection_window"]["end"])
        < pd.Timestamp(res_huge["validation_window"]["start"])
    )


# --- 4. grid_search min_trades & fallback flag ------------------------------


def test_grid_search_min_trades_prefers_supported_combo(monkeypatch: pytest.MonkeyPatch) -> None:
    trials = {
        3: _trial(8.0, trades=3),
        15: _trial(1.5, trades=15),
        25: _trial(1.0, trades=25),
    }
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **_kw: pd.DataFrame())
    monkeypatch.setattr(optimizer, "backtest_strategy", lambda **kw: trials[kw["params"]["period"]])
    monkeypatch.setattr(optimizer, "score_strategy", lambda _: 40.0)

    # min_trades=0 preserves raw objective ranking.
    raw = optimizer.grid_search("S-mt0", "BTC", "rsi_momentum", {"period": [3, 15, 25]}, min_trades=0)
    assert [r["params"]["period"] for r in raw] == [3, 15, 25]

    # min_trades=10 promotes supported combos above the lucky 3-trade outlier.
    filtered = optimizer.grid_search("S-mt10", "BTC", "rsi_momentum", {"period": [3, 15, 25]}, min_trades=10)
    assert [r["params"]["period"] for r in filtered] == [15, 25, 3]
    assert filtered[0]["meets_min_trades"] is True
    assert filtered[0]["min_trades_fallback"] is False
    assert filtered[2]["meets_min_trades"] is False


def test_grid_search_min_trades_fallback_and_funding_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    # No combo meets min_trades=10 -> falls back to best overall and flags it.
    sparse = {1: _trial(5.0, trades=3), 2: _trial(2.0, trades=8)}
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **_kw: pd.DataFrame())
    monkeypatch.setattr(optimizer, "backtest_strategy", lambda **kw: sparse[kw["params"]["period"]])
    monkeypatch.setattr(optimizer, "score_strategy", lambda _: 40.0)

    ranked = optimizer.grid_search("S-fb", "BTC", "rsi_momentum", {"period": [1, 2]}, min_trades=10)
    assert [r["params"]["period"] for r in ranked] == [1, 2]
    assert ranked[0]["min_trades_fallback"] is True
    assert ranked[0]["meets_min_trades"] is False

    # Unpriced combo with plenty of trades must still lose to a priced sparse combo,
    # and the run is flagged as min_trades_fallback because no priced combo qualified.
    mixed = {
        1: _trial(1.2, trades=4, funding_complete=True),
        2: _trial(9.0, trades=50, funding_complete=False),
    }
    monkeypatch.setattr(optimizer, "backtest_strategy", lambda **kw: mixed[kw["params"]["period"]])
    ranked_mixed = optimizer.grid_search("S-mix", "BTC", "rsi_momentum", {"period": [1, 2]}, min_trades=10)
    assert [r["params"]["period"] for r in ranked_mixed] == [1, 2]
    assert ranked_mixed[0]["min_trades_fallback"] is True


def test_optimize_strategy_gauntlet_min_trades_default_and_fallback_blocks_acceptance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = _dated_frame(1000)
    boundary = frame.index[-420]
    learned: list[dict] = []

    monkeypatch.setattr("forven.api_core.get_settings", lambda: {})
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **_kw: frame)
    monkeypatch.setattr(optimizer, "backtest_strategy", lambda **_kw: _trial(4.0, trades=3))
    monkeypatch.setattr(optimizer, "score_strategy", lambda _: 40.0)
    monkeypatch.setattr(optimizer, "walk_forward", _stub_walk_forward_ok(frame))
    monkeypatch.setattr("forven.quant_skills_extractor.record_backtest_for_learning", lambda **kw: learned.append(kw))

    result = optimizer.optimize_strategy(
        "S-g-fb",
        asset="BTC",
        strategy_type="rsi_momentum",
        base_params={"period": 14},
        param_space={"period": [12, 14]},
        timeframe="1h",
        bars=1000,
        minimum_validation_bars=420,
        start_date=frame.index[0].isoformat(),
        end_date=frame.index[-1].isoformat(),
        validation_not_before=boundary.isoformat(),
    )
    assert "error" not in result, result
    assert result["grid_min_trades"] == optimizer.DEFAULT_GAUNTLET_GRID_MIN_TRADES == 10
    assert result["min_trades_fallback"] is True
    assert result["wfa_verdict"] == "PASS"
    assert result["validated"] is False
    assert result["validation_status"] == "insufficient_evidence"
    assert learned == []

    decision = evaluate_optimization_candidate(
        strategy_id="S-g-fb",
        asset="BTC",
        strategy_type="rsi_momentum",
        current_params={"period": 14},
        candidate_params=result["best_params"],
        optimization_metrics={**result, "status": "succeeded"},
    )
    assert not decision.accepted


# --- 5. DSR swarm cluster routes unclassified ("other" / "") ----------------


def _insert_strategy(
    sid: str,
    *,
    type_: str = "mystery_alpha",
    symbol: str = "SOL/USDT",
    stage: str = "gauntlet",
    trades: int | None = None,
) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id, name, type, symbol, stage, source, origin_agent_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (sid, sid, type_, symbol, stage, "agent_register", "dev-agent"),
        )
        if trades is not None:
            conn.execute(
                "INSERT INTO backtest_results (result_id, strategy_id, result_type, metrics_json) "
                "VALUES (?, ?, ?, ?)",
                (f"bt-{sid}", sid, "backtest", json.dumps({"total_trades": trades})),
            )


def test_swarm_cluster_groups_other_and_empty_families(
    forven_db: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    _insert_strategy("S-other", type_="mystery_one")
    _insert_strategy("SF-other-1", type_="mystery_two", stage="rejected", trades=40)
    _insert_strategy("SF-other-btc", type_="mystery_three", symbol="BTC/USDT", stage="rejected", trades=40)
    _insert_strategy("SF-ema", type_="ema_cross", stage="rejected", trades=40)
    _insert_strategy("S-no-asset", type_="mystery_one", symbol="")

    breakdown = _swarm_cluster_breakdown("S-other", 0)
    assert breakdown["attempts"] == 1
    assert _swarm_cluster_attempts("S-no-asset", 0) == 0

    # Empty string family returned by infer_strategy_family normalizes to "other".
    monkeypatch.setattr(
        "forven.strategy_diversity.infer_strategy_family",
        lambda t, _rt, _n: "" if t == "mystery_one" else ("other" if t == "mystery_two" else "ema"),
    )
    assert _swarm_cluster_attempts("S-other", 0) == 1


def test_legacy_zero_pair_upgrades_and_a_new_explicit_opt_out_sticks(forven_db: object) -> None:
    from forven import api_core
    from forven.db import kv_get, kv_set
    from forven.gauntlet.settings import build_settings_snapshot

    old = api_core.seed_default_research_settings()
    zero = {"walkforward_purge_gap": 0, "walkforward_embargo_pct": 0.0}
    legacy = {
        "research_settings": old["research_settings"], **zero, "backtest_slippage_bps": 7.5,
        "max_concurrent_positions": 1,
    }
    kv_set("forven:settings", legacy)
    snapshot = build_settings_snapshot()["walk_forward"]
    assert snapshot["purge_gap"] == 6 and snapshot["embargo_pct"] == .02
    assert api_core.get_settings()["walkforward_embargo_pct"] == 0.02
    # GET is read-only. The ordinary startup seed persists the effective defaults.
    assert kv_get("forven:settings")["walkforward_embargo_pct"] == 0.0
    api_core.seed_default_research_settings()
    saved = kv_get("forven:settings")
    assert saved == {**legacy, "walkforward_purge_gap": 6, "walkforward_embargo_pct": 0.02}

    api_core._apply_settings_section("backtesting-defaults", zero)
    kv_set("forven:settings", {**kv_get("forven:settings"), "audit_log": []})
    api_core.seed_default_research_settings()
    assert build_settings_snapshot()["walk_forward"]["purge_gap"] == 0
    assert api_core.get_settings()["walkforward_embargo_pct"] == 0


@pytest.mark.parametrize(("gap", "embargo"), [(8, .03), (0, .01), (7, 0)])
def test_custom_validation_settings_survive_startup(forven_db: object, gap: int, embargo: float) -> None:
    from forven import api_core
    from forven.db import kv_set

    kv_set("forven:settings", {"walkforward_purge_gap": gap, "walkforward_embargo_pct": embargo})
    api_core.seed_default_research_settings()
    settings = api_core.get_settings()
    assert settings["walkforward_purge_gap"] == gap
    assert settings["walkforward_embargo_pct"] == embargo


def test_explicit_historical_zero_pair_survives_the_upgrade(forven_db: object) -> None:
    from forven import api_core
    from forven.db import kv_set

    kv_set("forven:settings", {
        "walkforward_purge_gap": 0, "walkforward_embargo_pct": 0,
        "audit_log": [{"id": "backtesting-defaults.walkforward_purge_gap", "from": 4, "to": 0}],
    })
    settings = api_core.seed_default_research_settings()
    assert settings["walkforward_purge_gap"] == settings["walkforward_embargo_pct"] == 0


def test_dated_history_reserves_gap_without_moving_the_confirmation_boundary(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.gauntlet.history import ResearchCalendar, optimization_history_requirements

    bars = _dated_frame(2_406)
    boundary = bars.index[-720]
    calendar = ResearchCalendar(boundary, bars.index[-1] + pd.Timedelta(hours=1), 100, 100)
    budget = optimization_history_requirements("S-plan", "1h", 100, {}, calendar=calendar)
    window = calendar.optimizer_window(budget)
    assert pd.Timestamp(window["start"]) == bars.index[0]
    assert budget["selection_purge_bars"] == 6
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda **kw: bars)
    monkeypatch.setattr(optimizer, "backtest_strategy", lambda **kw: _trial(1.5))
    monkeypatch.setattr(optimizer, "score_strategy", lambda _: 50.)
    monkeypatch.setattr(optimizer, "walk_forward", _stub_walk_forward_ok(bars))
    monkeypatch.setattr("forven.quant_skills_extractor.record_backtest_for_learning", lambda **kw: None)
    result = optimizer.optimize_strategy(
        "S-plan", asset="BTC", strategy_type="rsi_momentum", base_params={"period": 14},
        param_space={"period": [14]}, timeframe="1h", bars=len(bars),
        minimum_validation_bars=budget["minimum_validation_bars"],
        validation_not_before=window["validation_not_before"],
        start_date=window["start"], end_date=window["end"],
    )
    assert result["selection_window"]["bars"] == 1680
    assert result["validation_window"]["start"] == boundary.isoformat()
    assert calendar.permits_confirmation(result, "1h", None)
    assert not calendar.permits_confirmation({**result, "selection_purge_bars": 7}, "1h", None)
