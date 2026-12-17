"""Execution-profile selection must respect the active per-trade risk cap (2026-07-06).

Stamped profiles run with enforce_risk_caps=False (kernel parity: paper/live
mirror the frozen engine), so can_open's Rule 0b never re-checks them. The
selection grid defaulted to max_risk=0.05 and the promotion stamp site passed
nothing, so 3% profiles were frozen onto paper strategies against a 2%
testnet cap (S05215 open paper trade at risk_per_trade=0.03; two risk-audit
bug reports in one cycle).
"""

from __future__ import annotations

import json

import pytest

from forven.db import get_db, kv_set
from forven.exchange.risk import max_risk_per_trade_limit
from forven.strategies import sizing
from forven.strategies.execution_selection import _stop_risk, candidate_profiles


def test_candidate_grid_honors_max_risk():
    for lean in (False, True):
        grid = candidate_profiles(max_risk=0.02, lean=lean)
        risks = {p.get("risk_per_trade") for p in grid if isinstance(p, dict) and "risk_per_trade" in p}
        assert risks, "grid should include risk-based profiles"
        assert max(risks) <= 0.02, risks


@pytest.mark.parametrize("leverage", [1.0, 2.0, 5.0])
def test_candidate_cap_bounds_nominal_loss_at_stop_for_all_sizing_modes(leverage: float) -> None:
    # Verify against the same margin and stop functions as execution_kernel.
    # Kelly can approach its multiplier on a near-perfect history. A fixed
    # dollar margin can reach full equity when the account shrinks.
    samples = candidate_profiles(max_risk=.05, leverage=1.0) + [
        {"sizing_mode": "fixed", "fixed_size": 5000, "stop_loss_pct": 5},
    ]
    for candidate in samples:
        ec = sizing.normalize_execution_controls(candidate) or sizing.default_controls()
        risk = _stop_risk(candidate, leverage)
        assert risk is not None
        for atr in (None, .1, 4., 25.):
            stop = sizing.entry_stop_dist_pct(ec, entry_price=100, atr_value=atr)
            assert stop is not None
            margin = sizing.size_fraction(
                ec, stop, leverage=leverage, initial_capital=10_000,
                closed_gross=[.01] * 99 + [-.0001], current_equity=2_000,
            )
            assert margin * stop * leverage <= risk + 1e-12
    grid = candidate_profiles(max_risk=.02, leverage=leverage)
    assert all(_stop_risk(p, leverage) <= .02 for p in grid)
    assert all(p is None or p["sizing_mode"] != "full" for p in grid)
    assert any(p and p["sizing_mode"] == "kelly" for p in grid) is (leverage == 1.)


def test_subpercent_cap_never_rounds_up() -> None:
    grid = candidate_profiles(max_risk=.00999)
    assert all(_stop_risk(p, 1.) <= .00999 for p in grid if p is not None)


def test_max_risk_per_trade_limit_honors_operator_override(forven_db):
    # default testnet profile
    assert max_risk_per_trade_limit() == 0.02
    kv_set("forven:settings", {"max_risk_per_trade_pct": 1.5})
    assert max_risk_per_trade_limit() == 0.015


def test_promotion_stamp_site_passes_the_active_cap(forven_db, monkeypatch):
    from forven.gauntlet import tasks as gauntlet_tasks

    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id, name, type, status, stage, owner, symbol, timeframe, params, metrics) "
            "VALUES ('s-cap-stamp', 's-cap-stamp', 'rsi_momentum', 'gauntlet', 'gauntlet', 'brain', 'BTC', '1h', '{}', '{}')",
        )
    kv_set("forven:settings", {"max_risk_per_trade_pct": 1.5})

    captured: dict = {}

    def _fake_select(**kwargs):
        captured.update(kwargs)
        return {
            "chosen": None,
            "chosen_label": "default",
            "chosen_score": 0.0,
            "objective": "sharpe",
            "n_candidates": 1,
            "n_eligible": 1,
        }

    monkeypatch.setattr(
        "forven.strategies.execution_selection.select_execution_profile", _fake_select
    )
    monkeypatch.setattr(gauntlet_tasks, "_workflow_optimization_windows", lambda _: (
        {"start": "2025-01-01", "end": "2025-05-01"}, {"start": "2025-05-02", "end": "2025-10-01"},
    ))

    result = gauntlet_tasks._select_and_persist_execution_profile({}, "s-cap-stamp")
    assert result.get("skipped") is False
    assert captured.get("max_risk") == 0.015

    # marker persisted so retries skip the sweep
    with get_db() as conn:
        row = conn.execute("SELECT metrics FROM strategies WHERE id = 's-cap-stamp'").fetchone()
    metrics = json.loads(row["metrics"])
    assert "gauntlet_selected_execution_profile" in metrics
