"""Isolated tests for portfolio_fit (coverage brief, correlation/side gates, dynamic sizing)."""

from __future__ import annotations

from decimal import Decimal

from forven import paper_door, shared_pool
from forven.gauntlet import portfolio_fit as pf


def test_evaluate_side_expectancy_catches_persistent_losing_leg() -> None:
    # Single-direction strategy always passes
    single = pf.evaluate_side_expectancy({"by_side": {"short": {"trades": 30, "total_return_pct": 12.0, "profit_factor": 1.8}}})
    assert single["bidirectional"] is False and single["verdict"] == "PASS"

    # Bidirectional with noisy small losing leg (<15 trades, no split failure) passes
    small_hedge = pf.evaluate_side_expectancy({
        "by_side": {
            "long": {"trades": 9, "total_return_pct": -1.2, "profit_factor": 0.80},
            "short": {"trades": 28, "total_return_pct": 15.0, "profit_factor": 2.1},
        }
    })
    assert small_hedge["bidirectional"] is True and small_hedge["verdict"] == "PASS"

    # Bidirectional losing in BOTH IS and OOS with >=15 trades fails
    persistent = pf.evaluate_side_expectancy({
        "by_side": {
            "long": {"trades": 16, "total_return_pct": -4.0, "profit_factor": 0.72},
            "short": {"trades": 24, "total_return_pct": 18.0, "profit_factor": 2.0},
        },
        "in_sample": {"by_side": {"long": {"trades": 8, "total_return_pct": -2.1}}},
        "out_of_sample": {"by_side": {"long": {"trades": 8, "total_return_pct": -1.9}}},
    })
    assert persistent["verdict"] == "FAIL"
    assert persistent["failing_sides"][0]["side"] == "long"
    assert persistent["failing_sides"][0]["reason"] == "persistent_is_oos_negative"

    # Bidirectional with >=20 trades, negative net return, PF < 0.85 fails even without IS/OOS split
    agg_fail = pf.evaluate_side_expectancy({
        "by_side": {
            "long": {"trades": 22, "total_return_pct": -5.5, "profit_factor": 0.70},
            "short": {"trades": 25, "total_return_pct": 19.0, "profit_factor": 2.2},
        }
    })
    assert agg_fail["verdict"] == "FAIL"
    assert agg_fail["failing_sides"][0]["reason"] == "aggregate_negative_pf"


def test_paper_door_enforces_portfolio_fit_defaults() -> None:
    resolved = paper_door.resolve({})
    assert resolved["portfolio_correlation"] == paper_door.ENFORCE
    assert resolved["side_expectancy"] == paper_door.ENFORCE
    assert resolved["max_peer_correlation"] == 0.60
    assert resolved["min_replacement_sharpe_lift"] == 1.25


def test_open_book_correlation_multiplier_and_dynamic_sizing(monkeypatch) -> None:
    # Empty open book -> boosts to 1.25x (25% around 20% base -> $250 on $1,000)
    empty = pf.open_book_correlation_multiplier("S_A", [])
    assert empty["multiplier"] == 1.25
    basis_empty, meta_empty = shared_pool.dynamic_sizing_amount(
        1000, "S_A", [], settings={"live_allocator": "pool"}
    )
    assert basis_empty == Decimal("250.00")
    assert meta_empty["effective_share_pct"] == 25.0

    # Mock cohort bundle with correlated peer S_B (rho=0.80) and orthogonal S_C (rho=-0.10)
    fake_bundle = {
        "returns": {"S_A": {1: 0.01}, "S_B": {1: 0.01}, "S_C": {1: -0.01}},
        "pairwise_corr": {
            ("S_A", "S_B"): 0.80, ("S_B", "S_A"): 0.80,
            ("S_A", "S_C"): -0.10, ("S_C", "S_A"): -0.10,
        },
    }
    monkeypatch.setattr(pf, "_build_cohort_bundle", lambda ids, force_refresh=False: fake_bundle)

    # Orthogonal peer open -> stays at 1.25x ($250)
    ortho = pf.open_book_correlation_multiplier("S_A", ["S_C"])
    assert ortho["multiplier"] == 1.25 and ortho["open_corr_sum"] == 0.0

    # One correlated peer open (rho=0.80) -> 1.25 / (1 + 0.5*0.80) = 0.8929x (~17.86% share)
    corr1 = pf.open_book_correlation_multiplier("S_A", ["S_B"])
    assert abs(corr1["multiplier"] - (1.25 / 1.40)) < 1e-3

    # Highly crowded open book -> clamps cleanly at 0.75x floor ($150 on $1,000)
    fake_crowded = {
        "returns": {"S_A": {1: 0.01}, "S_B": {1: 0.01}, "S_D": {1: 0.01}, "S_E": {1: 0.01}},
        "pairwise_corr": {
            ("S_A", "S_B"): 0.80, ("S_A", "S_D"): 0.80, ("S_A", "S_E"): 0.80,
        },
    }
    monkeypatch.setattr(pf, "_build_cohort_bundle", lambda ids, force_refresh=False: fake_crowded)
    basis_crowded, meta_crowded = shared_pool.dynamic_sizing_amount(
        1000, "S_A", ["S_B", "S_D", "S_E"], settings={"live_allocator": "pool"}
    )
    assert basis_crowded == Decimal("150.00")
    assert meta_crowded["multiplier"] == 0.75

    # Unknown new strategy -> fails open cleanly to neutral 1.0x ($200 on $1,000)
    basis_new, meta_new = shared_pool.dynamic_sizing_amount(
        1000, "S_BRAND_NEW", ["S_B"], settings={"live_allocator": "pool"}
    )
    assert basis_new == Decimal("200.00")
    assert meta_new["multiplier"] == 1.0
    assert meta_new["reason"] == "no_return_history"
