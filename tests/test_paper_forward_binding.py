"""Forward merit belongs to the accepted execution, exposure still counts toward losses."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from forven import api_core, db, evolution, paper_pool, pipeline_explain, policy, probation
from forven.db import get_db
from forven.gauntlet import deflated_sharpe
from tests.test_probation import _strategy, _trade
from tests.test_probation import admission_env as admission_env

_backtest_pace = policy._backtest_pace
_backtest_returns = probation.backtest_returns
_evaluate_live_evidence = policy.evaluate_live_evidence


@pytest.fixture
def accepted(admission_env: dict, monkeypatch: pytest.MonkeyPatch) -> str:
    probation.invalidate_reference_cache()
    _strategy(metrics={"avg_trade_pct": 0.2, "total_trades": 200})
    with get_db() as conn:
        conn.execute("UPDATE strategies SET pinned_backtest_id='newer'")
        for rid, trades, avg in (("validated", 60, 0.0001), ("newer", 300, 0.1)):
            conn.execute(
                """INSERT INTO backtest_results
                   (result_id, strategy_id, result_type, symbol, timeframe, metrics_json, config_json)
                   VALUES (?, 'S1', 'backtest', 'BTC/USDT', '4h', ?, '{}')""",
                (rid, json.dumps({"total_trades": trades, "avg_trade_pct": avg, "backtest_months": 12})),
            )
        since = conn.execute("SELECT stage_changed_at FROM strategies WHERE id='S1'").fetchone()[0]
        conn.execute("INSERT INTO strategy_events(strategy_id, from_state, to_state) VALUES ('S1','gauntlet','paper')")
    for i in range(5):
        _trade("S1", tid=f"t{i}")
    with get_db() as conn:
        conn.execute("UPDATE trades SET fill_entry_price=100, fill_exit_price=100.1")
    monkeypatch.setattr(policy, "_backtest_pace", _backtest_pace)
    monkeypatch.setattr(policy, "evaluate_live_evidence", _evaluate_live_evidence)
    monkeypatch.setattr(probation, "backtest_returns", _backtest_returns)
    monkeypatch.setattr(api_core, "get_backtest_result", lambda *a, **kw: {"trades": []})
    monkeypatch.setattr(deflated_sharpe, "trade_returns_for_row", lambda row, cfg: (
        [0.02, -0.005, 0.01] * 10, {"result_id": row["result_id"]},
    ))
    return since


def test_cost_checks_use_the_same_confirmation_and_current_fills(accepted: str) -> None:
    report = probation.entry_check("S1")
    assert report["trades_per_month"] == 5
    [thin] = report["failing"]
    assert thin["key"] == "edge_covers_costs"
    edge = policy.paper_forward_record("S1", accepted).retirement_edge("S1", 5)
    assert edge and edge["backtest_coverage"] == thin["backtest_coverage"] == pytest.approx(1 + .0001 / .0013)
    assert edge["coverage"] == thin["paper_coverage"] == pytest.approx(.001 / .0013)
    with get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=json_set(signal_data, '$.validation_result_id','older') WHERE id='t0'")
    assert policy.paper_forward_record("S1", accepted).retirement_edge("S1", 5) is None
    assert probation.entry_check("S1")["confirmation"]["matched"] == 4


@pytest.mark.parametrize("fault", ["trash", "stale", "pending", "missing", "no_artifact", "simulation", "changed_contract"])
def test_unavailable_confirmation_never_uses_the_pin_or_an_unrelated_rebuild(
    accepted: str, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    monkeypatch.setattr(api_core, "get_backtest_result", lambda *a, **kw: {
        "trades": [{"direction": "long", "entry_price": 100, "exit_price": 105}],
    })
    assert probation.entry_check("S1")["eligible"]
    with get_db() as conn:
        if fault == "trash":
            conn.execute("INSERT INTO backtest_result_trash VALUES ('validated', datetime('now'))")
        elif fault == "missing":
            conn.execute("DELETE FROM backtest_results WHERE result_id='validated'")
        elif fault == "no_artifact":
            monkeypatch.setattr(deflated_sharpe, "trade_returns_for_row", lambda row, cfg: ([], {}))
        else:
            cfg = {"pending": {"status": "running"}, "stale": {"engine_version": -1},
                   "changed_contract": {"execution_contract": {"timeframe": "1h"}},
                   "simulation": {"what_if": True}}[fault]
            conn.execute("UPDATE backtest_results SET config_json=? WHERE result_id='validated'", (json.dumps(cfg),))
    report = probation.entry_check("S1")
    block = next(c for c in report["failing"] if c["key"] == "backtest_trades")
    assert block["code"] == "confirmation_unavailable" and not block.get("trades_missing")
    assert pipeline_explain._paper_check_override(block, *pipeline_explain._PROBATION_CHECKS["backtest_trades"])[:2] == (
        "evidence", "confirmation_unavailable",
    )
    assert not report["eligible"]
    assert policy.evaluate_live_evidence("S1", {})["state"] == "collecting"
    if fault != "no_artifact":
        assert probation.reference_edge("S1")["metrics"] is None
        assert policy.paper_forward_record("S1", accepted).retirement_edge("S1", 5) is None


@pytest.mark.parametrize("defect", ["open", "timeframe", "duplicate", "incomplete", "future", "contradiction"])
def test_unresolved_matched_trade_holds_admission_and_retirement(accepted: str, defect: str) -> None:
    with get_db() as conn:
        if defect == "open":
            conn.execute("UPDATE trades SET opened_at=NULL WHERE id='t0'")
        elif defect == "timeframe":
            conn.execute("UPDATE trades SET timeframe=NULL WHERE id='t0'")
        elif defect == "future":
            conn.execute("UPDATE trades SET closed_at=datetime('now','+1 day') WHERE id='t0'")
        elif defect == "contradiction":
            conn.execute("UPDATE trades SET signal_data=json_set(signal_data, '$.validation_timeframe','1h') WHERE id='t0'")
        elif defect == "duplicate":
            conn.execute(
                "UPDATE trades SET signal_data=json_set(signal_data, '$.kernel_entry_time','dup') WHERE id IN ('t0','t1')"
            )
        else:
            conn.execute("UPDATE trades SET signal_data=json_set(signal_data, '$.close_incomplete',1) WHERE id='t0'")
    report = probation.entry_check("S1")
    assert report["unresolved_trades"] == 1 and report["paper_return_pct"] is None
    assert policy.paper_forward_record("S1", accepted).retirement_edge("S1", 4) is None
    assert policy.live_forward_pnls("S1", accepted) == []


@pytest.mark.parametrize("defect", ["duplicate", "incomplete", "future", "missing_net", "off_profile"])
def test_disputed_losses_keep_risk_brakes_but_cannot_retire(accepted: str, defect: str) -> None:
    with get_db() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=-.16 WHERE id='t0'")
        if defect in {"duplicate", "off_profile"}:
            conn.execute(
                "UPDATE trades SET net_pnl_pct=-.085, signal_data=json_set(signal_data, "
                "'$.kernel_entry_time','dup') WHERE id IN ('t0','t1')"
            )
            if defect == "off_profile":
                conn.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.validation_result_id','older')")
        elif defect == "incomplete":
            conn.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.close_incomplete',1) WHERE id='t0'")
        elif defect == "future":
            conn.execute("UPDATE trades SET closed_at=datetime('now','+1 day') WHERE id='t0'")
        else:
            conn.execute("UPDATE trades SET net_pnl_pct=NULL, pnl_pct=NULL WHERE id='t1'")
    record = policy.paper_forward_record("S1", accepted)
    assert record.gate_metrics()["max_drawdown_pct"] >= .15
    assert evolution.paper_retire_sweep({"paper_pool": {"retire_on_holdout_fail": False}}, dry_run=True) == []


def test_unresolved_losses_do_not_hide_a_separate_verified_failure(
    accepted: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE trades SET net_pnl_pct=-.16, signal_data=json_set(signal_data,'$.close_incomplete',1) WHERE id='t0'"
        )
    monkeypatch.setattr("forven.robustness.engine.holdout_state", lambda *args, **kwargs: {"state": "fail"})
    [verdict] = evolution.paper_retire_sweep({"paper_pool": {"retire_on_holdout_fail": True}}, dry_run=True)
    assert verdict["code"] == "holdout_fail"


def test_retirement_rechecks_paper_losses_after_correction(
    accepted: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with get_db() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=-.16 WHERE id='t0'")
    original_rule = paper_pool.retirement_reason

    def correct_after_measurement(*args: object, **kwargs: object) -> tuple[str, str] | None:
        verdict = original_rule(*args, **kwargs)
        assert verdict and verdict[0] == "drawdown"
        with get_db() as conn:
            conn.execute("UPDATE trades SET net_pnl_pct=-.01 WHERE id='t0'")
        return verdict

    monkeypatch.setattr(paper_pool, "retirement_reason", correct_after_measurement)
    assert evolution.paper_retire_sweep({"paper_pool": {"retire_on_holdout_fail": False}}, dry_run=True) == []


def test_missing_admission_does_not_hide_verified_losses(accepted: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probation, "_binding", lambda row: ({}, "Unverified execution"))
    with get_db() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=-.16 WHERE id='t0'")
    assert policy.paper_forward_record("S1", accepted).error
    [verdict] = evolution.paper_retire_sweep({"paper_pool": {"retire_on_holdout_fail": False}}, dry_run=True)
    assert verdict["code"] == "drawdown"


def test_costlier_contract_raises_both_edge_denominators(accepted: str, monkeypatch: pytest.MonkeyPatch) -> None:
    contract = {"result_id": "validated", "timeframe": "4h", "trade_mode": "both", "fee_bps": 8, "slippage_bps": 2}
    monkeypatch.setattr(probation, "_binding", lambda row: (contract, None))
    monkeypatch.setattr(api_core, "get_backtest_result", lambda *a, **kw: {
        "trades": [{"direction": "short", "entry_price": 100, "exit_price": 99.7}],
    })
    with get_db() as conn:
        conn.execute("UPDATE trades SET fill_exit_price=100.3")
    edge = policy.paper_forward_record("S1", accepted).retirement_edge("S1", 5)
    assert edge and edge["coverage"] == pytest.approx(1.5) and edge["backtest_coverage"] == pytest.approx(1.5)
    assert not probation.entry_check("S1")["eligible"]
    contract["fee_bps"] = contract["slippage_bps"] = 0
    edge = policy.paper_forward_record("S1", accepted).retirement_edge("S1", 5)
    assert edge and edge["coverage"] == pytest.approx(.003 / .0013)
    assert probation.entry_check("S1")["eligible"]


def test_verified_forward_does_not_discard_actual_losses_or_spend_older_trades(accepted: str) -> None:
    with get_db() as conn:
        conn.execute("UPDATE trades SET opened_at=? WHERE id='t0'",
                     ((datetime.fromisoformat(accepted) - timedelta(microseconds=1)).isoformat(),))
        conn.execute("UPDATE trades SET net_pnl_pct=-0.32, signal_data=json_set(signal_data, "
                     "'$.validation_result_id','older') WHERE id='t1'")
    record = policy.paper_forward_record("S1", accepted)
    assert record.matched == [.01] * 3 and len(record.observed) == 5
    assert record.gate_metrics()["max_drawdown_pct"] == pytest.approx(.32)
    assert policy._check_paper_trades("S1")[2]["current"] == 3
    assert policy._check_paper_drawdown("S1")[2]["current"] == 32.0
    assert policy._check_paper_return("S1")[0] is False
    cfg = {"paper_pool": {"retire_on_holdout_fail": False},
           "paper_trading": {"live_min_forward_trades": 3, "live_min_paper_days": 1}}
    evidence = policy.evaluate_live_evidence("S1", cfg)
    assert evidence["forward_trades"] == 3 and evidence["backtest_source"]["result_id"] == "validated"
    assert evolution.paper_retire_sweep(cfg, dry_run=True)[0]["code"] == "drawdown"
    assert policy.live_forward_pnls("S1", None) == record.observed


def test_removing_a_coin_does_not_turn_a_fractional_loss_into_a_full_drawdown(accepted: str) -> None:
    day = (datetime.fromisoformat(accepted) + timedelta(days=3)).replace(hour=0, minute=10, second=0, microsecond=0)
    with get_db() as conn:
        conn.execute("DELETE FROM trades WHERE id NOT IN ('t0','t1')")
        for tid, asset, stamp in (("t0", "BTC", day.isoformat()),
                                  ("t1", "ETH", (day - timedelta(hours=1)).replace(tzinfo=None).isoformat() + "-01:00")):
            conn.execute(
                """UPDATE trades SET asset=?, opened_at=?, closed_at=?, net_pnl_pct=-0.10,
                   signal_data=json_set(signal_data,'$.container_coins',json_array('BTC','ETH'),
                                        '$.container_weight',0.5) WHERE id=?""",
                (asset, stamp, stamp, tid),
            )
    assert not policy.strategy_container_coins("S1")
    record = policy.paper_forward_record("S1", accepted)
    assert record.observed == pytest.approx([-0.10])
    assert record.matched == pytest.approx([-0.05])
    assert record.gate_metrics()["max_drawdown_pct"] == pytest.approx(0.10)
    assert policy.live_forward_pnls("S1", None) == pytest.approx([-0.10])
    assert not evolution.paper_retire_sweep(dry_run=True)


@pytest.mark.parametrize("allocation", [
    {"container_coins": ["BTC", "ETH"]},
    {"container_coins": ["BTC", "ETH"], "container_weight": 1.0},
    {"container_coins": ["BTC", "btc"], "container_weight": 0.5},
    {"container_coins": ["ETH", "SOL"], "container_weight": 0.5},
    {"container_weight": False}, {"container_weight": "nan"}, {"container_weight": -0.1},
])
def test_bad_allocation_cannot_prove_a_win_or_loss(accepted: str, allocation: dict) -> None:
    with get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=json_patch(signal_data,?),net_pnl_pct=-0.45 WHERE id='t0'",
                     (json.dumps(allocation),))
    record = policy.paper_forward_record("S1", accepted)
    assert record.error and record.unresolved_trades and not record.matched
    assert not record.retirement_exposure_current("S1", accepted)
    assert not policy.live_forward_pnls("S1", None)
    assert not evolution.paper_retire_sweep(dry_run=True)
    entry = probation.entry_check("S1")
    assert entry["unresolved_trades"] == 1 and entry["paper_return_pct"] is None


def test_multi_coin_forward_pools_verified_legs_per_utc_day(accepted: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(policy, "strategy_container_coins", lambda *a: ["BTC", "ETH"])
    day = (datetime.fromisoformat(accepted) + timedelta(days=3)).replace(hour=0, minute=10, second=0, microsecond=0)
    with get_db() as conn:
        conn.execute("UPDATE trades SET asset='OTHER'")
        for tid, asset, stamp in (("t0", "BTC", day.isoformat()),
                                  ("t1", "ETH", (day - timedelta(hours=1)).replace(tzinfo=None).isoformat() + "-01:00")):
            conn.execute(
                "UPDATE trades SET asset=?, opened_at=?, closed_at=?, "
                "signal_data=json_set(signal_data, '$.container_weight', 0.5) WHERE id=?",
                (asset, stamp, stamp, tid),
            )
    assert policy.live_forward_pnls("S1", accepted) == pytest.approx([.01])
    assert probation.entry_check("S1")["confirmation"]["matched"] == 1


def test_paper_only_recheck_cannot_supply_probation_evidence(accepted: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("forven.strategies.execution_contract.execution_binding", lambda row, **kw: (
        {"result_id": "validated", "timeframe": "4h", "trade_mode": "both", "paper_only": True}, None,
    ))
    assert not probation.entry_check("S1")["eligible"]
    assert policy.paper_forward_record("S1", accepted).retirement_edge("S1", 5) is None
    assert policy.live_forward_pnls("S1", accepted) == []
    assert policy.evaluate_live_evidence("S1", {})["state"] == "collecting"


@pytest.mark.parametrize("strategy_id", ["S1", "", None])
def test_open_paper_from_before_current_window_prevents_idle_retirement(accepted: str, strategy_id: str | None) -> None:
    _trade("S1", tid="open", status="OPEN", opened_days_ago=30)
    with get_db() as conn:
        conn.execute("UPDATE trades SET strategy_id=? WHERE id='open'", (strategy_id,))
        assert paper_pool.trade_activity(conn, "S1", accepted)[0]


@pytest.mark.parametrize(("oos", "missing"), [
    ({"oos_profit_factor": 0.0}, False),
    ({"out_of_sample": {"profit_factor": 0.0, "total_trades": 20}}, False),
    ({"out_of_sample": {"profit_factor": 0.0, "total_trades": 0}}, True),
    ({"oos_profit_factor": None}, True),
])
def test_zero_oos_profit_factor_cannot_borrow_the_headline(accepted: str, oos: dict, missing: bool) -> None:
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json=? WHERE result_id='validated'",
                     (json.dumps({"profit_factor": 3.0, "total_trades": 50, **oos}),))
    cfg = {"paper_trading": {"live_strict_robustness_enabled": False, "live_gate_mode": "fixed",
                             "min_paper_days": 3, "min_closed_trades": 3}}
    passed, message = policy._evaluate_paper_gate("S1", cfg, dry_run=True)
    assert not passed and "Profit Factor" in message
    assert policy.classify_rejection_reason(message)[1] == ("evidence" if missing else "merit")


def test_sweep_shares_one_cohort_across_comparisons(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    for sid in ("S1", "S2"):
        _strategy(sid)
        for _ in range(4):
            _trade(sid)
    with get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=json_remove(signal_data,'$.validation_result_id')")
    calls, readers, writes = [], [], []

    def load_trades(sid: str, cfg: dict) -> tuple[list, dict]:
        with db.kv_read_scope() as reader:
            readers.append((reader, reader.in_transaction))
        if len(readers) == 1:
            # A separate writer corrects the other book during artifact I/O.
            with get_db() as writer:
                writer.execute("UPDATE trades SET pnl_pct=-0.09 WHERE strategy_id<>?", (sid,))
        return [], {}

    def stage_changed(strategy_id: str, target: str, **kwargs: object) -> dict:
        with db.kv_read_scope() as probe:
            writes.append((probe, kwargs["evidence"]["expected_stage"]))
        return {"to": "live_graduated", "blocked_reason": "lifecycle conflict"}

    monkeypatch.setattr(policy, "live_pool_size", lambda days, **kw: calls.append(days) or 7)
    monkeypatch.setattr(deflated_sharpe, "load_backtest_trade_returns", load_trades)
    monkeypatch.setattr(evolution, "transition_stage", stage_changed)
    cfg = {"paper_pool": {"retire_on_holdout_fail": False},
           "paper_trading": {"live_min_forward_trades": 3, "live_min_paper_days": 1}}
    [result] = evolution.paper_retire_sweep(cfg)
    assert calls == [90]
    assert len(readers) == 2 and readers == [(readers[0][0], False)] * 2
    assert result["code"] == "drawdown" and result["result"] == "blocked: lifecycle conflict"
    [(probe, expected)] = writes
    assert probe is not readers[0][0] and expected == "paper"


def test_lost_promotion_event_does_not_turn_a_bound_book_into_legacy(accepted: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with get_db() as conn:
        conn.execute("DELETE FROM strategy_events WHERE strategy_id='S1'")
    monkeypatch.setattr(probation, "_binding", lambda row: ({}, "Unverified execution"))
    record = policy.paper_forward_record("S1", accepted)
    assert record.error and not record.matched and len(record.observed) == 5
    assert policy.evaluate_live_evidence("S1", {})["state"] == "collecting"


def test_missing_holding_costs_block_merit_but_losses_still_count(accepted: str) -> None:
    with get_db() as conn:
        conn.execute("""UPDATE trades SET net_pnl_pct=-.24, strategy_id='',
                     signal_data=json_set(signal_data, '$.funding_complete', json('false')) WHERE id='t0'""")
    record = policy.paper_forward_record("S1", accepted)
    assert not record.matched and record.unresolved_trades
    assert record.gate_metrics()["max_drawdown_pct"] >= .23
    assert not record.retirement_exposure_current("S1", accepted)
    assert not probation.entry_check("S1")["eligible"]
