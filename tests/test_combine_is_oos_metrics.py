from __future__ import annotations

import math

from forven import quick_screen_rule
from forven.strategy_lifecycle import combine_is_oos_metrics, _normalize_history_metrics


def _is_block(**overrides):
    base = {
        "total_trades": 60,
        "wins": 15,
        "losses": 45,
        "breakeven_trades": 0,
        "gross_profit": 1.20,
        "gross_loss": 1.80,
        "win_rate": 0.25,
        "profit_factor": 1.20 / 1.80,
        "total_return_pct": -0.10,
        "sharpe": -1.0,
        "max_drawdown_pct": 0.20,
        "avg_trade_pct": -0.001667,
        "avg_bars_held": 40.0,
        "backtest_months": 8.4,
        "annualized_return_pct": -0.140,
        "monthly_return_pct": -0.0119,
        "start_date": "2025-04-19T17:00:00+00:00",
        "end_date": "2025-12-30T20:00:00+00:00",
    }
    base.update(overrides)
    return base


def _oos_block(**overrides):
    base = {
        "total_trades": 20,
        "wins": 7,
        "losses": 13,
        "breakeven_trades": 0,
        "gross_profit": 0.60,
        "gross_loss": 0.50,
        "win_rate": 0.35,
        "profit_factor": 0.60 / 0.50,
        "total_return_pct": 0.05,
        "sharpe": 0.5,
        "max_drawdown_pct": 0.15,
        "avg_trade_pct": 0.0025,
        "avg_bars_held": 50.0,
        "backtest_months": 3.6,
        "annualized_return_pct": 0.175,
        "monthly_return_pct": 0.0139,
        "start_date": "2025-12-30T21:00:00+00:00",
        "end_date": "2026-04-19T16:00:00+00:00",
    }
    base.update(overrides)
    return base


def test_counts_and_ratios_are_exact_sums():
    combined = combine_is_oos_metrics(_is_block(), _oos_block())
    assert combined["total_trades"] == 80
    assert combined["wins"] == 22
    assert combined["losses"] == 58
    assert combined["breakeven_trades"] == 0
    assert math.isclose(combined["gross_profit"], 1.80, rel_tol=1e-9)
    assert math.isclose(combined["gross_loss"], 2.30, rel_tol=1e-9)
    assert math.isclose(combined["win_rate"], 22 / 80, rel_tol=1e-9)
    assert math.isclose(combined["profit_factor"], 1.80 / 2.30, rel_tol=1e-9)


def test_total_return_is_compounded():
    combined = combine_is_oos_metrics(_is_block(), _oos_block())
    expected = (1 + -0.10) * (1 + 0.05) - 1
    assert math.isclose(combined["total_return_pct"], expected, rel_tol=1e-9)


def test_cagr_uses_combined_duration():
    combined = combine_is_oos_metrics(_is_block(), _oos_block())
    assert math.isclose(combined["backtest_months"], 12.0, rel_tol=1e-9)
    expected_cagr = (1 + combined["total_return_pct"]) ** (12.0 / 12.0) - 1
    assert math.isclose(combined["annualized_return_pct"], expected_cagr, rel_tol=1e-9)


def test_weighted_averages_track_trade_count():
    combined = combine_is_oos_metrics(_is_block(), _oos_block())
    expected_avg_trade = (-0.001667 * 60 + 0.0025 * 20) / 80
    assert math.isclose(combined["avg_trade_pct"], expected_avg_trade, rel_tol=1e-6)
    expected_avg_bars = (40.0 * 60 + 50.0 * 20) / 80
    assert math.isclose(combined["avg_bars_held"], expected_avg_bars, rel_tol=1e-9)


def test_sharpe_is_month_weighted_and_flagged_approximate():
    combined = combine_is_oos_metrics(_is_block(), _oos_block())
    expected_sharpe = (-1.0 * 8.4 + 0.5 * 3.6) / 12.0
    assert math.isclose(combined["sharpe"], expected_sharpe, rel_tol=1e-9)
    assert combined["sharpe_is_approximation"] is True


