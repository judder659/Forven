"""Resource limits and offline history for a private engine replay."""
from pathlib import Path

import pytest


def test_cold_replay_uses_history_without_touching_live_funding_or_oi(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import market_data as md

    calls = []
    monkeypatch.setattr(md, "_FUNDING_SERIES_CACHE", {})
    monkeypatch.setattr(md, "_FUNDING_LIVE_EMPTY_AT", {})
    monkeypatch.setattr(md, "_fetch_binance_funding_series_raw", lambda *args: calls.append(args) or [])
    monkeypatch.setattr(md, "_read_binance_funding_parquet_series", lambda *args: [(2_000, 0.001)])
    monkeypatch.setattr(md, "_binance_futures_exchange", lambda: pytest.fail("No venue client during replay"))
    with md.local_market_replay():
        assert md.fetch_binance_funding_series("ETH", 1000, 3000) == [(2000, 0.001)]
        assert md.fetch_binance_oi_series("ETH", 1000, 3000) == []
        assert not calls and not md._FUNDING_SERIES_CACHE
    assert md.fetch_binance_funding_series("ETH", 1000, 3000) == [(2000, 0.001)]
    assert len(calls) == 1 and md._FUNDING_SERIES_CACHE


def test_worker_reservation_stays_inside_the_gauntlet_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.gauntlet import engine, worker

    monkeypatch.setattr(worker, "_active", set())
    monkeypatch.setattr(engine, "_resolve_gauntlet_drain_workers", lambda: 1)
    with worker.spare_slot() as first:
        assert first and not worker.has_capacity()
        with worker.spare_slot() as second:
            assert not second and not worker.has_capacity()
    assert worker.has_capacity()


def test_admission_battery_resolves_the_operator_snapshot() -> None:
    from forven.policy import required_paper_tests

    expected = {"walk_forward", "param_jitter", "monte_carlo", "cost_stress"}
    assert required_paper_tests(None) == expected
    assert required_paper_tests({"pipeline_preset": "strict"}) == expected
    assert required_paper_tests({"gauntlet": {"required_tests": []}}) == {
        "walk_forward", "param_jitter", "cost_stress", "monte_carlo", "regime_split",
    }


def test_fresh_replay_process_cannot_multiply_the_host_subprocess_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import os
    import subprocess

    from forven.paper_revalidation import _run_isolated
    from forven.strategies.concurrency import backtest_subprocess_budget

    child_environments = []

    class Probe:
        def __init__(self, command: list[str], *, env: dict, **kwargs: object) -> None:
            assert command[1:] == ["-m", "forven.paper_replay"]
            child_environments.append(env)

        def wait(self, timeout: float) -> int:
            assert timeout > 0
            return 1

    monkeypatch.setattr(subprocess, "Popen", Probe)
    monkeypatch.setenv("FORVEN_BACKTEST_SUBPROCESS_BUDGET", "8")
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "fixture")
    assert _run_isolated({}, str(tmp_path / "input"), tmp_path) == {"reason_code": "runtime"}
    child, = child_environments
    assert "FORVEN_OPERATOR_KEY" not in child
    assert child["FORVEN_ROBUSTNESS_MAX_WORKERS"] == child["FORVEN_OPTIMIZATION_MAX_WORKERS"] == "1"
    assert os.environ["FORVEN_BACKTEST_SUBPROCESS_BUDGET"] == "8"
    monkeypatch.setenv("FORVEN_BACKTEST_SUBPROCESS_BUDGET", child["FORVEN_BACKTEST_SUBPROCESS_BUDGET"])
    assert backtest_subprocess_budget() == 1


