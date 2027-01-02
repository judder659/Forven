"""Comparison-only evidence must never rebind execution or turn a hold into a pass."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from forven import backtest_api, policy
from forven.db import get_db, get_db_immediate
from forven.gauntlet import engine, peer_replay as replay, portfolio_fit as fit, recovery, tasks
from forven.pipeline_explain import _current_workflow_blocker
from forven.strategies.execution_contract import accepted_for_stage
from tests.test_pipeline_outcome_integrity import _workflow
from tests.test_portfolio_fit_evidence import _comparison_workflow, _ledger, results as results


def _legacy_peer(folder: Path, *, private: bool = False) -> tuple[dict, dict]:
    _comparison_workflow()
    with get_db() as conn:
        row = dict(conn.execute("SELECT * FROM strategies WHERE id='B'").fetchone())
        old = dict(conn.execute("SELECT * FROM backtest_results WHERE strategy_id='B'").fetchone())
        metrics = json.loads(old["metrics_json"])
        metrics["scored_window"] = "whole"
        cfg = json.loads(old["config_json"])
        del cfg["scored_artifacts"]
        cfg.update(as_of="2024-04-01T00:00:00+00:00", whole_window=True)
        conn.execute("UPDATE backtest_results SET config_json=?,metrics_json=? WHERE strategy_id='B'",
                     (json.dumps(cfg), json.dumps(metrics)))
        if private:
            event = conn.execute("SELECT id,details_json FROM strategy_events WHERE strategy_id='B'").fetchone()
            validation = json.loads(event[1])["execution_validation"]
            details = dict(event="paper_engine_revalidation", original_result_id=validation["result_id"],
                           stage_changed_at=row["stage_changed_at"], admission_id=event[0],
                           execution_validation=dict(validation, scope="paper_only", result_id="private"))
            conn.execute("""INSERT INTO strategy_events(strategy_id,from_state,to_state,actor,details_json)
                            VALUES ('B','paper','paper','paper_engine_revalidation',?)""", (json.dumps(details),))
        inputs = fit.peer_replays.plan(conn, row)
        root = replay.directory(conn)
    backtest_api._persist_backtest_result_row(
        result_id="comparison", strategy_id="B", result_type="backtest", symbol="ETH/USDT", timeframe="1d",
        start_date=old["start_date"], end_date=old["end_date"], metrics=metrics, config=cfg,
    )
    backtest_api._write_backtest_result_artifacts(
        "comparison", "", [{"entry_time": old["start_date"], "exit_time": old["end_date"],
                            "direction": "long", "pnl_pct": 0.0}], equity_curve=_ledger(60, sign=-1), in_sample_trades=[],
    )
    with get_db() as conn:
        report = dict(conn.execute("SELECT * FROM backtest_results WHERE result_id='comparison'").fetchone())
        conn.execute("DELETE FROM backtest_results WHERE result_id='comparison'")
    root.mkdir(exist_ok=True)
    for suffix in replay._replay_manifest(report):
        shutil.copyfile(folder / f"comparison_{suffix}.json", root / f"comparison_{suffix}.json")
    return inputs, report


@pytest.mark.parametrize("private", [False, True])
def test_only_paper_comparisons_can_use_the_replay(results: Path, private: bool) -> None:
    inputs, report = _legacy_peer(results, private=private)
    assert fit.evaluate_portfolio_fit("A")["matched_peer_count"] == 0
    with get_db_immediate() as conn:
        row = dict(conn.execute("SELECT * FROM strategies WHERE id='B'").fetchone())
        before = accepted_for_stage(conn, row)
        fit.peer_replays.publish(conn, inputs["source"], report)
        assert before == accepted_for_stage(conn, row)
        assert before["result_id"] == ("private" if private else "approved-B")
        assert not conn.execute("SELECT 1 FROM backtest_results WHERE result_id='comparison'").fetchone()
    assert not fit._build_cohort_bundle(["B"], sizing=True)["returns"]
    assert not fit._build_cohort_bundle(["B"], candidate="B")["returns"]
    evidence = policy.paper_evidence_status("A", policy.load_pipeline_config())
    assert evidence.portfolio["matched_peer_count"] == 1
    assert evidence.portfolio["peer_result_ids"] == {"B": "comparison"}
    assert evidence.portfolio["verdict"] == "PASS"
    with get_db() as conn:
        assert fit.paper_comparison_current(conn, "A", evidence.receipt)
        (replay.directory(conn) / "comparison_equity.json").write_text(json.dumps(_ledger(60)))
        assert not fit.paper_comparison_current(conn, "A", evidence.receipt)
    assert fit.evaluate_portfolio_fit("A")["verdict"] is None


def test_recheck_refuses_changed_inputs_and_admission(results: Path) -> None:
    inputs, report = _legacy_peer(results)
    with get_db_immediate() as conn:
        with pytest.raises(ValueError):
            fit.peer_replays.publish(conn, inputs["source"], {**report, "end_date": "2025-01-01"})
        conn.execute("UPDATE strategies SET stage_changed_at='2026-01-01' WHERE id='B'")
        with pytest.raises(ValueError, match="admission_changed"):
            fit.peer_replays.publish(conn, inputs["source"], report)


def test_existing_peer_holds_wait_for_new_evidence(results: Path) -> None:
    inputs, report = _legacy_peer(results)
    observed = fit.evaluate_portfolio_fit("A")
    observed["blocking"] = True
    blocked = tasks._validation_wait({}, "missing_evidence", "gate", [], gauntlet_status={"portfolio_fit": observed})
    assert blocked["reason_code"] == "peer_coverage"
    blocked["reason_code"] = "missing_evidence"
    data = json.dumps(blocked)
    item = _current_workflow_blocker(dict(status="blocked_runtime", current_step_key="paper_promotion_gate",
                                          error_json=data))
    assert item["code"] == "peer_coverage" and "0/1" in item["reason"]
    assert item["action"]["key"] != "run_validation_suite"
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_workflows SET status='blocked_runtime', current_step_key='paper_promotion_gate'")
        conn.execute("""INSERT INTO gauntlet_steps(id,workflow_id,step_key,order_index,status,error_json,updated_at)
                        VALUES ('gate','wf','paper_promotion_gate',2,'blocked_runtime',?,'2024-01-01')""", (data,))
        assert replay.pending(conn) == ["B"]
    assert engine.requeue_retryable_blocked_steps() == 0
    with get_db_immediate() as conn:
        fit.peer_replays.publish(conn, inputs["source"], report)
    assert engine.requeue_retryable_blocked_steps() == 1
    with get_db() as conn:
        assert conn.execute("SELECT status FROM gauntlet_steps WHERE id='gate'").fetchone()[0] == "queued"


def _empty() -> dict:
    return {"scored_window": "whole", "start_date": "2024-01-01", "end_date": "2024-06-01",
            "total_trades": 0, "in_sample": {"total_trades": 0}, "out_of_sample": {"total_trades": 0},
            "execution_contract": {"execution_model": "unverified"}}


@pytest.mark.parametrize("change", [{"total_trades": False}, {"out_of_sample": {}}, {"total_trades": 2},
                                    {"funding_complete": False}, {"scored_window": "split"}, {"end_date": None}])
def test_missing_or_conflicting_counts_are_not_zero(change: dict) -> None:
    assert recovery.empty_confirmation({**_empty(), **change}, "id") is None


def test_historical_sizing_hold_requires_an_exact_empty_confirmation(forven_db: Path) -> None:
    from forven.engine_provenance import BACKTEST_ENGINE_VERSION

    from tests.test_promotion_execution_contract import _contract
    from forven.strategies import registry

    registry.discover(include_custom=False)
    workflow = _workflow()
    metrics = _empty()
    metrics["execution_contract"] = {**_contract(), "execution_model": "unverified"}
    cfg = {"execution_contract": metrics["execution_contract"], "whole_window": True,
           "engine_version": BACKTEST_ENGINE_VERSION}
    with get_db() as conn:
        conn.execute("UPDATE strategies SET stage='gauntlet',status='gauntlet' WHERE id=?", (workflow["strategy_id"],))
        conn.execute("""INSERT INTO backtest_results(result_id,strategy_id,symbol,timeframe,result_type,start_date,
                        end_date,config_json,metrics_json) VALUES ('empty',?,'ETH','1h','backtest',?,?,?,?)""",
                     (workflow["strategy_id"], metrics["start_date"], metrics["end_date"], json.dumps(cfg), json.dumps(metrics)))

    def runner(context: dict, step: dict) -> dict:
        if step["step_key"] == "walk_forward":
            return dict(status="blocked_operator", reason_code="missing_evidence", merit=False, retryable=False,
                        message="Execution differs from its promotion backtest: backtest sizing was not produced by the shared execution kernel")
        return {"status": "passed", "result_id": "empty"}

    engine.resume_workflow(workflow["id"], max_steps=10, runner=runner)
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET deleted_at='today' WHERE result_id='empty'")
    assert not engine.recover_empty_confirmations()
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET deleted_at=NULL WHERE result_id='empty'")
    assert engine.recover_empty_confirmations() == 1
    assert engine.recover_empty_confirmations() == 0
    with get_db() as conn:
        error = json.loads(conn.execute("SELECT error_json FROM gauntlet_steps WHERE step_key='walk_forward'").fetchone()[0])
        assert error["reason_code"] == "zero_trade" and error["merit"] is False
        assert engine._untestable_code(error) == "no_signal"


@pytest.mark.parametrize("release", ["complete", "expired"])
def test_paper_gates_take_turns_without_spending_attempts(forven_db: Path, release: str) -> None:
    first, second = _workflow()["id"], _workflow()["id"]
    with get_db() as conn:
        conn.execute("""UPDATE gauntlet_steps SET status='passed'
                        WHERE workflow_id IN (?,?) AND step_key<>'paper_promotion_gate'""", (first, second))
    held = engine.claim_next_step(first)
    assert held and held["step_key"] == "paper_promotion_gate"
    assert engine.claim_next_step(second) is None
    assert engine.claim_next_step(_workflow()["id"])["step_key"] == "quick_screen"
    if release == "complete":
        engine.complete_step(held["id"], {"status": "passed"})
    else:
        with get_db() as conn:
            conn.execute("UPDATE gauntlet_steps SET started_at=datetime('now','-6 minutes') WHERE id=?", (held["id"],))
    claimed = engine.claim_next_step(second)
    assert claimed and claimed["step_key"] == "paper_promotion_gate" and claimed["attempt_count"] == 1
