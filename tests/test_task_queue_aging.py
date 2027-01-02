from datetime import datetime, timedelta, timezone

import pytest

from forven import db, runtime_worker


@pytest.mark.usefixtures('forven_db')
def test_aged_work_runs_before_new_high_priority_work_but_after_user_work(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('forven.system_mode_policy.is_manual_mode', lambda: False)
    monkeypatch.setattr(db, '_claim_ownership_for_task', lambda *args: ('ok', None))
    now = datetime.now(timezone.utc)
    with db.get_db() as conn:
        for task_id, minutes, source, priority, retry in [
            (91001, 60, 'system', 1, None), (91002, 1, 'system', 4, None),
            (91003, 0, 'user', 0, None), (91004, 90, 'system', 4, (now+timedelta(hours=1)).isoformat()),
        ]:
            conn.execute("INSERT INTO agent_tasks (id,agent_id,type,title,status,priority,source,created_at,retry_at) VALUES (?, 'tester','research','probe','pending',?,?,?,?)",
                         (task_id,priority,source,(now-timedelta(minutes=minutes)).isoformat(),retry))
    claimed = db.claim_pending_agent_tasks('tester', limit=10)
    assert [r['id'] for r in claimed] == [91003, 91001, 91002]


@pytest.mark.usefixtures('forven_db')
def test_research_admitted_after_long_wait_is_not_preempted_again() -> None:
    now = datetime.now(timezone.utc)
    with db.get_db() as conn:
        conn.execute("INSERT INTO agent_tasks (id,agent_id,type,title,status,priority,source,created_at,started_at,input_data) VALUES (91001,'strategy-developer','research','probe','running',1,'system',?,?,'{}')",
                     ((now-timedelta(minutes=60)).isoformat(),(now-timedelta(minutes=5)).isoformat()))
        conn.execute("INSERT INTO agent_tasks (id,agent_id,type,title,status,priority,source,created_at) VALUES (91002,'strategy-developer','generate_strategies','probe','pending',4,'system',?)", (now.isoformat(),))
    assert runtime_worker._preempt_research_for_waiting_creation_tasks() == set()
    with db.get_db() as conn:
        assert conn.execute('SELECT status FROM agent_tasks WHERE id=91001').fetchone()[0] == 'running'


@pytest.mark.usefixtures('forven_db')
def test_queue_health_distinguishes_retry_backoff_from_stuck_work() -> None:
    from forven.control_plane.status import health_check

    now = datetime.now(timezone.utc)
    old = (now - timedelta(hours=2)).isoformat()
    future = (now + timedelta(hours=1)).isoformat()
    with db.get_db() as conn:
        for task_id, status, retry in [(91001, 'pending', None), (91002, 'pending', future),
                                       (91003, 'done', None), (91004, 'failed', None)]:
            conn.execute("INSERT INTO agent_tasks (id,agent_id,type,title,status,created_at,retry_at) VALUES (?,'tester','research','probe',?,?,?)",
                         (task_id,status,old,retry))
    queues = health_check()['details']['queues']
    assert queues['agent_pending'] == 2
    assert queues['agent_running'] == 0
    assert queues['agent_stale_pending'] == 1


@pytest.mark.usefixtures("forven_db")
def test_health_ages_reentered_work_from_the_new_queue_time() -> None:
    from forven.control_plane.status import health_check

    old = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
    with db.get_db() as conn:
        conn.execute("INSERT INTO agent_tasks(id,agent_id,type,title,status,created_at) "
                     "VALUES (91001,'tester','research','probe','pending',?)", (old,))
        conn.execute("INSERT INTO tasks(id,type,status,payload,created_at) "
                     "VALUES (91001,'brain_invoke','pending','{}',?)", (old,))
        db.record_queue_reentry(conn, 91001)
        db.record_queue_reentry(conn, -91001)
    queues = health_check()["details"]["queues"]
    assert queues["agent_pending"] == queues["brain_pending"] == 1
    assert queues["agent_stale_pending"] == queues["brain_stale_pending"] == 0
    with db.get_db() as conn:
        conn.execute("UPDATE kv SET updated_at=? WHERE key=?", (old, f"{db.QUEUE_REENTRY_PREFIX}-91001"))
    queues = health_check()["details"]["queues"]
    assert queues["agent_stale_pending"] == 0
    assert queues["brain_stale_pending"] == 1


@pytest.mark.usefixtures("forven_db")
def test_health_distinguishes_disabled_workers_from_stalled_work() -> None:
    from forven.control_plane.status import health_check

    old = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
    with db.get_db() as conn:
        for name in ("tester", "brain"):
            conn.execute("INSERT OR REPLACE INTO agents(id,name,role,enabled,created_at,updated_at) "
                         "VALUES (?,?,?,0,?,?)", (name, name, name, old, old))
        conn.execute("INSERT INTO agent_tasks(agent_id,type,title,status,created_at) "
                     "VALUES ('tester','research','probe','pending',?)", (old,))
        conn.execute("INSERT INTO tasks(type,status,payload,created_at) "
                     "VALUES ('brain_invoke','pending','{}',?)", (old,))
    paused = health_check()["details"]["queues"]
    assert paused["agent_pending"] == paused["brain_pending"] == 1
    assert paused["agent_stale_pending"] == paused["brain_stale_pending"] == 0
    with db.get_db() as conn:
        conn.execute("UPDATE agents SET enabled=1 WHERE id IN ('tester','brain')")
    active = health_check()["details"]["queues"]
    assert active["agent_stale_pending"] == active["brain_stale_pending"] == 1


@pytest.mark.usefixtures('forven_db')
def test_health_reports_only_enabled_overdue_jobs_without_a_running_owner() -> None:
    from forven.control_plane.status import health_check

    now = datetime.now(timezone.utc)
    old = (now - timedelta(minutes=10)).astimezone(timezone(timedelta(hours=-3))).isoformat()
    future = (now + timedelta(minutes=10)).isoformat()
    with db.get_db() as conn:
        conn.execute('DELETE FROM scheduler_jobs')
        for job_id, enabled, due, running in [
            ('overdue', 1, old, None), ('running', 1, old, now.isoformat()),
            ('future', 1, future, None), ('disabled', 0, old, None),
            ('unknown', 1, None, None), ('invalid', 1, 'invalid', None),
        ]:
            conn.execute(
                "INSERT INTO scheduler_jobs (id,name,enabled,schedule_type,schedule_expr,command,next_run_at,running_since) VALUES (?,? ,?,'interval','300','test',?,?)",
                (job_id, job_id, enabled, due, running),
            )
    detail = health_check()['details']
    assert detail['overdue_due_scheduler_jobs'] == 1
    assert detail['overdue_due_scheduler_job_ids'] == ['overdue']


@pytest.mark.usefixtures("forven_db")
@pytest.mark.asyncio
async def test_health_degrades_only_while_execution_lock_has_a_current_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from forven import scheduler
    from forven.routers.status import router

    monkeypatch.delenv("FORVEN_BOT_OWNS_RUNTIME", raising=False)
    monkeypatch.setattr(runtime_worker, "get_api_task_worker_status", lambda: {"fresh": True})
    monkeypatch.setattr("forven.control_plane.runtime_diagnostics.runtime_thread_health", lambda: [])
    monkeypatch.setattr("forven.loop_watchdog.loop_lag_issues", lambda: [])
    now = datetime.now(timezone.utc)
    db.kv_set("scheduler:last_progress_at", now.isoformat())
    job_id = "forven-scanner-hourly"
    started = (now - timedelta(minutes=4)).replace(microsecond=500000)
    due = (now + timedelta(minutes=1)).isoformat()
    with db.get_db() as conn:
        conn.execute("DELETE FROM scheduler_jobs")
        conn.execute(
            """INSERT INTO scheduler_jobs
               (id, name, enabled, schedule_type, schedule_expr, command, next_run_at)
               VALUES (?, 'private-name', 1, 'interval', '300000', 'scanner', ?)""",
            (job_id, due),
        )
    assert scheduler._try_mark_job_running(job_id, started)
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/health")).json()["status"] == "ok"
        scheduler._update_job_state(job_id, "error", "Job execution timed out: private-data", due, keep_lock=True)
        for path in ("/api/health", "/health"):
            response = await client.get(path)
            assert response.status_code == 200
            assert "private-" not in response.text
            payload = response.json()
            assert payload["status"] == "degraded"
            assert payload["issues"] == ["Execution scanner lock still held after error"]
            details = payload["details"]
            assert details["overdue_due_scheduler_jobs"] == details["long_running_scheduler_jobs"] == 0
            lock = details["execution_scanner_lock_after_failure"]
            assert lock["running_since"] == started.isoformat()
            assert lock["held_seconds"] >= 239
        with db.get_db() as conn:
            assert conn.execute("SELECT running_since FROM scheduler_jobs").fetchone()[0] == started.isoformat()
            conn.execute("UPDATE scheduler_jobs SET running_since = NULL")
        assert (await client.get("/api/health")).json()["status"] == "ok"


@pytest.mark.usefixtures("forven_db")
def test_execution_scanner_lock_matches_only_the_current_claim() -> None:
    from forven.control_plane.status import health_check

    start = (datetime.now(timezone.utc) - timedelta(minutes=4)).replace(microsecond=500000)
    previous = (start - timedelta(microseconds=1)).isoformat()
    reported = (start + timedelta(minutes=3)).astimezone(timezone(timedelta(hours=-3))).isoformat()
    execution = "forven-scanner-hourly"
    for job_id, status, last_run, expected in [
        (execution, "error", previous, False),
        (execution, "timeout", reported, True),
        (execution, " FAILED ", reported, True),
        (execution, "ok", reported, False),
        (execution, "error", "invalid", False),
        (execution, "error", None, False),
        (execution, "error", (start + timedelta(days=1)).isoformat(), False),
        ("forven-scanner-signal", "error", reported, False),
    ]:
        with db.get_db() as conn:
            conn.execute("DELETE FROM scheduler_jobs")
            conn.execute(
                """INSERT INTO scheduler_jobs
                   (id, name, enabled, schedule_type, schedule_expr, command, running_since, last_run_at, last_status)
                   VALUES (?, 'test', 1, 'interval', '300000', 'test', ?, ?, ?)""",
                (job_id, start.isoformat(), last_run, status),
            )
        lock = health_check()["details"]["execution_scanner_lock_after_failure"]
        assert bool(lock) is expected, (job_id, status, last_run)