def test_busy_single_worker_yields_to_gauntlet_before_another_paper_replay(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import threading

    from forven import paper_revalidation as queue
    from forven.db import get_db
    from forven.gauntlet import engine, tasks, worker
    from forven.gauntlet.store import create_or_get_workflow
    from tests.test_quick_screen_fair_sample import _insert_strategy, _slice

    _insert_strategy("S-INCOMING", _slice(trades=30, sharpe=1.2))
    workflow = create_or_get_workflow(strategy_id="S-INCOMING", created_by="pytest")
    monkeypatch.setattr(worker, "_active", set())
    monkeypatch.setattr(engine, "_resolve_gauntlet_drain_workers", lambda: 1)
    monkeypatch.setattr(tasks, "run_step", lambda *args, **kwargs: {"status": "passed"})
    monkeypatch.setattr(queue, "_PASS_LOCK", threading.Lock())
    in_replay, release = threading.Event(), threading.Event()
    replays: list[int] = []

    def replay(*args: object) -> bool:
        replays.append(worker.runtime_status()["active_steps"])
        if len(replays) == 1:
            in_replay.set()
            release.wait(10)
            return True
        return False

    def dispatch() -> None:
        from forven.strategies.concurrency import try_replay_slot

        queue.start_pass(
            get_db, tmp_path, lambda *_: "", lambda *_: set(), lambda: None, replay_slot=try_replay_slot,
        )

    def wait_for_pass() -> None:
        assert queue._PASS_LOCK.acquire(timeout=10)
        queue._PASS_LOCK.release()

    monkeypatch.setattr(queue, "_process_one", replay)
    dispatch()
    try:
        assert in_replay.wait(10)
        assert engine.resume_workflow(workflow["id"], background_steps=True)["steps_run"] == 0
        with get_db() as conn:
            assert conn.execute(
                "SELECT SUM(attempt_count) FROM gauntlet_steps WHERE workflow_id=?", (workflow["id"],)
            ).fetchone()[0] == 0
    finally:
        release.set()
        wait_for_pass()
    assert replays == [1]  # queued work ends this batch
    # Scheduler starts paper discovery FIRST. It must yield the next turn
    # even when discovery is faster than the normal Gauntlet maintenance.
    dispatch()
    wait_for_pass()
    assert replays == [1]
    assert engine.resume_workflow(workflow["id"], background_steps=True)["steps_run"] == 1
    dispatch()
    wait_for_pass()
    assert replays == [1, 1]
    assert worker.runtime_status()["active_steps"] == 0


@pytest.mark.parametrize("workers", [1, 3])
def test_idle_or_parallel_capacity_keeps_draining_without_artificial_skips(
    workers: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.gauntlet import engine, worker

    monkeypatch.setattr(worker, "_active", set())
    monkeypatch.setattr(worker, "_yield_to_gauntlet", False)
    monkeypatch.setattr(engine, "_resolve_gauntlet_drain_workers", lambda: workers)
    for index in range(3):
        with worker.spare_slot(first_in_pass=index == 0) as granted:
            assert granted
            assert worker.has_capacity() is (workers > 1)
            if workers > 1:
                assert worker.has_capacity(for_claim=True)
    assert worker.has_capacity(for_claim=True)


@pytest.mark.parametrize("limit,allow_extra", [(1, False), (2, False), (3, True)])
def test_second_replay_reserves_regular_worker_and_backtest_capacity(
    monkeypatch: pytest.MonkeyPatch, limit: int, allow_extra: bool,
) -> None:
    from forven.gauntlet import engine, worker
    from forven.strategies import concurrency

    monkeypatch.setattr(worker, "_active", set())
    monkeypatch.setattr(worker, "_yield_to_gauntlet", False)
    monkeypatch.setattr(engine, "_resolve_gauntlet_drain_workers", lambda: limit)
    monkeypatch.setenv("FORVEN_BACKTEST_SUBPROCESS_BUDGET", str(limit))
    monkeypatch.setattr(concurrency, "_active", 0)
    with worker.spare_slot() as first, concurrency.try_replay_slot(extra=False) as admitted:
        assert first and admitted
        with worker.spare_slot(extra=True) as second, concurrency.try_replay_slot(extra=True) as extra:
            assert second is allow_extra and extra is allow_extra
            assert concurrency.active_backtest_subprocess_slots() == 1 + int(allow_extra)
            if allow_extra:
                assert worker.has_capacity(for_claim=True)
                with concurrency.backtest_subprocess_slot(), concurrency.try_replay_slot(extra=True) as denied:
                    assert not denied
    assert worker.runtime_status()["active_steps"] == concurrency.active_backtest_subprocess_slots() == 0


@pytest.mark.parametrize("first_extra", [False, True])
@pytest.mark.parametrize("shrink", [False, True])
def test_replay_reservation_is_independent_of_worker_order(
    monkeypatch: pytest.MonkeyPatch, first_extra: bool, shrink: bool,
) -> None:
    from contextlib import nullcontext

    from forven.gauntlet import engine, worker
    from forven.strategies import concurrency

    limit = 3
    monkeypatch.setattr(engine, "_resolve_gauntlet_drain_workers", lambda: limit)
    monkeypatch.setattr(worker, "_active", set() if shrink else {"regular-step"})
    monkeypatch.setattr(worker, "_yield_to_gauntlet", False)
    monkeypatch.setenv("FORVEN_BACKTEST_SUBPROCESS_BUDGET", str(limit))
    monkeypatch.setattr(concurrency, "_active", 0)
    # The helper can start first or still be working when the primary loops.
    with nullcontext() if shrink else concurrency.backtest_subprocess_slot():
        with worker.spare_slot(extra=first_extra) as first, concurrency.try_replay_slot(extra=first_extra) as slot:
            assert first and slot
            if shrink:
                limit = 2
                monkeypatch.setenv("FORVEN_BACKTEST_SUBPROCESS_BUDGET", str(limit))
            with (worker.spare_slot(extra=not first_extra) as second,
                  concurrency.try_replay_slot(extra=not first_extra) as second_slot):
                assert not second and not second_slot
                assert worker.has_capacity(for_claim=True)
                assert concurrency.active_backtest_subprocess_slots() == limit - 1
    assert concurrency.active_backtest_subprocess_slots() == 0


@pytest.mark.parametrize("cores,available,expected", [(4, 8, False), (12, 1, False), (12, 8, True)])
def test_extra_replay_needs_cpu_and_free_memory(
    monkeypatch: pytest.MonkeyPatch, cores: int, available: int, expected: bool,
) -> None:
    from types import SimpleNamespace

    from forven import paper_revalidation as queue

    monkeypatch.setattr(queue.os, "cpu_count", lambda: cores)
    monkeypatch.setattr(queue.psutil, "virtual_memory", lambda: SimpleNamespace(available=available * 1024**3))
    assert queue._extra_replay_headroom() is expected


def test_paper_receipt_preserves_the_measured_walk_forward_failure(forven_db: object) -> None:
    from forven.db import get_db
    from forven.gauntlet.store import create_or_get_workflow
    from forven.paper_replay import _battery
    from tests.gauntlet_artifact_fixtures import insert_gauntlet_artifacts
    from tests.test_quick_screen_fair_sample import _insert_strategy, _slice

    _insert_strategy("S-WFA", _slice(trades=30, sharpe=1.2))
    workflow = create_or_get_workflow(strategy_id="S-WFA", created_by="pytest")
    with get_db() as conn:
        insert_gauntlet_artifacts(conn, "S-WFA", overrides={
            "walk_forward": {"verdict": "FAIL", "degradation": .45, "robust": False},
        })
    report = _battery(workflow, {"walk_forward", "param_jitter"})["walk_forward"]
    assert report["verdict"] == "PASS"  # The separate paper decision.
    assert report["raw_verdict"] == "FAIL" and report["rescued_by_fold_pass_rate"]
    assert report["folds"] == 5 and report["pass_rate"] == 1.0


@pytest.mark.gate_plan_defaults
def test_reused_walk_forward_with_both_grades_failed_stops_paper_replay(forven_db: object) -> None:
    from forven.db import get_db
    from forven.gauntlet.store import create_or_get_workflow
    from forven.paper_replay import _battery, _Hold
    from tests.gauntlet_artifact_fixtures import insert_gauntlet_artifacts
    from tests.test_quick_screen_fair_sample import _insert_strategy, _slice

    _insert_strategy("S-BOTH", _slice(trades=30, sharpe=1.2))
    workflow = create_or_get_workflow(strategy_id="S-BOTH", created_by="pytest")
    with get_db() as conn:
        insert_gauntlet_artifacts(conn, "S-BOTH", overrides={
            "walk_forward": {"verdict": "FAIL", "splits": [{"oos_sharpe": -.5, "oos_trades": 8}] * 5},
        })
    with pytest.raises(_Hold, match="wfa_both_reject"):
        _battery(workflow, {"walk_forward", "param_jitter"})
