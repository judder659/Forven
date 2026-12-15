"""Small executors must admit holdouts without leaking reservations or publishing stale results."""

from __future__ import annotations

import json
from collections.abc import Callable
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from forven import db
from forven.robustness import engine
from forven.work_budget import remaining_time
from tests.test_gauntlet_queue_integrity import _strategy
from tests.test_optimization_executor_integrity import _Deferred
from tests.test_robustness_publication import _context, _record, _watch


@pytest.fixture
def executor(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> _Deferred:
    executor = _Deferred()
    monkeypatch.setattr(engine, "_ROBUSTNESS_EXECUTOR", executor)
    monkeypatch.setattr(engine, "_robustness_user_running", 0)
    monkeypatch.setattr(engine, "_robustness_system_running", 0)
    return executor


def _submit(sid: str, *, user: bool = False, run: Callable[[], dict] | None = None) -> dict:
    return engine._submit_result(
        result_type="walk_forward" if user else "holdout", context=_context(sid),
        request_payload={}, runner=run or (lambda: {"verdict": "PASS"}), source="user" if user else "system",
    )


@pytest.mark.parametrize("workers", [1, 2, 5])
def test_system_uses_bounded_capacity_and_queued_cancellation_releases_every_reservation(
    executor: _Deferred, monkeypatch: pytest.MonkeyPatch, workers: int,
) -> None:
    sid = _strategy()
    monkeypatch.setattr(engine, "_robustness_executor_workers", lambda: workers)
    limit = max(1, workers - engine._ROBUSTNESS_USER_RESERVED_SLOTS)
    for _ in range(limit):
        assert _submit(sid)["status"] == "running"
    assert not db.is_user_active()
    with pytest.raises(HTTPException) as busy:
        _submit(sid)
    assert busy.value.status_code == 503
    assert _submit(sid, user=True)["status"] == "running"
    assert db.is_user_active()
    assert engine._robustness_system_running == limit and engine._robustness_user_running == 1
    for _, future in executor.jobs:
        assert future.cancel()
    assert engine._robustness_system_running == engine._robustness_user_running == 0
    with db.get_db() as conn:
        rows = conn.execute("SELECT config_json FROM backtest_results WHERE strategy_id=?", (sid,)).fetchall()
    assert len(rows) == limit + 1
    assert {json.loads(row[0])["status"] for row in rows} == {"cancelled"}


@pytest.mark.parametrize("where", ["persist", "executor", "worker"])
def test_status_and_capacity_recover_if_setup_fails(
    executor: _Deferred, monkeypatch: pytest.MonkeyPatch, where: str,
) -> None:
    sid = _strategy()
    effects = _watch(monkeypatch)

    def failure(*args: object, **kwargs: object) -> None:
        raise ValueError("setup error")

    if where == "persist":
        monkeypatch.setattr(engine, "_persist_placeholder_result", failure)
        with pytest.raises(ValueError, match="setup error"):
            _submit(sid)
    elif where == "executor":
        monkeypatch.setattr(executor, "submit", failure)
        with pytest.raises(HTTPException) as unavailable:
            _submit(sid)
        assert unavailable.value.status_code == 503
    else:
        _submit(sid)
        monkeypatch.setattr(engine, "threading", SimpleNamespace(Thread=failure))
        executor.jobs[0][0]()
    assert engine._robustness_system_running == 0 and not effects
    if where != "persist":
        config, metrics = _record()
        assert config["status"] == "failed" and "setup error" in metrics["error"]


@pytest.mark.parametrize("cancelled", [False, True])
def test_background_work_has_a_real_deadline_and_cannot_overwrite_terminal_status(
    executor: _Deferred, monkeypatch: pytest.MonkeyPatch, cancelled: bool,
) -> None:
    sid = _strategy()
    effects = _watch(monkeypatch)
    observed: list[float] = []
    if cancelled:
        from forven import work_budget

        clock = SimpleNamespace(monotonic=lambda: 7592.003, perf_counter=engine.time.perf_counter)
        monkeypatch.setattr(engine, "time", clock)
        monkeypatch.setattr(work_budget, "time", clock)
        monkeypatch.setenv("FORVEN_ROBUSTNESS_TIMEOUT_SECS", "600")

    def runner() -> dict:
        observed.append(remaining_time(1e7))
        if cancelled:
            with db.get_db() as conn:
                conn.execute("UPDATE backtest_results SET config_json=json_set(config_json,'$.status','cancelled')")
        return {"verdict": "PASS"}

    _submit(sid, user=True, run=runner)
    executor.jobs[0][0]()
    assert len(observed) == 1 and 0 < observed[0] <= engine._robustness_timeout_seconds()
    assert engine._robustness_user_running == 0
    config, metrics = _record()
    if cancelled:
        assert config["status"] == "cancelled" and "verdict" not in metrics
        assert not effects
    else:
        assert config["status"] == "succeeded" and metrics["verdict"] == "PASS"
        assert effects == ["_write_payload_artifact", "_recalculate_robustness_score", "_reconcile_stage_after_validation"]


def test_late_runner_releases_executor_without_starting_a_queued_duplicate(
    executor: _Deferred, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = _strategy()
    effects = _watch(monkeypatch)
    joins: list[float | None] = []

    class Late:
        alive = True

        def __init__(self, *, target: Callable, daemon: bool) -> None:
            self.target = target

        def start(self) -> None:
            pass

        def join(self, timeout: float | None = None) -> None:
            joins.append(timeout)

        def is_alive(self) -> bool:
            return self.alive

    monkeypatch.setattr(engine, "_late_workers", {})
    monkeypatch.setattr(engine, "threading", SimpleNamespace(Thread=Late))
    _submit(sid, user=True)
    monkeypatch.setattr(engine, "_make_result_id", lambda _: "second")
    _submit(sid, user=True)
    for job, _ in executor.jobs:
        job()
    assert joins == [engine._robustness_timeout_seconds()]
    assert engine._robustness_user_running == 0
    config, metrics = _record()
    assert config["status"] == "failed" and "Timed out" in metrics["error"]
    with db.get_db() as conn:
        queued = conn.execute("SELECT config_json FROM backtest_results WHERE result_id='second'").fetchone()
    assert json.loads(queued[0])["status"] == "failed"
    with pytest.raises(HTTPException) as busy:
        _submit(sid, user=True)
    assert busy.value.status_code == 503 and "timed-out" in busy.value.detail
    late = next(iter(engine._late_workers))
    late.target()
    late.alive = False
    assert (config, metrics) == _record() and not effects

    monkeypatch.setattr(engine, "_make_result_id", lambda _: "third")
    assert _submit(sid, user=True)["status"] == "running"
    assert executor.jobs[-1][1].cancel()
    assert not engine._late_workers and engine._robustness_user_running == 0