def test_sharpe_reliable_uses_combined_trade_count():
    # OOS alone has only 7 trades (below the 20-trade threshold), but the
    # combined window has 21 trades — reliability must reflect the combined
    # count so the full-window Sharpe isn't hidden behind an em dash in the UI.
    combined = combine_is_oos_metrics(_is_block(total_trades=14), _oos_block(total_trades=7))
    assert combined["total_trades"] == 21
    assert combined["sharpe_is_reliable"] is True


def test_sharpe_reliable_false_when_combined_below_threshold():
    combined = combine_is_oos_metrics(_is_block(total_trades=10), _oos_block(total_trades=5))
    assert combined["total_trades"] == 15
    assert combined["sharpe_is_reliable"] is False


def test_max_dd_is_max_of_halves_and_flagged_approximate():
    combined = combine_is_oos_metrics(_is_block(max_drawdown_pct=0.30), _oos_block(max_drawdown_pct=0.10))
    assert math.isclose(combined["max_drawdown_pct"], 0.30, rel_tol=1e-9)
    assert combined["max_drawdown_is_approximation"] is True


def test_start_end_dates_span_full_window():
    combined = combine_is_oos_metrics(_is_block(), _oos_block())
    assert combined["start_date"] == "2025-04-19T17:00:00+00:00"
    assert combined["end_date"] == "2026-04-19T16:00:00+00:00"


def test_forge_and_history_display_the_same_window_as_the_combined_metrics() -> None:
    from forven.strategy_lifecycle import _compact_strategy_list_row

    first = _is_block()
    last = _oos_block()
    source = {**last, "annualized_return_reliable": False, "in_sample": first, "out_of_sample": last}
    for metrics in (_compact_strategy_list_row({"metrics": source})["metrics"], _normalize_history_metrics(source)):
        assert metrics["start_date"] == first["start_date"]
        assert metrics["end_date"] == last["end_date"]
        assert metrics["backtest_months"] == 12
        assert metrics["annualized_return_reliable"] is True
        assert math.isclose((1 + metrics["monthly_return_pct"]) ** 12 - 1, metrics["total_return_pct"])
        assert metrics["out_of_sample"]["start_date"] == last["start_date"]
        assert metrics["out_of_sample"]["backtest_months"] == last["backtest_months"]


def test_extreme_short_and_insolvent_windows_cannot_break_the_list_or_look_reliable() -> None:
    tiny = combine_is_oos_metrics(_is_block(backtest_months=0.0001, total_return_pct=0.6), {})
    assert tiny["annualized_return_reliable"] is False
    assert tiny["annualized_return_pct"] is None
    assert tiny["monthly_return_pct"] is None
    ruined = combine_is_oos_metrics(_is_block(total_return_pct=-1.5), {})
    assert ruined["annualized_return_pct"] is None
    assert ruined["monthly_return_pct"] is None
    assert ruined["annualized_return_reliable"] is False
    wiped = combine_is_oos_metrics(_is_block(total_return_pct=-1.0), {})
    assert wiped["annualized_return_pct"] == -1.0
    assert wiped["monthly_return_pct"] == -1.0


def test_split_metrics_never_inherit_missing_duration_or_returns_from_another_window() -> None:
    from forven.strategy_lifecycle import _compact_strategy_list_row

    for missing in ("backtest_months", "total_return_pct"):
        first = _is_block()
        del first[missing]
        last = _oos_block()
        source = {**last, "in_sample": first, "out_of_sample": last}
        actual = _compact_strategy_list_row({"metrics": source})["metrics"]
        assert actual.get("annualized_return_pct") is None
        assert actual.get("monthly_return_pct") is None
        assert actual["annualized_return_reliable"] is False
        if missing == "backtest_months":
            assert actual.get("backtest_months") is None
        assert actual["total_trades"] == first["total_trades"] + last["total_trades"]
        assert actual["out_of_sample"]["annualized_return_pct"] == last["annualized_return_pct"]


