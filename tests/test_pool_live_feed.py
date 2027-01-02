"""Closed-bar observation without a user profile, orders, simulator clock or new research."""

from __future__ import annotations
from typing import Any
import pandas as pd
import pytest
from forven import scanner, probation
from forven.exchange.pool_live import feed
from forven.exchange.pool_live.authority import Candidate
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import identity
from forven.robustness import engine
from forven.strategies.base import DirectionalSignals
from forven.strategies import execution_kernel as kernel
from forven.strategies.sizing import normalize_execution_controls
from tests.pool_pilot import Pilot


@pytest.fixture
def fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Pilot, Candidate, dict[str, Any], pd.DataFrame, kernel.KernelResult]:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    lab = Pilot()
    c = lab.m.cohort[0]
    raw = {
        "trade_mode": "long_only",
        "execution_model": "shared_kernel",
        "initial_capital": 2000,
        "leverage": 1,
        "execution_controls": {
            "sizing_mode": "fraction",
            "risk_per_trade": 0.01,
            "stop_loss_pct": 5,
            "take_profit_pct": 20,
        },
    }
    ec = normalize_execution_controls(raw["execution_controls"])
    t = c.tracking.model_copy(update={"source": identity("accepted-execution-v1", raw)})
    c = c.model_copy(update={"tracking": t})
    idx = pd.date_range(
        end=pd.Timestamp(lab.now - 500 - 14400000, unit="ms", tz="UTC"),
        periods=36,
        freq="4h",
    )
    df = pd.DataFrame(
        {"open": 100000, "high": 100100, "low": 99900, "close": 100022}, index=idx
    )
    sig = DirectionalSignals.empty(idx)
    sig.long_entries.iloc[[-7, -1]] = True
    sig.long_exits.iloc[-12] = True
    walk = kernel.simulate(
        df,
        sig,
        2,
        1,
        regimes=None,
        round_trip_drag=0,
        trade_mode="long_only",
        allowed_modes=("long",),
        ec=ec,
        initial_capital=2000,
    )
    return lab, c, raw, df, walk


def test_last_bar_independent_of_simulated_occupancy(fixture: tuple) -> None:
    lab, c, raw, df, walk = fixture
    assert "long" in walk.open_positions and not walk.pending_entries
    r = feed.project(c, raw, df, walk, lab.now, 1000)
    assert (
        r.entry == "long"
        and r.reference == 100022
        and r.exits == {"long": lab.now - 500 - 11 * 14400000}
    )
    late = feed.project(c, raw, df, walk, lab.now + 501, 1000)
    assert (
        late.entry is None
        and late.blocked == "closed_bar_expired"
        and late.exits == r.exits
    )


@pytest.mark.parametrize(
    "kind",
    [
        "gap",
        "mixed",
        "stale",
        "forming",
        "incomplete",
        "wrong_controls",
        "wrong_time",
        "other_contract",
        "missing_exit",
    ],
)
def test_reject_unproven_bar(fixture: tuple, kind: str) -> None:
    lab, c, raw, df, walk = fixture
    now = lab.now
    if kind == "gap":
        df = df.drop(df.index[1])
    if kind == "mixed":
        df = df.iloc[::-1]
    if kind == "stale":
        now += 14400000
    if kind == "forming":
        now -= 501
    if kind == "incomplete":
        walk.entry_signals = None
    if kind == "wrong_controls":
        walk.ec["risk_per_trade"] = 0.04
    if kind == "wrong_time":
        walk.entry_signals["long"]["signal_time"] = str(df.index[-2])
    if kind == "other_contract":
        raw["leverage"] = 2
    if kind == "missing_exit":
        walk.exit_signals = {}
    with pytest.raises(Conflict):
        feed.project(c, raw, df, walk, now, 1000)


