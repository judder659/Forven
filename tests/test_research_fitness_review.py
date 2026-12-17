"""Fitness diagnostics never change the source of truth or assign eligibility."""

from __future__ import annotations

import json

import pytest

from forven import brain, db
from forven.strategies import fitness
from tests.test_engine_provenance import _strategy

_MEASURED = {
    "sharpe": 1.5, "total_return_pct": .09, "max_drawdown_pct": .04, "win_rate": .6,
    "profit_factor": 1.7, "total_trades": 60,
}


def test_legacy_review_cannot_stamp_empty_or_good_scores_as_promotions(forven_db: object) -> None:
    empty = _strategy("quick_screen", "Empty")
    measured = _strategy("gauntlet", "Measured")
    protected = [_strategy(stage, stage) for stage in ("paper", "probation", "live_graduated", "archived", "rejected")]
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET metrics=?,verdict=? WHERE id<>?",
                     (json.dumps(_MEASURED), '{"certified":true}', empty))
        before = [tuple(row) for row in conn.execute("SELECT * FROM strategies ORDER BY id")]

    reviewed = brain.run_strategy_review()
    candidates = reviewed["candidates"]
    assert reviewed["actions"] == []
    assert not any(candidates[k] for k in ("promote_to_paper", "promote_to_deploy", "retire"))
    rows = {r["id"]: r for r in candidates["all"]}
    assert not set(protected) & rows.keys()
    assert rows[empty]["verdict"] == "missing_evidence"
    assert rows[measured]["verdict"] == "research" and rows[measured]["fitness"] > 0
    with db.get_db() as conn:
        assert [tuple(row) for row in conn.execute("SELECT * FROM strategies ORDER BY id")] == before
        assert not conn.execute("SELECT 1 FROM approvals").fetchone()


@pytest.mark.parametrize("invalid", [None, "bad json", {}, {"status": "running", **_MEASURED},
                                     {**_MEASURED, "sharpe": float("nan")}, {**_MEASURED, "total_trades": 1}])
def test_partial_backtest_cannot_break_a_report_or_claim_eligibility(forven_db: object, invalid: object) -> None:
    rows = fitness.evaluate_all(results={"bad": {"metrics": invalid}, "ok": {"metrics": _MEASURED}})
    assert [r["verdict"] for r in rows] == ["research", "missing_evidence"]
    assert rows[1]["metrics"] == {}
    assert rows[1]["fitness"] == 0