def test_handles_empty_inputs_without_dividing_by_zero():
    assert combine_is_oos_metrics({}, {}) == {}
    only_is = combine_is_oos_metrics(_is_block(), {})
    assert only_is["total_trades"] == 60
    assert math.isclose(only_is["total_return_pct"], -0.10, rel_tol=1e-9)
    only_oos = combine_is_oos_metrics({}, _oos_block())
    assert only_oos["total_trades"] == 20
    assert math.isclose(only_oos["total_return_pct"], 0.05, rel_tol=1e-9)


def test_zero_trades_gives_zero_ratios_not_nan():
    empty_is = {"total_trades": 0, "wins": 0, "losses": 0, "gross_profit": 0.0, "gross_loss": 0.0, "backtest_months": 8.4, "total_return_pct": 0.0}
    empty_oos = {"total_trades": 0, "wins": 0, "losses": 0, "gross_profit": 0.0, "gross_loss": 0.0, "backtest_months": 3.6, "total_return_pct": 0.0}
    combined = combine_is_oos_metrics(empty_is, empty_oos)
    assert combined["win_rate"] == 0.0
    assert combined["profit_factor"] == 0.0
    assert combined["avg_trade_pct"] == 0.0


def test_normalize_history_metrics_overwrites_legacy_oos_scalars_with_combined():
    raw = {
        "in_sample": _is_block(),
        "out_of_sample": _oos_block(),
        # Legacy OOS-flattened top-level scalars (what backtest.py writes today):
        "total_trades": 20,
        "win_rate": 0.35,
        "profit_factor": 1.20,
        "sharpe": 0.5,
        "max_drawdown_pct": 0.15,
        "total_return_pct": 0.05,
    }
    normalized = _normalize_history_metrics(raw)
    # Scalars now reflect combined (full window):
    assert normalized["total_trades"] == 80
    assert math.isclose(normalized["win_rate"], 22 / 80, rel_tol=1e-9)
    assert math.isclose(normalized["profit_factor"], 1.80 / 2.30, rel_tol=1e-9)
    # OOS-specific keys expose the right-side columns:
    assert math.isclose(normalized["out_of_sample_sharpe"], 0.5, rel_tol=1e-9)
    assert math.isclose(normalized["out_of_sample_annualized_return_pct"], 0.175, rel_tol=1e-9)
    # IS/OOS nested dicts are preserved untouched:
    assert normalized["in_sample"]["total_trades"] == 60
    assert normalized["out_of_sample"]["total_trades"] == 20
    # Approximation flags are present so the UI can render a tooltip:
    assert normalized["sharpe_is_approximation"] is True
    assert normalized["max_drawdown_is_approximation"] is True
    # Dedicated combined block is available:
    assert normalized["combined"]["total_trades"] == 80


def test_missing_exact_window_risk_cannot_become_a_legacy_pass() -> None:
    first = _is_block(sharpe=1.1, total_return_pct=.04, max_drawdown_pct=.175)
    later = _oos_block(max_drawdown_pct=.18)
    report = {"in_sample": first, "out_of_sample": later, "sharpe": .5, "max_drawdown_pct": .18}
    config = {"max_drawdown_pct": .30}
    # Legacy runs have neither a stored full path nor a key for it.
    assert quick_screen_rule.fair_sample_assessment(report, config) == ([], None)
    assert _normalize_history_metrics(report)["max_drawdown_is_approximation"]
    measured = quick_screen_rule.window_risk(first, later, {"sharpe": .7, "max_drawdown_pct": .3235})
    failures, missing = quick_screen_rule.fair_sample_assessment({**report, "window_risk": measured}, config)
    assert not missing and any("32.35%" in failure for failure in failures)
    for invalid in (None, {}, False, []):
        damaged = {**report, "window_risk": invalid}
        failures, missing = quick_screen_rule.fair_sample_assessment(damaged, config)
        assert failures == [] and missing and "drawdown" in missing and "Sharpe" in missing
        for view in (quick_screen_rule.whole_window(damaged), _normalize_history_metrics(damaged)):
            assert view["sharpe"] is None and view["max_drawdown_pct"] is None
            assert not view["sharpe_is_approximation"] and not view["max_drawdown_is_approximation"]
            assert not view["sharpe_is_reliable"]
        history = _normalize_history_metrics(damaged)
        assert history["sharpe_ratio"] is None and history["max_drawdown"] is None
        assert history["out_of_sample_sharpe"] == later["sharpe"]


