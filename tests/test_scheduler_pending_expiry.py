from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from forven import scheduler


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def test_expire_old_pending_tasks_respects_fresh_brain_callbacks(monkeypatch, tmp_path):
    db_path = tmp_path / "scheduler-expiry.db"

    with _connect(str(db_path)) as conn:
        conn.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
        conn.execute("CREATE TABLE agents (id TEXT PRIMARY KEY, enabled INTEGER)")
        conn.execute("INSERT INTO agents VALUES ('brain', 1)")
        conn.execute(
            """
            CREATE TABLE agent_tasks (
                agent_id TEXT,
                id INTEGER PRIMARY KEY,
                status TEXT,
                created_at TEXT,
                completed_at TEXT,
                error TEXT,
                retry_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY,
                type TEXT,
                status TEXT,
                priority INTEGER,
                created_at TEXT,
                completed_at TEXT,
                error TEXT,
                retry_at TEXT
            )
            """
        )
        now = datetime.now(timezone.utc)
        fresh = (now - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        stale = (now - timedelta(minutes=180)).strftime("%Y-%m-%d %H:%M:%S")
        future_retry = (now + timedelta(minutes=60)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO tasks (id, type, status, priority, created_at, completed_at, error, retry_at) VALUES (1, 'brain_invoke', 'pending', 1, ?, NULL, NULL, NULL)",
            (fresh,),
        )
        conn.execute(
            "INSERT INTO tasks (id, type, status, priority, created_at, completed_at, error, retry_at) VALUES (2, 'brain_invoke', 'pending', 1, ?, NULL, NULL, NULL)",
            (stale,),
        )
        # Stale by created_at but under managed retry (future retry_at) — must
        # survive the reaper: it is intentionally waiting, not stuck.
        conn.execute(
            "INSERT INTO tasks (id, type, status, priority, created_at, completed_at, error, retry_at) VALUES (3, 'brain_invoke', 'pending', 1, ?, NULL, NULL, ?)",
            (stale, future_retry),
        )
        conn.commit()

    monkeypatch.setattr(scheduler, "get_db", lambda: _connect(str(db_path)))

    scheduler._expire_old_pending_tasks()

    with _connect(str(db_path)) as conn:
        rows = conn.execute("SELECT id, status, error FROM tasks ORDER BY id").fetchall()

    assert dict(rows[0]) == {"id": 1, "status": "pending", "error": None}
    assert dict(rows[1])["status"] == "cancelled"
    assert dict(rows[1])["error"] == "Expired: pending too long"
    # Managed-retry task (future retry_at) is exempt from the stale-pending reaper.
    assert dict(rows[2])["status"] == "pending"
    assert dict(rows[2])["error"] is None


def test_recovered_brain_work_gets_its_grace_period_before_pruning(forven_db: Path) -> None:
    from forven import db, system_pause

    system_pause.set_system_mode("auto")
    db.kv_set("forven:settings", {"brain_queue_max_pending": 1})
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO tasks(id,type,payload,status,source,created_at)
               VALUES (12,'brain_invoke','{"source":"keepalive"}','running','system','2020-01-01')""",
        )
        conn.execute("INSERT INTO tasks(id,type,payload,source) VALUES(13,'brain_invoke','{}','user')")
        conn.execute(
            "INSERT INTO agent_tasks(id,agent_id,type,status,created_at) "
            "VALUES (12,'developer','research','pending','2020-01-01')",
        )
    assert db.recover_dangling_runtime_tasks()["brain_requeued"] == 1
    scheduler._expire_old_pending_tasks()
    with db.get_db() as conn:
        assert dict(conn.execute("SELECT id,status FROM tasks")) == {12: "pending", 13: "pending"}
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=12").fetchone()[0] == "cancelled"
        conn.execute(
            "UPDATE kv SET updated_at=datetime('now','-1 hour') WHERE key=?", (f"{db.QUEUE_REENTRY_PREFIX}-12",),
        )
    scheduler._expire_old_pending_tasks()
    with db.get_db() as conn:
        status, error = conn.execute("SELECT status,error FROM tasks WHERE id=12").fetchone()
        assert status == "cancelled" and "generic ping" in error


def test_manual_pause_does_not_consume_pending_lifetime_or_reset_retry_deadlines(forven_db: Path) -> None:
    from forven import db, system_mode_policy, system_pause

    system_pause.set_system_mode("manual")
    with db.get_db() as conn:
        conn.executemany(
            "INSERT INTO agent_tasks(id,type,agent_id,status,source,created_at,retry_at) "
            "VALUES(?, 'research','reader','paused_manual','system','2020-01-01',?)",
            [(11, None), (12, "2099-01-01")],
        )
        conn.executemany(
            "INSERT INTO tasks(id,type,payload,status,source,created_at,retry_at) "
            "VALUES(?,'brain_invoke','{}',?,'system','2020-01-01',?)",
            [(11, "running", None), (12, "paused_manual", "2099-01-01")],
        )
    assert db.recover_dangling_runtime_tasks()["brain_requeued"] == 1
    assert system_mode_policy.get_paused_manual_counts()["total"] == 4
    system_pause.set_system_mode("auto")
    assert system_mode_policy.reconcile_manual_mode_backlog()["total"] == 0
    scheduler._expire_old_pending_tasks()
    with db.get_db() as conn:
        marks = {row[0] for row in conn.execute("SELECT key FROM kv WHERE key GLOB ?", (db.QUEUE_REENTRY_PREFIX + "*",))}
        assert marks == {f"{db.QUEUE_REENTRY_PREFIX}11", f"{db.QUEUE_REENTRY_PREFIX}-11"}
        assert dict(conn.execute("SELECT id,retry_at FROM agent_tasks WHERE status='pending'")) == {
            11: None, 12: "2099-01-01",
        }
        assert dict(conn.execute("SELECT id,retry_at FROM tasks WHERE status='pending'")) == {
            11: None, 12: "2099-01-01",
        }
