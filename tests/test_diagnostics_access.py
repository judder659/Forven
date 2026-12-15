"""Diagnostic snapshots and checkpoint resumes have different access requirements."""

import json
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from sqlite3 import Connection

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from forven import diagnostics, task_progress
from forven.api_security import ApiKeyMiddleware, CsrfOriginMiddleware
from forven.db import get_db
from forven.routers.diagnostics import router

BASE = "/api/diagnostics"
RESUMABLE = f"{BASE}/resumable"


def _client() -> TestClient:
    app = FastAPI()
    app.add_middleware(ApiKeyMiddleware)
    app.add_middleware(CsrfOriginMiddleware)
    app.include_router(router)
    return TestClient(app)


def _task() -> int:
    with get_db() as conn:
        cursor = conn.execute(
            """INSERT INTO agent_tasks (agent_id, title, description, type, status)
               VALUES ('researcher', 'private report title', '', 'general', 'interrupted')"""
        )
        tid = int(cursor.lastrowid)
    task_progress.checkpoint(tid, "phase", {"internal": "private checkpoint"})
    return tid


def test_operator_required_for_both_resumable_reads_and_requeue(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_key, operator_key = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    monkeypatch.setenv("FORVEN_API_KEY", api_key)
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", operator_key)
    client = _client()
    tid = _task()
    path = f"{RESUMABLE}/{tid}/resume"
    api = {"x-api-key": api_key}
    operator = {"x-operator-key": operator_key}
    for headers in ({}, api, operator, {**api, "x-operator-key": "wrong"}):
        assert client.get(RESUMABLE, headers=headers).status_code == 401
        assert client.post(path, headers=headers).status_code == 401
    with get_db() as conn:
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()[0] == "interrupted"

    headers = {**api, **operator}
    result = client.get(RESUMABLE, headers=headers)
    assert result.status_code == 200
    row = result.json()["tasks"][0]
    assert row["id"] == tid and row["title"] == "private report title"
    assert row["checkpoint_count"] == 1 and row["latest_checkpoint"]["key"] == "phase"
    assert row["latest_checkpoint"]["payload"] is None
    assert "private checkpoint" not in result.text
    resumed = client.post(path, headers=headers)
    assert resumed.status_code == 200 and resumed.json() == {"ok": True, "task_id": tid}
    assert client.post(path, headers=headers).status_code == 404
    assert client.get(RESUMABLE, headers=headers).json() == {"tasks": []}
    assert task_progress.read_checkpoint(tid, "phase") == {"internal": "private checkpoint"}


def test_resumable_fails_closed_with_missing_server_key_but_honours_keyless_loopback(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FORVEN_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("FORVEN_OPERATOR_KEY", raising=False)
    key = secrets.token_urlsafe(24)
    monkeypatch.setenv("FORVEN_API_KEY", key)
    client = _client()
    path = f"{RESUMABLE}/{_task()}/resume"
    assert client.get(RESUMABLE, headers={"x-api-key": key}).status_code == 503
    assert client.post(path, headers={"x-api-key": key}).status_code == 503
    monkeypatch.delenv("FORVEN_API_KEY")
    assert client.get(RESUMABLE).status_code == 200
    assert client.post(path).status_code == 200


def test_snapshot_keeps_health_evidence_without_operator_details(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = secrets.token_urlsafe(24)
    monkeypatch.setenv("FORVEN_API_KEY", key)
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", secrets.token_urlsafe(24))
    _task()
    monkeypatch.setattr(diagnostics, "ALL_CHECKS", [
        diagnostics.check_resumable_tasks,
        lambda: diagnostics.CheckResult("forven_home", "pass", "/private/profile OK", {"path": "/private/profile"}),
        lambda: diagnostics.CheckResult("auth_providers", "warn", "No valid provider", {"rows": [["name", "expired", "private validity"]]}),
        lambda: diagnostics.CheckResult("database", "fail", "private error", {"error": "private exception"}),
    ])
    client = _client()
    assert client.get(f"{BASE}/snapshot").status_code == 401
    result = client.get(f"{BASE}/snapshot", headers={"x-api-key": key})
    assert result.status_code == 200
    report = result.json()
    assert "private" not in result.text
    assert report["overall"] == "fail" and report["summary"] == {"pass": 1, "warn": 2, "fail": 1}
    assert report["checks"][0]["detail"] == {"count": 1}
    assert "mainnet_armed" in report and "mainnet_arming" in report
    assert "private report title" in json.dumps(diagnostics.snapshot())


def test_browser_resumable_list_reads_once_and_does_not_select_payloads(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = [_task() for _ in range(5)]
    for tid in ids:
        task_progress.checkpoint(tid, "second", {"iteration": 2})
    queries: list[str] = []

    @contextmanager
    def traced() -> Iterator[Connection]:
        with get_db() as conn:
            conn.set_trace_callback(queries.append)
            yield conn

    monkeypatch.setattr(task_progress, "get_db", traced)
    items = task_progress.list_resumable_tasks(include_payload=False)
    assert [i["id"] for i in items] == list(reversed(ids))
    assert all(i["checkpoint_count"] == 2 and i["latest_checkpoint"]["key"] == "second" for i in items)
    reads = [q.lower() for q in queries if q.strip().lower().startswith("select")]
    assert len(reads) == 1
    assert "payload_json" not in reads[0]
    assert all(i["latest_checkpoint"]["payload"] == {"iteration": 2} for i in task_progress.list_resumable_tasks())