def test_whole_confirmation_uses_only_scored_dates_and_preserves_risk() -> None:
    from forven.strategy_lifecycle import _compact_strategy_list_row

    last = _oos_block()
    for warmup in ({}, {"start_date": "2025-11-01", "end_date": "2025-12-30", "backtest_months": 2}):
        first = {"total_trades": 0, "total_return_pct": 0, "backtest_months": None, "start_date": None,
                 "end_date": None, "sharpe": 0, "max_drawdown_pct": 0, **warmup}
        data = {**last, "scored_window": "whole", "in_sample": first, "out_of_sample": last,
                "window_risk": quick_screen_rule.window_risk(first, last, {"sharpe": .73, "max_drawdown_pct": .16})}
        for result in (_normalize_history_metrics(data), _compact_strategy_list_row({"metrics": data})["metrics"]):
            assert result["start_date"] == last["start_date"] and result["end_date"] == last["end_date"]
            assert result["combined"]["duration_known"] and result["backtest_months"] == 3.6
            assert result["annualized_return_reliable"] and result["total_trades"] == 20
            assert math.isclose(result["annualized_return_pct"], 1.05 ** (12 / 3.6) - 1)
            assert result["sharpe"] == .73 and result["max_drawdown_pct"] == .16
        assert data["in_sample"] == first


def test_selected_backtest_owns_scoring_mode_and_duration(forven_db: object) -> None:
    import json

    from forven.db import get_db
    from forven.strategy_lifecycle import _compact_strategy_list_row, _enrich_strategy_rows_with_best_backtest

    first = {"total_trades": 0, "total_return_pct": 0, "start_date": None, "end_date": None, "backtest_months": None}
    last = _oos_block()
    row = {"id": "S31641", "stage": "paper", "symbol": "ADA/USDT", "timeframe": "4h",
           "metrics": {"in_sample": _is_block(), "out_of_sample": last, "scored_window": "split"}}
    with get_db() as conn:
        conn.execute("INSERT INTO strategies (id, name) VALUES ('S31641', 'ADA test')")
    for mode, saved, expected in [
        ("whole", {"scored_window": "whole", "in_sample": first, "out_of_sample": last}, 3.6),
        ("split", {"scored_window": "split", "in_sample": first, "out_of_sample": last}, None),
        ("split", {"scored_window": "split", "in_sample": {**first, "backtest_months": 8.4},
                   "out_of_sample": last}, 12),
        (None, {"total_trades": 20, "total_return_pct": 0.05}, None),
    ]:
        row["metrics"]["scored_window"] = "split" if mode == "whole" else "whole"
        with get_db() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO backtest_results
                   (strategy_id, result_id, result_type, symbol, timeframe, metrics_json, created_at)
                   VALUES ('S31641','bt-1','backtest','ADA/USDT','4h',?,'2026-05-01')""", (json.dumps(saved),)
            )
        enriched, = _enrich_strategy_rows_with_best_backtest([row])
        result = _compact_strategy_list_row(enriched)["metrics"]
        assert result.get("scored_window") == mode
        assert result.get("backtest_months") == expected
        if not mode:
            assert not result.get("start_date") and not result.get("in_sample")
