"""Prospective paper milestones are separate from incumbent entry permission."""

import sqlite3
from decimal import Decimal as D
from pathlib import Path

import pytest

from forven.portfolio.ledger import Conflict
from forven.portfolio.pool_paper import (
    DAY,
    PaperPolicy,
    Prerequisites,
    Sample,
    Tracking,
    record,
    register,
    review,
)
from forven.portfolio.schema import install

SCOPE = "simulation"
SPEC = Tracking(
    strategy="S",
    result="b",
    asset="BTC",
    source="fp",
    engine="v1",
    family="f",
    timeframe="4h",
    contract="c",
    pace="1",
    started_ms=100,
    bound_ms=200,
    promotion_evidence=True,
    policy=PaperPolicy.preset(),
)
GATE = Prerequisites(
    blockers=(),
    fit="trial",
    backtest_coverage="2",
    matching_cost_trades=0,
    paper_coverage=None,
    min_cost_multiple=2,
    min_paper_alternative=10,
    current_policy_pass=True,
    sealed="pass",
    margin_history=("-0.02",) * 10,
)


def setup_book(
    path: str | Path = ":memory:", spec: Tracking = SPEC
) -> sqlite3.Connection:
    c = sqlite3.connect(path)
    install(c)
    c.execute("BEGIN IMMEDIATE")
    register(c, SCOPE, spec)
    return c


def event(
    c: sqlite3.Connection, kind: str, at: int, cycle: str | None = None, **opts: object
) -> Sample:
    key = SPEC.key
    e = Sample(
        **{
            "reference": key,
            "market": "BTC",
            "kind": kind,
            "cycle": cycle,
            "at_ms": at,
            "event_id": f"{kind}-{cycle}-{at}",
            **opts,
        }
    )
    assert record(c, SCOPE, key, e, at)
    assert not record(c, SCOPE, key, e, at)
    return e


def close(
    c: sqlite3.Connection, idx: int, net: str = "0.01", **overrides: object
) -> None:
    cycle = str(idx)
    event(c, "signal", 1000 + 10 * idx, cycle)
    event(c, "partial", 1001 + 10 * idx, cycle)
    event(
        c,
        "settled",
        1002 + 10 * idx,
        cycle,
        **{
            "flat": True,
            "reconciled": True,
            "costs_complete": True,
            "net_equity_return": net,
            "net_margin_return": net,
            **overrides,
        },
    )


@pytest.mark.parametrize(
    "pace,band",
    [
        (None, None),
        ("0", None),
        ("2.999", "slow"),
        ("3", "regular"),
        ("11.999", "regular"),
        ("12", "fast"),
    ],
)
@pytest.mark.parametrize("name", ["balanced", "faster", "stricter"])
def test_exact_pace(pace: str | None, band: str | None, name: str) -> None:
    policy = PaperPolicy.preset(name)
    assert policy.target(None if pace is None else D(pace)) == (
        getattr(policy, band) if band else None
    )


def test_coverage_cannot_double_count_or_fill_outages() -> None:
    c = setup_book()
    end = 200 + 14 * DAY
    event(c, "coverage", end, start_ms=0)
    event(c, "coverage", end - 1, start_ms=1)
    event(c, "outage", 2 * DAY, start_ms=DAY)
    close(c, 1)
    out = review(c, SCOPE, SPEC.key, end, GATE, commit=True)
    assert out.elapsed_ms == 13 * DAY and out.blockers == ("monitoring_days",)
    event(c, "coverage", end + DAY, start_ms=end)
    event(c, "signal", 100, "pre")
    event(c, "settled", 150, "pre")
    close(c, 2, forced=True)
    close(c, 3, market="ETH")
    close(c, 4, reference="wrong")
    event(c, "signal", 2000, "5")
    event(c, "refused", 2001, "5")
    out = review(c, SCOPE, SPEC.key, end + DAY, GATE, commit=True)
    assert (
        out.trips == 1
        and out.refused == 1
        and out.excluded
        == {"pre_binding": 1, "forced": 1, "wrong_binding": 2, "refused": 1}
    )
    assert out.qualified and out.checkpoint == 1 and out.skipped == ()


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"fit": "neither"}, "fit_neither"),
        ({"fit": "unknown"}, "fit_unknown"),
        ({"backtest_coverage": "1.999"}, "cost_coverage"),
        ({"backtest_coverage": None}, "cost_unknown"),
        ({"min_cost_multiple": D("2.01")}, "cost_coverage"),
        ({"blockers": ("robustness_missing",)}, "robustness_missing"),
    ],
)
def test_no_burn_on_cheap_hold(changes: dict, reason: str) -> None:
    c = setup_book()
    end = 200 + 14 * DAY
    event(c, "coverage", end, start_ms=0)
    close(c, 1)
    out = review(
        c,
        SCOPE,
        SPEC.key,
        end,
        Prerequisites.model_validate({**GATE.model_dump(), **changes}),
        commit=True,
    )
    assert reason in out.blockers
    assert not review(c, SCOPE, SPEC.key, end, GATE).qualified
    assert not c.execute("SELECT * FROM pool_reviews").fetchall()
    out = review(
        c,
        SCOPE,
        SPEC.key,
        end,
        GATE.model_copy(update={"sealed": "pending"}),
        commit=True,
    )
    assert out.status == "passed" and not out.qualified
    assert review(c, SCOPE, SPEC.key, end, GATE, commit=True).qualified
    assert not review(
        c, SCOPE, SPEC.key, end, GATE.model_copy(update={"current_policy_pass": False})
    ).qualified
    assert len(c.execute("SELECT * FROM pool_reviews").fetchall()) == 1


