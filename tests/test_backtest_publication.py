"""A stale interactive worker may neither republish nor retire a newer result."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from forven import api_core, db
from forven.api_domains import backtest_jobs as worker
from forven.api_domains import jobs
from forven.gauntlet.worker import owner_is_alive, process_owner
from forven.robustness.engine import _cleanup_orphaned_running_jobs
from tests.test_api_core_realtime import _insert_strategy


@pytest.fixture
def submission(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> dict:
    _insert_strategy("S31000", params={"period": 14})
    monkeypatch.setattr(worker, "_CAPACITY", threading.BoundedSemaphore(1))
    monkeypatch.setattr(worker._EXECUTOR, "submit", lambda *_: None)
    return worker.submit_backtest_job(api_core.BacktestSubmitBody(strategy_id="S31000", preserve_result=True))


def _snapshot(result_id: str) -> dict:
    with db.get_db() as conn:
        row = conn.execute("SELECT * FROM backtest_results WHERE result_id=?", (result_id,)).fetchone()
    return dict(row) if row else {}


def _config(result_id: str, **updates: object) -> dict:
    config = json.loads(_snapshot(result_id)["config_json"])
    if updates:
        config.update(updates)
        with db.get_db() as conn:
            conn.execute("UPDATE backtest_results SET config_json=? WHERE result_id=?", (json.dumps(config), result_id))
    return config


def _publish(job_id: str, result_id: str) -> None:
    api_core._persist_backtest_result_row(
        result_id=result_id, strategy_id="S31000", result_type="backtest", symbol="BTC/USDT",
        timeframe="1h", start_date=None, end_date=None, metrics={"total_trades": 105},
        config={"job_id": job_id, "status": "running", "background_submit": True, **process_owner()},
    )


@pytest.mark.parametrize("event", ["failed", "cancelled", "deleted", "trashed", "removed", "replaced", "measured"])
def test_manual_publication_requires_an_unmodified_running_placeholder(submission: dict, event: str) -> None:
    rid, job = submission["result_id"], submission["job_id"]
    _config(rid, status="running")
    if event == "replaced":
        _config(rid, job_id="different-job")
    elif event in ("failed", "cancelled"):
        _config(rid, status=event)
    else:
        statements = {
            "deleted": "UPDATE backtest_results SET deleted_at=datetime('now') WHERE result_id=?",
            "trashed": "INSERT INTO backtest_result_trash VALUES (?, datetime('now'))",
            "removed": "DELETE FROM backtest_results WHERE result_id=?",
            "measured": """UPDATE backtest_results SET metrics_json='{"total_trades": 98}' WHERE result_id=?""",
        }
        with db.get_db() as conn:
            conn.execute(statements[event], (rid,))
    before = _snapshot(rid)
    with pytest.raises(HTTPException) as conflict:
        _publish(job, rid)
    assert conflict.value.status_code == 409
    assert _snapshot(rid) == before


@pytest.mark.parametrize("phase", ["queued", "running"])
@pytest.mark.parametrize("example", [False, True])
def test_api_restart_retires_orphans_but_keeps_other_workers(
    submission: dict, phase: str, example: bool,
) -> None:
    rid = submission["result_id"]
    if example:
        with db.get_db() as conn:
            conn.execute("UPDATE backtest_results SET result_type='example' WHERE result_id=?", (rid,))
    assert owner_is_alive(_config(rid, status=phase))
    _cleanup_orphaned_running_jobs()
    assert _config(rid)["status"] == phase
    _config(rid, owner_created_at=0)
    _cleanup_orphaned_running_jobs()
    assert _config(rid)["status"] == "failed" and "restart" in _config(rid)["error"].lower()


@pytest.mark.parametrize("event", ["failed", "running", "replaced"])
def test_stale_queued_task_does_not_run_or_write_again(
    submission: dict, monkeypatch: pytest.MonkeyPatch, event: str,
) -> None:
    rid, job = submission["result_id"], submission["job_id"]
    _config(rid, **({"job_id": "replacement"} if event == "replaced" else {"status": event}))
    before = _snapshot(rid)
    monkeypatch.setattr(api_core, "post_backtest_submit", lambda *a, **k: pytest.fail("queued job superseded"))
    worker._run_job(api_core.BacktestSubmitBody(strategy_id="S31000"), job, rid)
    assert _snapshot(rid) == before
    assert worker._CAPACITY.acquire(blocking=False)


@pytest.mark.parametrize("event", ["heartbeat", "completion"])
def test_stale_poll_cannot_overwrite_concurrent_worker_progress(submission: dict, event: str) -> None:
    rid = submission["result_id"]
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    stale = _config(rid, status="running", heartbeat_at=old)
    terminal = "succeeded" if event == "completion" else "running"
    _config(rid, status=terminal, heartbeat_at=db._now())
    before = _snapshot(rid)
    with db.get_db() as conn:
        status, cfg = jobs._maybe_expire_stale_job(conn, rid, stale, old)
    assert _snapshot(rid) == before
    assert status == terminal and cfg == _config(rid)


def test_polling_does_not_cut_the_optimizer_deadline_to_fifteen_minutes(submission: dict) -> None:
    rid = submission["result_id"]
    old = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
    with db.get_db() as conn:
        conn.execute("UPDATE backtest_results SET result_type='optimization' WHERE result_id=?", (rid,))
    _config(rid, status="running", heartbeat_at=old, background_submit=False)
    assert jobs.get_job_compat(submission["job_id"])["status"] == "running"
    _config(rid, owner_created_at=0)
    assert jobs.get_job_compat(submission["job_id"])["status"] == "failed"


def test_running_worker_publishes_once_before_the_final_heartbeat(submission: dict) -> None:
    rid, job = submission["result_id"], submission["job_id"]
    assert worker._update_job(rid, expected_job=job, expected_status="queued", status="running")
    _publish(job, rid)
    before = _snapshot(rid)
    assert owner_is_alive(json.loads(before["config_json"]))
    assert json.loads(before["metrics_json"]) == {"total_trades": 105}
    with pytest.raises(HTTPException) as conflict:
        _publish(job, rid)
    assert conflict.value.status_code == 409
    assert _snapshot(rid) == before
    assert worker._update_job(rid, expected_job=job, expected_status="running", status="succeeded")
    assert not worker._update_job(rid, expected_job=job, expected_status="running", status="failed")
    assert jobs.get_job_compat(job)["status"] == "succeeded"
