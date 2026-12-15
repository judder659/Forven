"""Exercise heartbeat writes and task pruning against real, disposable SQLite locks."""
from pathlib import Path
import sqlite3

import pytest

from forven import db, runtime_worker, scheduler


def test_pruning_uses_existing_writer_and_counts_once(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db.kv_set("brain_queue_pruned_total", 7)
    db.kv_set("forven:settings", {"brain_queue_max_pending": 1})
    with db.get_db() as conn:
        conn.executemany(
            "INSERT INTO tasks(type, payload, created_at) VALUES ('brain_invoke', ?, datetime('now', '-20 minutes'))",
            [('{}',), ('{}',), ('{"routine_id": "keep"}',)],
        )
    # Shorten the blocked-writer wait on the old implementation.
    connect = db._connect_db

    def short_wait(timeout: float, isolation_level: str | None = "") -> sqlite3.Connection:
        return connect(timeout=0.01, isolation_level=isolation_level)

    monkeypatch.setattr(db, "_connect_db", short_wait)
    scheduler._expire_old_pending_tasks()
    scheduler._expire_old_pending_tasks()
    assert db.kv_get("brain_queue_pruned_total") == 9
    with db.get_db() as conn:
        pending = conn.execute("SELECT payload FROM tasks WHERE status='pending'").fetchall()
    assert [r[0] for r in pending] == ['{"routine_id": "keep"}']


def test_heartbeat_one_writer_attempt_per_event(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = db._connect_db
    attempts = []

    def trace(timeout: float, isolation_level: str | None = "") -> sqlite3.Connection:
        conn = connect(timeout=0.01, isolation_level=isolation_level)
        conn.set_trace_callback(lambda sql: attempts.append(sql) if sql.startswith("BEGIN") else None)
        return conn

    with db.get_db_immediate():
        monkeypatch.setattr(db, "_connect_db", trace)
        scheduler._record_scheduler_tick_success()
        scheduler._record_scheduler_tick_progress(started=True)
        scheduler._record_scheduler_tick_failure(RuntimeError("locked"))
        runtime_worker._write_api_task_worker_heartbeat("brain", processed=2)
        assert len(attempts) == 4
    assert db.kv_get("scheduler:last_successful_tick") is None
    assert db.kv_get(runtime_worker.API_TASK_WORKER_HEARTBEAT_KEY) is None
    runtime_worker._write_api_task_worker_heartbeat("brain", processed=3)
    payload = db.kv_get(runtime_worker.API_TASK_WORKER_HEARTBEAT_KEY)
    assert payload["processed"] == 3
    assert payload == db.kv_get(runtime_worker._api_task_worker_loop_key("brain"))
    assert len(attempts) == 5


def test_heartbeat_rollback_on_later_insert_failure(forven_db: Path) -> None:
    with db.get_db() as conn:
        conn.execute("""
            CREATE TRIGGER reject_heartbeat BEFORE INSERT ON kv
            WHEN NEW.key='scheduler:consecutive_errors'
            BEGIN SELECT RAISE(ABORT, 'failed write'); END
        """)
    generation = db.kv_write_generation()
    scheduler._record_scheduler_tick_success()
    assert db.kv_get("scheduler:last_successful_tick") is None
    assert db.kv_get("scheduler:last_progress_at") is None
    assert db.kv_write_generation() == generation


def test_gauntlet_worker_count_is_sampled_in_the_scheduler_process(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.gauntlet import worker

    monkeypatch.setattr(worker, "runtime_status", lambda: {"active_steps": 2})
    scheduler._record_scheduler_tick_progress(started=True)
    assert db.kv_get("scheduler:gauntlet_workers") == {
        "checked_at": db.kv_get("scheduler:last_tick_started"), "active": 2,
    }
    monkeypatch.setattr(worker, "runtime_status", lambda: {"active_steps": 0})
    scheduler._record_scheduler_tick_success()
    assert db.kv_get("scheduler:gauntlet_workers") == {
        "checked_at": db.kv_get("scheduler:last_successful_tick"), "active": 0,
    }

    def unavailable() -> dict:
        raise RuntimeError("worker status unavailable")

    monkeypatch.setattr(worker, "runtime_status", unavailable)
    scheduler._record_scheduler_tick_progress()
    assert db.kv_get("scheduler:gauntlet_workers") == {
        "checked_at": db.kv_get("scheduler:last_progress_at"), "active": None,
    }
