"""Canonical strategy state is published after durable evidence, never before it."""

from __future__ import annotations

import json
import threading
from uuid import uuid4

import pytest
from fastapi import HTTPException

from forven import api_core, brain, db
from forven.api_domains import backtest_jobs
from forven.gauntlet import engine, worker
from forven.strategies import backtest
from tests.test_gauntlet_queue_integrity import _strategy
from tests.test_gauntlet_worker_ownership import _claimed_worker


def _measurements() -> dict:
    return {
        "total_trades": 120, "sharpe": 1.6, "profit_factor": 1.7, "max_drawdown_pct": 0.08,
        "total_return_pct": 0.12, "robustness_score": 65, "win_rate": .55,
        "in_sample": {"sharpe": 1.8, "profit_factor": 1.8, "total_trades": 72,
                      "max_drawdown_pct": 0.08, "total_return_pct": 0.06},
        "out_of_sample": {"sharpe": 1.4, "profit_factor": 1.5, "win_rate": .52, "total_trades": 48,
                          "max_drawdown_pct": 0.07, "total_return_pct": 1.12 / 1.06 - 1},
    }


def _row(sid: str) -> dict:
    with db.get_db() as conn:
        return dict(conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone())


@pytest.fixture
def measured(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    calls: list[dict] = []

    def run(**kwargs: object) -> dict:
        calls.append(kwargs)
        return {"trades": [], "metrics": _measurements(), "start_date": "2024-01-01", "end_date": "2026-01-01"}

    monkeypatch.setattr(backtest, "backtest_strategy", run)
    monkeypatch.setattr(api_core, "_write_backtest_result_artifacts", lambda *a, **kw: None)
    monkeypatch.setattr(api_core, "_build_backtest_chart_context_payload", lambda **kw: None)
    monkeypatch.setattr("forven.quant_skills_extractor.record_backtest_for_learning", lambda **kw: None)
    monkeypatch.setattr(api_core, "auto_assign_best_symbol", lambda *a, **kw: None)
    return calls


def _body(sid: str) -> api_core.BacktestSubmitBody:
    return api_core.BacktestSubmitBody(strategy_id=sid, preserve_result=True)


def _submit(body: api_core.BacktestSubmitBody, background: bool, monkeypatch: pytest.MonkeyPatch) -> dict:
    if not background:
        return api_core.post_backtest_submit(body)
    monkeypatch.setattr(backtest_jobs, "_CAPACITY", threading.BoundedSemaphore(1))
    monkeypatch.setattr(backtest_jobs._EXECUTOR, "submit", lambda *_: None)
    job = backtest_jobs.submit_backtest_job(body)
    backtest_jobs._run_job(body, job["job_id"], job["result_id"])
    return job


@pytest.mark.parametrize("background", [False, True])
def test_only_committed_canonical_results_promote_once(
    measured: list[dict], monkeypatch: pytest.MonkeyPatch, background: bool,
) -> None:
    sid = _strategy()
    checked = []

    def artifacts(result_id: str, *_: object, **kwargs: object) -> None:
        checked.append(_row(sid)["stage"])
        with db.get_db() as conn:
            cfg = conn.execute("SELECT config_json FROM backtest_results WHERE result_id=?", (result_id,)).fetchone()
            checked.append(json.loads(cfg[0]).get("status"))

    monkeypatch.setattr(api_core, "_write_backtest_result_artifacts", artifacts)
    accepted = _submit(_body(sid), background, monkeypatch)
    assert checked == ["quick_screen", "running" if background else None]
    with db.get_db() as conn:
        row = conn.execute("SELECT config_json FROM backtest_results WHERE result_id=?", (accepted["result_id"],)).fetchone()
        assert json.loads(row[0]).get("status", "succeeded") == "succeeded"
        events = conn.execute("SELECT from_state, to_state FROM strategy_events WHERE strategy_id=?", (sid,)).fetchall()
    assert json.loads(_row(sid)["metrics"])["total_trades"] == 120
    assert _row(sid)["stage"] == "gauntlet"
    assert [tuple(e) for e in events] == [("quick_screen", "gauntlet")]


def _supersede(sid: str, change: str) -> None:
    if change == "newer":
        api_core._persist_backtest_result_row(
            result_id=uuid4().hex, strategy_id=sid, result_type="backtest", symbol="ETH",
            timeframe="1h", start_date=None, end_date=None, metrics={"total_trades": 0}, config={},
        )
    elif change in {"workflow", "cancelled"}:
        from forven.gauntlet.store import create_or_get_workflow

        w = create_or_get_workflow(strategy_id=sid, created_by="pytest")
        if change == "cancelled":
            engine.cancel_workflow(w["id"])
    else:
        with db.get_db() as conn:
            if change == "edited":
                conn.execute("""UPDATE strategies SET params='{"period":42}' WHERE id=?""", (sid,))
            elif change == "trashed":
                conn.execute("UPDATE backtest_results SET deleted_at=datetime('now') WHERE strategy_id=?", (sid,))
            elif change == "market":
                conn.execute("UPDATE strategies SET symbol='SOL' WHERE id=?", (sid,))
            else:
                raise ValueError(change)


@pytest.mark.parametrize("change", ["newer", "edited", "trashed", "market", "workflow", "cancelled"])
def test_newer_decision_before_sync_prevents_metric_and_stage_writes(
    measured: list[dict], monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    sid = _strategy()
    before = _row(sid)
    monkeypatch.setattr(api_core, "_write_backtest_result_artifacts", lambda *a, **kw: _supersede(sid, change))
    api_core.post_backtest_submit(_body(sid))
    row = _row(sid)
    assert row["metrics"] == before["metrics"] and row["stage"] == "quick_screen"


@pytest.mark.parametrize("change", ["newer", "edited", "market", "workflow", "cancelled"])
def test_concurrent_decision_after_screen_is_rechecked_in_lifecycle_transaction(
    measured: list[dict], monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    sid = _strategy()
    real = brain.transition_stage
    called = []

    def transition(*args: object, **kwargs: object) -> dict:
        _supersede(sid, change)
        result = real(*args, **kwargs)
        called.append(result.get("reason_code"))
        return result

    monkeypatch.setattr(brain, "transition_stage", transition)
    api_core.post_backtest_submit(_body(sid))
    assert called == ["stale_validation"]
    assert _row(sid)["stage"] == "quick_screen"


@pytest.mark.parametrize("outcome", ["active", "cancelled", "replaced"])
def test_workflow_owns_screen_selection_and_cancellation_prevents_late_publication(
    measured: list[dict], monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    w, step, pending = _claimed_worker(monkeypatch)
    sid = w["strategy_id"]
    before = _row(sid)
    if outcome == "cancelled":
        engine.cancel_workflow(w["id"])
    elif outcome == "replaced":
        with db.get_db() as conn:
            conn.execute("UPDATE gauntlet_steps SET attempt_count=attempt_count+1 WHERE id=?", (step["id"],))
    with worker.validation_attempt(step, pending["background_job_id"]):
        if outcome == "active":
            api_core.post_backtest_submit(_body(sid))
        else:
            with pytest.raises(HTTPException) as conflict:
                api_core.post_backtest_submit(_body(sid))
            assert conflict.value.status_code == 409
    assert not measured or not measured[0]["sync_strategy_state"]
    assert _row(sid)["metrics"] == before["metrics"] and _row(sid)["stage"] == "quick_screen"
    with db.get_db() as conn:
        rows = conn.execute("SELECT COUNT(*) FROM backtest_results WHERE strategy_id=?", (sid,)).fetchone()[0]
    assert rows == int(outcome == "active")


def test_inline_gauntlet_persists_without_premature_promotion(
    measured: list[dict], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.gauntlet.store import create_or_get_workflow

    sid = _strategy()
    w = create_or_get_workflow(strategy_id=sid, created_by="pytest")
    step = engine.claim_next_step(w["id"])
    assert step and step["step_key"] == "quick_screen"
    with worker.validation_attempt(step):
        result = api_core.post_backtest_submit(_body(sid))
    assert result["status"] == "succeeded"
    assert not measured[0]["sync_strategy_state"]
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM backtest_results WHERE strategy_id=?", (sid,)).fetchone()[0] == 1
        assert not conn.execute("SELECT 1 FROM strategy_events WHERE strategy_id=?", (sid,)).fetchone()


def test_two_submissions_started_in_the_same_millisecond_cannot_collide(
    measured: list[dict], monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = _strategy()
    monkeypatch.setattr(api_core.time, "time", lambda: 1_800_000_000.123)
    body = _body(sid)
    body.fee_bps = 20
    first, second = api_core.post_backtest_submit(body), api_core.post_backtest_submit(body)
    assert first["result_id"] != second["result_id"]
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM backtest_results WHERE strategy_id=?", (sid,)).fetchone()[0] == 2
    assert _row(sid)["stage"] == "quick_screen"
