from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from forven.api_domains import jobs as jobs_domain
from forven.db import create_strategy_container, get_db
from forven.job_history import time_bucket
from forven.portfolio.research import KIND, recent_jobs


def test_jobs_compat_lists_and_fetches_task_jobs(forven_db):
    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO tasks (type, payload, status, created_at, completed_at, error)
            VALUES ('brain_invoke', '{"job_id":"job-123","progress":"50%"}', 'completed', ?, ?, NULL)
            """,
            (now, now),
        )

    jobs = jobs_domain.get_jobs_compat(limit=10)
    job = jobs_domain.get_job_compat("job-123")
    cancel_payload = jobs_domain.cancel_job_compat("job-123")

    assert jobs[0]["id"] == "job-123"
    assert job["progress"] == "50%"
    assert cancel_payload["status"] == "ok"


def test_history_filters_and_orders_by_completion_before_limiting(forven_db):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO tasks(type,payload,status,created_at,completed_at) VALUES (?,?,?,?,?)",
            ("fixture", '{"job_id":"recently-completed"}', "complete", "2026-12-01T00:00:00Z", "2026-12-04T00:00:00Z"),
        )
        conn.executemany(
            "INSERT INTO tasks(type,payload,status,created_at) VALUES (?,?,?,?)",
            [("fixture", json.dumps({"job_id": f"later-{i}"}), "pending", "2026-12-03T00:00:00Z") for i in range(250)],
        )

    assert jobs_domain.get_jobs_compat(limit=50)[0]["id"] == "recently-completed"
    assert [job["id"] for job in jobs_domain.get_jobs_compat(status="succeeded", limit=1)] == ["recently-completed"]


def test_history_uses_latest_attempt_and_resolves_duplicate_sources_before_filtering(forven_db):
    with get_db() as conn:
        sid, _, _ = create_strategy_container(conn=conn, name="Fixture", type_="macd", symbol="BTC", timeframe="1h", params={})
        conn.executemany(
            "INSERT INTO tasks(type,payload,status,created_at,completed_at) VALUES (?,?,?,?,?)",
            [
                ("fixture", '{"job_id":"retried"}', "error", "2026-12-01T00:00:00Z", "2026-12-03T02:00:00Z"),
                ("fixture", '{"job_id":"retried"}', "completed", "2026-12-02T00:00:00Z", "2026-12-02T02:00:00Z"),
                ("fixture", '{"job_id":"shared"}', "running", "2026-12-01T00:00:00Z", None),
            ],
        )
        conn.execute(
            "INSERT INTO backtest_results(result_id,strategy_id,result_type,config_json,created_at) VALUES (?,?,?,?,?)",
            ("report", sid, "backtest", '{"job_id":"shared","status":"running"}', "2026-12-03T00:00:00Z"),
        )

    assert [(job["id"], job["status"]) for job in jobs_domain.get_jobs_compat(limit=2)] == [
        ("retried", "succeeded"), ("shared", "running"),
    ]
    assert jobs_domain.get_jobs_compat(status="failed", limit=1) == []
    assert [job["id"] for job in jobs_domain.get_jobs_compat(status="succeeded", limit=2)] == ["retried"]
    assert jobs_domain.get_job_compat("retried")["status"] == "succeeded"
    with get_db() as conn:
        assert conn.execute("SELECT json_extract(config_json, '$.status') FROM backtest_results WHERE result_id = 'report'").fetchone()[0] == "running"


def test_history_uses_portfolio_updates_and_ignores_duplicate_task_status(forven_db):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO data_jobs(id,kind,title,status,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            ("dj-finished", KIND, "Finished", "failed", "2026-12-01T00:00:00Z", "2026-12-04T00:00:00Z"),
        )
        conn.executemany(
            "INSERT INTO data_jobs(id,kind,title,status,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            [(f"dj-newer-{i}", KIND, "Pending", "queued", "2026-12-03T00:00:00Z", "2026-12-03T00:00:00Z") for i in range(250)],
        )
        conn.execute(
            "INSERT INTO tasks(type,payload,status,created_at,completed_at) VALUES (?,?,?,?,?)",
            ("fixture", '{"job_id":"dj-finished"}', "completed", "2026-12-02T00:00:00Z", "2026-12-05T00:00:00Z"),
        )

    assert recent_jobs(1)[0]["id"].startswith("dj-newer-")
    assert [(job["id"], job["status"]) for job in jobs_domain.get_jobs_compat(limit=1)] == [("dj-finished", "failed")]
    assert [job["id"] for job in jobs_domain.get_jobs_compat(status="failed", limit=1)] == ["dj-finished"]
    assert jobs_domain.get_jobs_compat(status="succeeded", limit=1) == []


def test_duplicate_attempts_do_not_hide_an_older_distinct_job(forven_db):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO tasks(type,payload,status,created_at) VALUES (?,?,?,?)",
            ("fixture", '{"job_id":"distinct"}', "complete", "2026-12-01T00:00:00Z"),
        )
        conn.executemany(
            "INSERT INTO tasks(type,payload,status,created_at) VALUES (?,?,?,?)",
            [("fixture", '{"job_id":"repeated"}', "complete", "2026-12-02T00:00:00Z") for _ in range(75)],
        )

    assert [job["id"] for job in jobs_domain.get_jobs_compat(status="succeeded", limit=2)] == ["repeated", "distinct"]


@pytest.mark.parametrize("indexed", [False, True])
def test_history_keeps_exact_time_order_across_coarse_bucket_and_legacy_timestamps(forven_db, indexed):
    stamps = {
        "highest": "2026-12-26T00:00:00.000001+00:00",
        "offset-higher": "2026-12-25T23:59:59.999999Z",
        "offset-lower": "2026-12-25T18:59:59.999998-05:00",
        "old-naive": "2026-12-01 23:59:59",
        "old-epoch": "1700000000",
        "bad-year": "0000-12-26T00:00:00Z",
        "bad-time": "2026-12-26T24:00:00Z",
        "nonfinite": "Infinity",
    }
    with get_db() as conn:
        if not indexed:
            conn.execute("DROP INDEX IF EXISTS idx_tasks_job_update")
            conn.execute("DROP INDEX IF EXISTS idx_tasks_job_identity")
            conn.execute("DROP INDEX IF EXISTS idx_backtest_results_job_identity")
        conn.executemany(
            "INSERT INTO tasks(type,payload,status,created_at) VALUES (?,?,?,?)",
            [("fixture", json.dumps({"job_id": name}), " COMPLETE ", stamp) for name, stamp in stamps.items()],
        )
        conn.executemany(
            "INSERT INTO tasks(type,payload,status,created_at) VALUES (?,?,?,?)",
            [("fixture", json.dumps({"job_id": f"same-bucket-{i}"}), "complete", "2026-12-26T00:00:00.000000Z")
             for i in range(70)],
        )

    full_page = [job["id"] for job in jobs_domain.get_jobs_compat(status="succeeded", limit=100)]
    assert full_page[0] == "highest"
    assert full_page[-7:-3] == ["offset-higher", "offset-lower", "old-naive", "old-epoch"]
    assert set(full_page[-3:]) == {"bad-year", "bad-time", "nonfinite"}
    assert jobs_domain.get_jobs_compat(status="succeeded", limit=1)[0]["id"] == "highest"
    assert [job["id"] for job in jobs_domain.get_jobs_compat(status="succeeded", limit=45)] == full_page[:45]


@pytest.mark.parametrize("stamp", ["2026-12-26T00:00:00.000038Z", "2026-12-26 00:00:00"])
def test_history_tied_completions_use_exact_order_without_ranking_the_entire_queue(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, stamp: str,
) -> None:
    with get_db() as conn:
        conn.executemany(
            "INSERT INTO tasks(type,payload,status,created_at,completed_at) VALUES (?,?,?,?,?)",
            [("fixture", json.dumps({"job_id": f"job-{n:04}"}), "failed", "2026-01-01", stamp)
             for n in reversed(range(250))],
        )
        if stamp.endswith("Z"):
            conn.execute(
                "INSERT INTO tasks(type,payload,status,created_at,completed_at) VALUES (?,?,?,?,?)",
                ("fixture", '{"job_id":"z-previous-bucket"}', "failed", "2026-01-01", "2026-12-25T23:59:59.999499Z"),
            )

    resolve = jobs_domain._resolve_compat_job_rows

    def bounded(
        conn: sqlite3.Connection, limit: int, status: str | None, portfolio_kind: str, job_ids: str | None,
    ) -> list[sqlite3.Row]:
        assert job_ids is not None and len(json.loads(job_ids)) <= limit * 2
        return resolve(conn, limit, status, portfolio_kind, job_ids)

    monkeypatch.setattr(jobs_domain, "_resolve_compat_job_rows", bounded)
    expected = [f"job-{n:04}" for n in range(249, 199, -1)]
    for status in (None, "failed"):
        assert [row["id"] for row in jobs_domain.get_jobs_compat(status=status, limit=50)] == expected


@pytest.mark.parametrize(("earlier", "later"), [
    ("2026-01-01T00:00:00.000499Z", "2026-01-01T00:00:00.00049999999999999999Z"),
    ("9000-12-26T00:00:00.000499Z", "9000-12-26T00:00:00.000500Z"),
])
def test_history_uses_id_tiebreak_when_exact_times_tie_across_buckets(
    forven_db: Path, earlier: str, later: str,
) -> None:
    assert jobs_domain._job_time(earlier) == jobs_domain._job_time(later)
    with get_db() as conn:
        conn.executemany(
            "INSERT INTO tasks(type,payload,status,created_at) VALUES (?,?,?,?)",
            [("fixture", json.dumps({"job_id": f"job-{n:04}"}), "complete", later) for n in range(50)],
        )
        conn.execute(
            "INSERT INTO tasks(type,payload,status,created_at) VALUES (?,?,?,?)",
            ("fixture", '{"job_id":"z-previous-bucket"}', "complete", earlier),
        )

    assert [row["id"] for row in jobs_domain.get_jobs_compat(status="succeeded", limit=1)] == ["z-previous-bucket"]


def test_time_bucket_accepts_aware_sqlite_stamps_and_defers_legacy_edge_values(forven_db):
    with get_db() as conn:
        query = f"SELECT {time_bucket('stamp')} FROM (SELECT ? AS stamp)"
        bucket = conn.execute(query, ("2026-12-26T00:00:00.000000Z",)).fetchone()[0]
        assert bucket is not None
        assert conn.execute(query, ("2026-12-25 19:00:00.000000-05:00",)).fetchone()[0] == bucket
        for stamp in (
            None, "2026-12-26 00:00:00", "2026-02-30T00:00:00Z", "2026-12-26T24:00:00Z",
            "0000-12-26T00:00:00Z", "2026-12-26T00:00:00.070 +00:00", "NaN",
        ):
            assert conn.execute(query, (stamp,)).fetchone()[0] is None


def test_history_ignores_malformed_job_metadata_and_keeps_task_identity(forven_db):
    with get_db() as conn:
        sid, _, _ = create_strategy_container(conn=conn, name="Fixture", type_="macd", symbol="BTC", timeframe="1h", params={})
        ids = []
        for payload in (b"\xff", "broken JSON", "[1,2,3]", '"old note only"'):
            row = conn.execute(
                "INSERT INTO tasks(type,payload,status,created_at) VALUES (?,?,?,?)",
                ("fixture", payload, "complete", "2026-12-03T00:00:00Z"),
            )
            ids.append(f"task_{row.lastrowid}")
        conn.execute(
            "INSERT INTO backtest_results(result_id,strategy_id,result_type,config_json,created_at) VALUES (?,?,?,?,?)",
            ("malformed", sid, "backtest", "invalid config", "2026-12-03T00:00:00Z"),
        )

    assert {job["id"] for job in jobs_domain.get_jobs_compat(status="succeeded", limit=10)} == set(ids)
    assert jobs_domain.get_job_compat(ids[0])["progress"] is None


def test_history_expires_abandoned_backtest_and_preserves_a_running_task_owner(forven_db):
    expired = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with get_db() as conn:
        sid, _, _ = create_strategy_container(conn=conn, name="Fixture", type_="macd", symbol="BTC", timeframe="1h", params={})
        conn.execute(
            "INSERT INTO tasks(type,payload,status,created_at) VALUES (?,?,?,?)",
            ("fixture", '{"job_id":"owned"}', "running", expired),
        )
        conn.executemany(
            "INSERT INTO backtest_results(result_id,strategy_id,result_type,config_json,created_at) VALUES (?,?,?,?,?)",
            [(name, sid, "backtest", json.dumps({"job_id": name, "status": "running"}), expired) for name in ("owned", "stale")],
        )

    assert [job["id"] for job in jobs_domain.get_jobs_compat(status="failed", limit=5)] == ["stale"]
    assert [job["id"] for job in jobs_domain.get_jobs_compat(status="running", limit=5)] == ["owned"]
    with get_db() as conn:
        assert conn.execute("SELECT json_extract(config_json,'$.status') FROM backtest_results WHERE result_id='owned'").fetchone()[0] == "running"
