"""Selection, DSR, probation and promotion must agree on admissible backtests."""

from __future__ import annotations

import json

import pytest

from forven import policy, probation, transition_evidence
from forven.db import get_db
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.gauntlet import deflated_sharpe, tasks
from tests.test_reason_code_drift import _insert_strategy


def _run(
    sid: str, rid: str, *, kind: str = "backtest", config: dict | None = None, metrics: dict | None = None,
    trashed: bool = False, timeframe: str = "1h", created: str = "2026-02-01T12:00:00.900",
) -> None:
    with get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results
               (result_id,strategy_id,result_type,symbol,timeframe,metrics_json,config_json,created_at)
               VALUES (?,?,?,'BTC',?,?,?,?)""",
            (rid, sid, kind, timeframe, json.dumps(metrics or {"sharpe": 2.2, "total_trades": 50}),
             json.dumps({"engine_version": BACKTEST_ENGINE_VERSION, **(config or {})}), created),
        )
        if trashed:
            conn.execute("INSERT INTO backtest_result_trash VALUES (?, datetime('now'))", (rid,))


@pytest.mark.parametrize("options", [
    {"kind": "example", "config": {"what_if": True, "offline_example": True}},
    {"kind": "example"}, {"kind": "optimization"}, {"config": {"what_if": True}},
    {"config": {"offline_example": True}}, {"trashed": True},
])
def test_noncanonical_runs_never_set_a_market_or_probation_reference(forven_db: object, options: dict) -> None:
    sid = "S-VARIANT"
    _insert_strategy(sid)
    _run(sid, "variant", **options)
    with get_db() as conn:
        conn.execute("UPDATE strategies SET pinned_backtest_id='variant' WHERE id=?", (sid,))
        assert not transition_evidence.has_traded_backtest(conn, sid)
    assert tasks._existing_backtest_timeframes(sid, params={}) == set()
    assert tasks._best_sweep_result(sid, "1h", params={})[1] is None
    assert tasks._declared_tf_metrics_for_judgment(sid, "1h", params={}, since=None, as_of=None) == {}
    assert tasks._baseline_backtest_result(sid) is None
    assert deflated_sharpe._latest_backtest_row(sid) is None
    assert probation._reference_candidates(sid) == []
    assert policy.resolve_best_symbol_timeframe(sid)[:2] == (None, None)


@pytest.mark.parametrize("metrics, config", [
    ({"total_trades": 33, "status": "running"}, {}),
    ({"total_trades": 33}, {"status": "error"}),
    ({"total_trades": 33, "error": "worker timed out"}, {}),
    ({"total_trades": 0, "in_sample": {"total_trades": 40}, "out_of_sample": {"total_trades": 0}}, {}),
])
def test_unfinished_or_contradictory_trade_counts_are_not_canonical(
    forven_db: object, metrics: dict, config: dict,
) -> None:
    _insert_strategy("S-INVALID")
    _run("S-INVALID", "bad", metrics=metrics, config=config)
    with get_db() as conn:
        assert not transition_evidence.has_traded_backtest(conn, "S-INVALID")


def test_whole_sample_survives_the_confirmation_guard_and_short_history_limit(forven_db: object) -> None:
    sid = "S-TRADES"
    _insert_strategy(sid)
    metrics = {"total_trades": 0, "is": {"metrics": {"total_trades": 25}}, "oos": {"total_trades": 0}}
    _run(sid, "canonical", metrics=metrics, created="2026-02-01T12:00:00.001")
    for i in range(52):
        _run(sid, f"what-if-{i}", config={"what_if": True}, metrics={"total_trades": 0})
    with get_db() as conn:
        assert transition_evidence.has_traded_backtest(conn, sid)
    assert deflated_sharpe._latest_backtest_row(sid)["result_id"] == "canonical"
    assert tasks._baseline_backtest_result(sid)["result_id"] == "canonical"
    assert [row["result_id"] for row in probation._reference_candidates(sid)] == ["canonical"]