def test_last_window_is_one_full_prefix_across_restart(tmp_path: Path) -> None:
    path = tmp_path / "p.db"
    c = setup_book(path)
    end = 200 + 14 * DAY
    for i in range(8):
        close(c, i, "-.01")
    event(c, "coverage", end, start_ms=100)
    out = review(c, SCOPE, SPEC.key, end, GATE, commit=True)
    assert (
        out.checkpoint == 4
        and out.status == "parked"
        and out.trips == 8
        and out.skipped == (1, 2)
    )
    assert out.shadow_in_band and out.net == D(".99") ** 8 - 1
    c.commit()
    c.close()
    c = setup_book(path)
    with pytest.raises(Conflict, match="frozen"):
        register(
            c, SCOPE, SPEC.model_copy(update={"policy": PaperPolicy.preset("faster")})
        )
    assert review(c, SCOPE, SPEC.key, end, GATE, commit=True) == out
    close(c, 10, "1")
    assert review(c, SCOPE, SPEC.key, end, GATE, commit=True) == out
    assert len(c.execute("SELECT * FROM pool_reviews").fetchall()) == 1


def test_measured_failures_once_and_only_with_new_prefix() -> None:
    c = setup_book()
    end = 200 + 14 * DAY
    event(c, "coverage", end, start_ms=0)
    for i, n in enumerate((1, 2, 3, 4)):
        close(c, i, "-.03")
        out = review(c, SCOPE, SPEC.key, end, GATE, commit=True)
        if n == 3:
            assert out.status == "waiting"
        else:
            assert out.checkpoint == n and out.shadow_in_band is False
        assert not review(c, SCOPE, SPEC.key, end, GATE, commit=True).qualified
    assert (
        out.status == "parked"
        and c.execute("SELECT COUNT(*) FROM pool_reviews").fetchone()[0] == 3
    )


def test_alternative_cost_hurdle_and_incomplete_costs() -> None:
    c = setup_book()
    end = 200 + 14 * DAY
    event(c, "coverage", end, start_ms=0)
    gate = GATE.model_copy(
        update={
            "paper_coverage": D(2),
            "matching_cost_trades": 10,
            "backtest_coverage": None,
        }
    )
    for i in range(9):
        close(c, i)
    assert review(c, SCOPE, SPEC.key, end, gate, commit=True).blockers == (
        "cost_unknown",
    )
    close(c, 9)
    assert review(c, SCOPE, SPEC.key, end, gate, commit=True).qualified
    close(c, 10, costs_complete=False)
    assert (
        "missing_costs" in review(c, SCOPE, SPEC.key, end, gate, commit=True).blockers
    )


def test_ambiguous_or_divergent_events_hold() -> None:
    c = setup_book(spec=SPEC.model_copy(update={"promotion_evidence": False}))
    end = 200 + 14 * DAY
    event(c, "coverage", end, start_ms=0)
    close(c, 1)
    e = event(c, "settled", 1013, "1")
    with pytest.raises(Conflict, match="paper_event_changed"):
        record(c, SCOPE, SPEC.key, e.model_copy(update={"forced": True}), end)
    event(c, "missed", 2000, "2")
    event(c, "signal", 2100, "3")
    event(c, "no_fill", 2200, "3")
    out = review(c, SCOPE, SPEC.key, end, GATE, commit=True)
    assert {"decision_mismatch", "ambiguous_cycle", "paper_only"} <= set(out.blockers)
    assert out.trips == 0 and out.no_fills == 1
