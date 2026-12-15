"""Data Manager work belongs to the API process that accepted it."""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest

from forven import db
from forven.dataeng import jobs


def _other_api(database: Path, code: str, *arguments: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(database.parent),
        "USERPROFILE": str(database.parent),
        "FORVEN_HOME": str(database.parent),
        "FORVEN_EXECUTION_MODE": "paper",
        "PYTHONNOUSERSITE": "1",
        "OPENBLAS_NUM_THREADS": "1",
    }
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    script = "import sys, os\nfrom forven.dataeng import jobs\n" + code
    return subprocess.run(
        [sys.executable, "-c", script, *arguments], cwd=Path(__file__).resolve().parents[1],
        text=True, capture_output=True, check=True, timeout=30, env=env,
    ).stdout.strip()


def test_api_restart_preserves_active_sibling_work_and_deduplication(forven_db: Path) -> None:
    started = threading.Event()
    finish = threading.Event()

    def run(ctx: jobs.JobContext) -> dict:
        started.set()
        assert finish.wait(20)
        return {"imported": 3}

    job = jobs.submit("csv_import", run, title="Operator import", dedupe_key="one-file")
    try:
        assert started.wait(5)
        result = _other_api(forven_db, """
import json
def duplicate(ctx):
    raise AssertionError("duplicate import started")
recovered = jobs.recover_interrupted()
job = jobs.submit("csv_import", duplicate, title="Duplicate", dedupe_key="one-file")
print(json.dumps([recovered, job['id'], job['status']]))
""")
        assert json.loads(result) == [0, job["id"], "running"]
        active = jobs.get_job(job["id"])
        assert active["params"] == {} and active["result"] is None
        assert "pid" not in json.dumps(active)
    finally:
        finish.set()
        final = jobs.wait_for(job["id"], timeout=5)
    assert final["status"] == "succeeded"
    assert final["error"] is None
    assert final["result"] == {"imported": 3}
    with db.get_db() as conn:
        assert not conn.execute("SELECT key FROM kv WHERE key LIKE ?", (f"%{job['id']}",)).fetchall()


def test_orphaned_queued_job_is_recovered_after_the_actual_owner_exits(forven_db: Path) -> None:
    job_id = _other_api(forven_db, """
from unittest.mock import Mock
jobs._executor = lambda lane: Mock()
job = jobs.submit("download", lambda ctx: {}, title="Queued before crash")
print(job["id"], flush=True)
os._exit(0)
""")
    assert jobs.get_job(job_id)["status"] == "queued"
    assert jobs.recover_interrupted() == 1
    assert jobs.get_job(job_id)["status"] == "interrupted"
    assert jobs.recover_interrupted() == 0
    with db.get_db() as conn:
        assert not conn.execute("SELECT key FROM kv WHERE key LIKE ?", (f"%{job_id}",)).fetchall()


def test_cancelled_job_is_never_revived_by_a_stale_worker(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending = Mock()
    monkeypatch.setattr(jobs, "_executor", lambda lane: pending)
    runner = Mock(return_value={})
    queued = jobs.submit("download", runner, title="One")
    job_id = queued["id"]
    assert jobs.cancel_job(job_id)["status"] == "cancelled"
    real_get = jobs.get_job
    with monkeypatch.context() as stale:
        stale.setattr(jobs, "get_job", lambda key: queued)
        jobs._run(job_id, runner)
    runner.assert_not_called()
    assert real_get(job_id)["status"] == "cancelled"


def test_cancel_click_racing_a_claim_remains_cooperative(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    finish = threading.Event()

    def run(ctx: jobs.JobContext) -> dict:
        started.set()
        assert finish.wait(10)
        ctx.check_cancel()
        return {}

    job = jobs.submit("download", run, title="One")
    job_id = job["id"]
    try:
        assert started.wait(5)
        real_get = jobs.get_job
        reads = []

        def stale_get(key: str) -> dict:
            reads.append(key)
            row = real_get(key)
            return {**row, "status": "queued"} if len(reads) == 1 else row

        with monkeypatch.context() as stale:
            stale.setattr(jobs, "get_job", stale_get)
            active = jobs.cancel_job(job_id)
        assert active["status"] == "running"
        assert active["cancel_requested"] is True
    finally:
        finish.set()
        final = jobs.wait_for(job_id, timeout=5)
    assert final["status"] == "cancelled"


def test_submission_failure_does_not_leave_a_zombie_or_a_waiter(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = Mock()
    pool.submit.side_effect = RuntimeError("executor shutdown")
    monkeypatch.setattr(jobs, "_executor", lambda lane: pool)
    job = jobs.submit("download", Mock(), title="One")
    assert job["status"] == "failed"
    assert job["error"]["code"] == "dispatch_failed"
    assert "retry" in job["error"]["message"].lower()
    assert job["id"] not in jobs._done_events
    assert jobs.recover_interrupted() == 0


@pytest.mark.parametrize("condition", ["live", "reused", "unknown", "remote", "bad"])
def test_only_confirmed_dead_local_owners_lose_their_jobs(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, condition: str,
) -> None:
    import psutil

    worker = Mock()
    worker.status.return_value = psutil.STATUS_RUNNING
    worker.create_time.return_value = 200 if condition == "reused" else 100
    if condition == "unknown":
        worker.status.side_effect = psutil.AccessDenied(123)
    monkeypatch.setattr(psutil, "Process", lambda pid: worker)
    record = {"host": "elsewhere" if condition == "remote" else jobs._host_identity(), "pid": 123, "born": 100}
    key = jobs._OWNER_PREFIX + "dj-job"
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO data_jobs (id,kind,title,status,routine,created_at,updated_at) "
            "VALUES ('dj-job','download','test','running',1,'2020-01-01','2020-01-01')"
        )
        conn.execute("INSERT INTO kv(key,value) VALUES (?,?)", (key, "broken" if condition == "bad" else json.dumps(record)))
    assert jobs.prune_jobs(keep_days=1, keep_routine=0) == 0
    assert jobs.recover_interrupted() == int(condition == "reused")
    expected = "interrupted" if condition == "reused" else "running"
    assert jobs.get_job("dj-job")["status"] == expected
    with db.get_db() as conn:
        assert bool(conn.execute("SELECT 1 FROM kv WHERE key=?", (key,)).fetchone()) == (condition != "reused")