def test_observe_only_exits_before_dispatch(
    fixture: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven.strategies import paper_reconcile

    lab, c, raw, df, walk = fixture
    strat = {
        "from_db": True,
        "stage": "paper",
        "asset": "BTC",
        "timeframe": "4h",
        "execution_contract": raw,
        "paper_certified": True,
    }
    monkeypatch.setattr(scanner, "fetch_candles", lambda *a, **kw: df)
    monkeypatch.setattr(scanner, "_kernel_walk_cache_get", lambda *a: (df, walk))
    monkeypatch.setattr(scanner, "_kernel_walk_cache_key", lambda *a, **kw: "frozen")
    monkeypatch.setattr(
        scanner,
        "_kernel_execution_assumptions",
        lambda *a: {"fee_bps": 4, "slippage_bps": 2, "include_funding": True},
    )
    monkeypatch.setattr(scanner, "_paper_kernel_history_bars", lambda: 36)
    monkeypatch.setattr(
        paper_reconcile,
        "reconcile",
        lambda *a, **kw: pytest.fail("dispatched a paper trade"),
    )
    monkeypatch.setattr(probation, "entry_check", lambda *a, **kw: {"eligible": True})
    r = feed.walk_one(c, strat, 1000, lambda: lab.now)
    assert r.blocked == "promotion_review_held" and r.exits and not r.review
    with pytest.raises(Conflict):
        feed.walk_one(c, dict(strat, paper_test_simulation=True), 1000, lambda: lab.now)


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "changed_version",
        "bad_seal",
        "exempt",
        "label_pass",
        "dsr",
        "mismatch",
        "directions",
    ],
)
def test_fresh_binding_required(
    fixture: tuple, monkeypatch: pytest.MonkeyPatch, fault: str | None
) -> None:
    lab, c, raw, df, walk = fixture
    rev = lab.review()
    b = rev.basis.model_copy(update={"source": c.tracking.source})
    if fault == "dsr":
        del b.checks["deflated_sharpe"]

    def entry(s: str, **kw: bool) -> dict:
        assert s == c.tracking.strategy and kw == dict(
            submit_holdout=False, submit_holdout_when_clear=False
        )
        return {
            "strategy_id": s,
            "pool_basis": b,
            "pool_evidence_version": c.report_version,
            "eligible": fault == "label_pass",
        }

    monkeypatch.setattr(probation, "entry_check", entry)
    monkeypatch.setattr(probation, "config", lambda: {})
    monkeypatch.setattr(probation, "_strategy_row", lambda s: {"id": s})
    monkeypatch.setattr(
        probation,
        "_binding",
        lambda s: (raw, "invalid" if fault == "mismatch" else None),
    )
    monkeypatch.setattr(
        probation,
        "admission_version",
        lambda s: "new" if fault == "changed_version" else c.report_version,
    )
    monkeypatch.setattr(
        engine,
        "holdout_state",
        lambda s, *, check_budget: {
            "state": "exempt" if fault == "exempt" else "pass",
            "result_id": "unbound"
            if fault == "bad_seal" or check_budget
            else c.holdout,
        },
    )
    if fault == "directions":
        c = c.model_copy(update={"directions": ("long", "short")})
    if not fault:
        assert (
            feed.research(c, lambda: lab.now, 1000, initial=True).held_result
            == c.holdout
        )
    else:
        with pytest.raises(Conflict):
            feed.research(c, lambda: lab.now, 1000, initial=True)


def test_member_error_preserves_other_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_pool_live_offsets import Pair
    from forven.sim import clock
    from forven.exchange.pool_live import signals

    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    l = Pair()
    l.open_pair()
    monkeypatch.setattr(scanner, "_load_deployed_strategies", lambda: {})
    monkeypatch.setattr(scanner, "_paper_test_mode_enabled", lambda: False)
    monkeypatch.setattr(clock, "is_sim_active", lambda: False)
    original = l.order(0, close=True).scan

    def inspect(c: object, *args: object, **kwargs: object) -> signals.Indication:
        if c == l.m.cohort[1]:
            raise ValueError("quarantined research")
        return original.reports[0]

    monkeypatch.setattr(feed, "walk_one", inspect)
    reading = feed.sample(l.m, l.v.clock)
    assert reading.failed == ("beta",) and len(reading.reports) == 1
    scan = original.model_copy(
        update={"reports": reading.reports, "failed": reading.failed}
    )
    source = signals.Source(
        scan=scan, seal=l.seal("signal", scan.key, end=l.now + 1000)
    )
    source.validate_for(l.session, l.now, entry=False)
    with pytest.raises(Conflict):
        source.validate_for(l.session, l.now, entry=True)
    step = l.runner.evaluate(l.runner.inspect(), source)
    assert [(m.strategy_id, m.outcome) for m in step.frame.batch.members] == [
        ("alpha", "no_signal"),
        ("beta", "failed"),
    ]
    assert step.frame.due and not step.frame.decisions
