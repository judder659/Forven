"""Reservations, startup recovery and late writes share the same optimization job."""

from __future__ import annotations

import json
import multiprocessing
from concurrent.futures import Future
from typing import Any, Callable

import pytest
from fastapi import HTTPException

from forven import api_core, backtest_api, db
from forven.gauntlet import engine, tasks
from forven.robustness import engine as robustness
from tests.test_api_core_realtime import _insert_strategy


class _Deferred:
    def __init__(self) -> None:
        self.jobs: list[tuple[Callable[[], None], Future]] = []

    def submit(self, work: Callable[[], None]) -> Future:
        future = Future()
        self.jobs.append((work, future))
        return future


@pytest.fixture
def executor(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> _Deferred:
    _insert_strategy("S31001", params={"period": 14})
    executor = _Deferred()
    monkeypatch.setattr(api_core, "_OPTIMIZATION_EXECUTOR", executor)
    monkeypatch.setattr(api_core, "_opt_system_running", 0)
    return executor


def _body() -> api_core.OptimizationSubmitBody:
    return api_core.OptimizationSubmitBody(strategy_id="S31001")


@pytest.mark.parametrize("bounded", [True, False])
def test_only_undated_optimizations_consult_other_result_windows(
    executor: _Deferred, monkeypatch: pytest.MonkeyPatch, bounded: bool,
) -> None:
    body = _body()
    if bounded:
        body.start, body.end = "2022-01-01", "2023-01-01"
    assigned = []
    monkeypatch.setattr(api_core, "auto_assign_best_symbol", assigned.append)
    monkeypatch.setattr("forven.strategies.optimizer.optimize_strategy", lambda **kw: {
        "best_params": {"period": 12}, "best_fitness": 3, "best_metrics": {"total_trades": 40},
    })
    submitted = api_core.post_optimization_submit(body)
    executor.jobs[0][0]()
    assert tasks._load_result_payload(submitted["result_id"])["config"]["status"] == "succeeded"
    assert assigned == ([] if bounded else ["S31001"])


@pytest.mark.parametrize("workers", [1, 2, 4])
def test_system_capacity_reserved_before_queueing_without_faking_user_activity(
    executor: _Deferred, monkeypatch: pytest.MonkeyPatch, workers: int,
) -> None:
    interactions = []
    monkeypatch.setattr(db, "set_user_active", lambda: interactions.append("user"))
    monkeypatch.setattr(api_core, "_optimization_executor_workers", lambda: workers)
    for _ in range(max(1, workers - 1)):
        assert tasks._submit_optimization(_body())["status"] == "running"
    waiting = tasks._submit_optimization(_body())
    assert waiting["status"] == "blocked_runtime"
    assert not waiting["merit"] and waiting["reason_code"] in engine.RETRYABLE_BLOCK_REASON_CODES
    assert engine._requeue_backoff_minutes(8, waiting["reason_code"]) <= 2
    assert interactions == []
    assert api_core.post_optimization_submit(_body())["status"] == "running"
    assert interactions == ["user"]
    assert len(executor.jobs) == max(1, workers - 1) + 1
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM backtest_results").fetchone()[0] == len(executor.jobs)
    for _, future in executor.jobs:
        assert future.cancel()
    assert api_core._opt_system_running == 0
    with db.get_db() as conn:
        assert not conn.execute(
            "SELECT 1 FROM backtest_results WHERE json_extract(config_json, '$.status')='running'"
        ).fetchone()


def test_invalid_input_submit_failure_and_worker_exception_return_capacity(
    executor: _Deferred, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_core, "_optimization_executor_workers", lambda: 1)
    with pytest.raises(HTTPException, match="strategy_id"):
        tasks._submit_optimization(api_core.OptimizationSubmitBody())
    assert api_core._opt_system_running == 0

    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("executor is stopping")

    with monkeypatch.context() as patch:
        patch.setattr(executor, "submit", fail)
        with pytest.raises(HTTPException, match="executor"):
            tasks._submit_optimization(_body())
    assert api_core._opt_system_running == 0
    monkeypatch.setattr("forven.strategies.optimizer.optimize_strategy", fail)
    result = tasks._submit_optimization(_body())
    assert api_core._opt_system_running == 1
    executor.jobs[0][0]()
    assert api_core._opt_system_running == 0
    assert tasks._load_result_payload(result["result_id"])["metrics"]["status"] == "failed"


def test_same_millisecond_jobs_cannot_overwrite_each_other(
    executor: _Deferred, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_core.time, "time", lambda: 1_800_000_000.0)
    first = api_core.post_optimization_submit(_body())
    second = api_core.post_optimization_submit(_body())
    assert first["result_id"] != second["result_id"]
    for result in (first, second):
        assert tasks._load_result_payload(result["result_id"])["config"]["job_id"] == result["job_id"]


@pytest.mark.parametrize("damage", ["expired", "other_job", "deleted", "trashed"])
def test_late_worker_cannot_publish_or_reassign_after_ownership_loss(
    executor: _Deferred, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    result = api_core.post_optimization_submit(_body())
    result_id = result["result_id"]
    with db.get_db() as conn:
        if damage == "trashed":
            conn.execute("INSERT INTO backtest_result_trash VALUES (?, datetime('now'))", (result_id,))
        else:
            assignment = {
                "expired": "config_json=json_set(config_json,'$.status','failed')",
                "other_job": "config_json=json_set(config_json,'$.job_id','new')",
                "deleted": "deleted_at=datetime('now')",
            }[damage]
            conn.execute(f"UPDATE backtest_results SET {assignment} WHERE result_id=?", (result_id,))
        original = tuple(conn.execute("SELECT metrics_json,config_json FROM backtest_results").fetchone())
    assignments = []
    monkeypatch.setattr(api_core, "auto_assign_best_symbol", lambda sid: assignments.append(sid))
    monkeypatch.setattr("forven.strategies.optimizer.optimize_strategy", lambda **kw: {
        "best_params": {"period": 12}, "best_fitness": 3, "best_metrics": {"total_trades": 40},
    })
    executor.jobs[0][0]()
    with db.get_db() as conn:
        assert tuple(conn.execute("SELECT metrics_json,config_json FROM backtest_results").fetchone()) == original
    assert assignments == []


def test_api_startup_preserves_live_optimizer_and_late_completion(
    executor: _Deferred, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = tasks._submit_optimization(_body())
    monkeypatch.setattr(multiprocessing, "parent_process", lambda: None)
    robustness._cleanup_orphaned_running_jobs()
    cfg = tasks._load_result_payload(result["result_id"])["config"]
    assert cfg["status"] == "running"
    cfg["owner_created_at"] = 0
    with db.get_db() as conn:
        conn.execute("UPDATE backtest_results SET config_json=?", (json.dumps(cfg),))
    robustness._cleanup_orphaned_running_jobs()
    assert tasks._load_result_payload(result["result_id"])["config"]["status"] == "failed"
    backtest_api._update_optimization_result_row(
        result_id=result["result_id"], metrics={"status": "succeeded"},
        config={"status": "succeeded", "job_id": result["job_id"]},
    )
    assert tasks._load_result_payload(result["result_id"])["config"]["status"] == "failed"


def test_completed_optimizer_keeps_submission_data_provenance(
    executor: _Deferred, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.engine_provenance import BACKTEST_ENGINE_VERSION

    monkeypatch.setattr("forven.data_provenance.data_fingerprint", lambda *_: ("initial-data", {"cadence": 60}))
    result = tasks._submit_optimization(_body())
    monkeypatch.setattr("forven.data_provenance.data_fingerprint", lambda *_: ("new-data", {"cadence": 30}))
    monkeypatch.setattr("forven.engine_provenance.BACKTEST_ENGINE_VERSION", BACKTEST_ENGINE_VERSION + 1)
    monkeypatch.setattr("forven.strategies.optimizer.optimize_strategy", lambda **kw: {
        "best_params": {"period": 12}, "best_fitness": 3, "best_metrics": {"total_trades": 40},
    })
    executor.jobs[0][0]()
    cfg = tasks._load_result_payload(result["result_id"])["config"]
    assert cfg["status"] == "succeeded"
    assert cfg["engine_version"] == BACKTEST_ENGINE_VERSION
    assert (cfg["data_fingerprint"], cfg["data_fingerprint_detail"]) == ("initial-data", {"cadence": 60})
    assert api_core._opt_system_running == 0


def test_completed_optimizer_persists_actual_costs_and_comparison_dates(
    executor: _Deferred, monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = _body()
    body.validation_not_before = "2025-09-01T00:00:00Z"
    body.minimum_validation_bars = 420
    body.leverage = 2.
    observed = {}
    assignments = []
    monkeypatch.setattr(api_core, "auto_assign_best_symbol", lambda sid: assignments.append(sid))
    actual = {
        "fee_bps": 6.25, "slippage_bps": 0., "initial_capital": 25_000., "leverage": 3.,
        "grid_window": {"start": "2025-01-01", "end": "2025-05-31", "bars": 3624},
        "optimizer_validation_window": {"start": "2025-06-01", "end": "2025-08-31", "bars": 2208, "n_splits": 5},
    }

    def optimize(**kwargs: object) -> dict:
        observed.update(kwargs)
        return {**actual, "best_params": {"period": 12}, "best_metrics": {"total_trades": 50}}

    monkeypatch.setattr("forven.strategies.optimizer.optimize_strategy", optimize)
    result = tasks._submit_optimization(body)
    executor.jobs[0][0]()
    config = tasks._load_result_payload(result["result_id"])["config"]
    assert observed["validation_not_before"] == config["validation_not_before"] == body.validation_not_before
    assert {k: config[k] for k in actual} == actual
    assert not assignments  # no second timeframe choice from unrelated baseline results


def test_startup_cleanup_rechecks_row_and_skips_corrupt_history(
    executor: _Deferred, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.gauntlet import worker

    result = api_core.post_optimization_submit(_body())
    monkeypatch.setattr(multiprocessing, "parent_process", lambda: None)
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO backtest_results(result_id, strategy_id, result_type, config_json) "
            "VALUES ('old-corrupt','S31001','optimization', ?)",
            ('{"status":"running",',),
        )

    def finish(_: object) -> bool:
        with db.get_db() as conn:
            conn.execute(
                "UPDATE backtest_results SET config_json=? WHERE result_id=?",
                (json.dumps({"status": "succeeded"}), result["result_id"]),
            )
        return False

    monkeypatch.setattr(worker, "owner_is_alive", finish)
    robustness._cleanup_orphaned_running_jobs()
    assert tasks._load_result_payload(result["result_id"])["config"]["status"] == "succeeded"


@pytest.mark.parametrize("kind,origin,outside,stamped", [
    ("challenge", "autonomous_creation", False, True),
    ("explore", "autonomous_creation", False, False),
    ("challenge", "operator_idea", False, False),
    ("challenge", "autonomous_creation", True, False),
])
def test_submission_uses_only_the_original_autonomous_study(
    executor: _Deferred, monkeypatch: pytest.MonkeyPatch, kind: str, origin: str, outside: bool, stamped: bool,
) -> None:
    from forven.discovery import TRIALS, VERSION

    payload = {
        "origin_mode": origin, "outside_idea": outside,
        "discovery": {"version": VERSION, "kind": kind, "mechanism_id": "range_break_activity",
                      "trials": 1, "end_exclusive": "2024-01-01T00:00:00Z"},
    }
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO agent_tasks (display_id, type, agent_id, input_data, status) "
            "VALUES ('T321', 'generate_strategies', 'strategy-developer', ?, 'completed')",
            (json.dumps(payload),),
        )
        conn.execute("UPDATE strategies SET origin_task_id='T321' WHERE id='S31001'")
    result = tasks._submit_optimization(_body())
    cfg = tasks._load_result_payload(result["result_id"])["config"]
    assert ("discovery" in cfg) == stamped
    if stamped:
        assert cfg["discovery"]["trials"] == TRIALS == 18
        assert cfg["discovery"]["mechanism_id"] == "range_break_activity"
    with db.get_db() as conn:
        conn.execute("UPDATE agent_tasks SET input_data=NULL WHERE display_id='T321'")
    monkeypatch.setattr("forven.strategies.optimizer.optimize_strategy", lambda **kw: {
        "best_params": {"period": 12}, "best_fitness": 3, "best_metrics": {"total_trades": 40},
    })
    executor.jobs[0][0]()
    final = tasks._load_result_payload(result["result_id"])["config"]
    assert final["status"] == "succeeded"
    assert final.get("discovery") == cfg.get("discovery")


@pytest.mark.parametrize("kind", ["explore", "challenge"])
def test_preview_count_is_frozen_when_optimization_is_submitted(
    executor: _Deferred, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    from forven.discovery import TRIALS
    from forven.strategy_creation import discovery_provenance, record_preview
    from tests.test_creation_trials import _running, _task

    _task(kind=kind)
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET origin_task_id='T801' WHERE id='S31001'")
    with _running():
        record_preview(kind="entry_filter", request={"period": 12}, trials=2)
        submitted = tasks._submit_optimization(_body())
        record_preview(kind="run_backtest", request={"period": 14})
    with db.get_db() as conn:
        conn.execute("UPDATE agent_tasks SET status='done' WHERE display_id='T801'")
    assert discovery_provenance("T801")["preview_trials"] == 3
    monkeypatch.setattr("forven.strategies.optimizer.optimize_strategy", lambda **kw: {
        "best_params": {"period": 12}, "best_fitness": 3, "best_metrics": {"total_trades": 40},
    })
    executor.jobs[0][0]()
    final = tasks._load_result_payload(submitted["result_id"])["config"]
    assert final["status"] == "succeeded"
    assert final["discovery"]["preview_trials"] == 2
    assert final["discovery"]["trials"] == (TRIALS if kind == "challenge" else 0)
