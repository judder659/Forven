"""Synthetic operator data must never become status, error or log credentials."""

import json
import secrets
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from forven.db import get_db, log_activity

AGENT = "private-test"


@pytest.fixture
def history(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, tuple[str, ...], str]]:
    from forven.api import app

    api, operator = (secrets.token_hex(21) for _ in range(2))
    monkeypatch.setenv("FORVEN_API_KEY", api)
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", operator)
    token, host, query, metadata, nested = (secrets.token_hex(13) for _ in range(5))
    address, key = ("0x" + secrets.token_hex(size) for size in (20, 32))
    raw = f"Provider retry. Bearer {token} https://{host}.example.invalid/service?token={query} {address} {key}"
    detail = {"api_key": metadata, "stream": "funding"}
    with get_db() as db:
        db.execute("INSERT INTO agents(id,name,role) VALUES (?, ?, ?)", (AGENT, "Research", "Review"))
        db.execute(
            "INSERT INTO agent_tasks(agent_id,type,title,input_data,error,status,display_id,completed_at) "
            "VALUES (?, 'research', 'Test a symbol', ?, ?, 'failed', 'T308', datetime('now'))",
            (AGENT, json.dumps({"source": "manual", "auth": {"access_token": nested}}), raw),
        )
        db.execute(
            "INSERT INTO scheduler_jobs(id,name,schedule_type,schedule_expr,command,payload,last_status,last_error,last_run_at) "
            "VALUES ('privacy-job','fixture job','interval','10m','research',?,'error',?,datetime('now'))",
            (json.dumps(detail), raw),
        )
        log_activity("error", f"agent:{AGENT}", raw, detail, conn=db)
    client = TestClient(app, headers={"x-api-key": api, "x-operator-key": operator})
    try:
        yield client, (token, host, query, address, key, metadata, nested), raw
    finally:
        client.close()


@pytest.mark.parametrize("path", [
    "logs", "scheduler", f"agents/{AGENT}/terminal", "agents/fleet", "agents/activity",
    "agent-tasks", "pipeline/activity", "pipeline/errors",
])
def test_logs_and_worker_errors_hide_credentials_but_keep_next_steps(
    history: tuple[TestClient, tuple[str, ...], str], path: str,
) -> None:
    client, markers, raw = history
    assert client.get(f"/api/{path}", headers={"x-operator-key": ""}).status_code == 401
    response = client.get(f"/api/{path}")
    assert response.status_code == 200
    assert "Provider retry" in response.text
    assert not any(marker in response.text for marker in markers)
    if path in {"logs", "scheduler", "pipeline/activity"}:
        assert "funding" in response.text
    if path == "agent-tasks":
        assert "manual" in response.text
    with get_db() as db:
        assert db.execute("SELECT error FROM agent_tasks WHERE agent_id=?", (AGENT,)).fetchone()[0] == raw
        assert db.execute("SELECT message FROM activity_log WHERE source=?", (f"agent:{AGENT}",)).fetchone()[0] == raw


def test_terminal_matches_literal_agent_id(history: tuple[TestClient, tuple[str, ...], str]) -> None:
    client, _, _ = history
    with get_db() as db:
        db.execute("INSERT INTO agents(id, name, role) VALUES ('agent_a', 'A', 'Research')")
        log_activity("info", "agent:agent_a:run", "Own activity", conn=db)
        log_activity("info", "agent:agent-a:run", "Other activity", conn=db)
    response = client.get("/api/agents/agent_a/terminal")
    assert response.status_code == 200
    assert [row["message"] for row in response.json()["logs"]] == ["Own activity"]


def test_log_view_preserves_shape_and_counts_without_writing_masked_values() -> None:
    from forven.operational_privacy import log_view

    token = secrets.token_hex(16)
    data = {
        "job": "Run strategy", "total_tokens": 177, "n_trials": 30,
        "data": json.dumps({"api_key": token, "stream": "funding"}),
        "tasks": [{"error": f"HTTP 403, check X-Api-Key: {token} then retry."}],
        "provider": {"base_url": f"https://{token}.example.invalid/model", "discord_token": token},
    }
    result = log_view(data)
    assert token not in str(result)
    assert json.loads(result["data"])["stream"] == "funding"
    assert result["total_tokens"] == 177 and result["n_trials"] == 30
    assert "HTTP 403" in result["tasks"][0]["error"] and "then retry" in result["tasks"][0]["error"]
    assert result == log_view(result)
    assert json.loads(data["data"])["api_key"] == token


@pytest.mark.parametrize("value", [
    "x" * 24 + "." + "a" * 6 + "." + "b" * 31,
    "sk-" + "x" * 23, "ghp_" + "f" * 38, "0x" + "b" * 40, "0x" + "a" * 64,
])
def test_common_secret_shapes_are_still_filtered(value: str) -> None:
    from forven.operational_privacy import log_text

    assert value not in log_text(f"Retry after invalid credentials {value}")


def test_full_heartbeat_shares_only_queue_and_approval_metadata(
    history: tuple[TestClient, tuple[str, ...], str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.control_plane import status

    client, markers, _ = history
    note = secrets.token_hex(18)
    monkeypatch.setattr(status, "get_dashboard", lambda: {"execution_mode": "paper"})
    monkeypatch.setattr("forven.api_domains.trading.read_open_trades", lambda **kw: [])
    with get_db() as db:
        db.execute(
            "UPDATE agent_tasks SET title=?, description=? WHERE agent_id=?", (note, note, AGENT),
        )
        db.execute(
            "INSERT INTO approvals(approval_type,target_type,target_id,status,reason,created_at,updated_at) "
            "VALUES ('strategy_promotion_approval','strategy','S00001','pending_approval',?,datetime('now'),datetime('now'))",
            (note,),
        )
    for path in ("/api/system/heartbeat", "/api/forven/system/heartbeat"):
        result = client.get(path, headers={"x-operator-key": ""})
        assert result.status_code == 200
        assert note not in result.text and all(marker not in result.text for marker in markers)
        snapshot = result.json()
        task = next(t for t in snapshot["agent_tasks"] if t["agent_id"] == AGENT)
        assert task["source"] == "agent_tasks" and task["status"] == "failed"
        assert not {"title", "description", "error", "input_data", "output_data", "audit_log"} & task.keys()
        approval = next(a for a in snapshot["approvals"] if a["target_id"] == "S00001")
        assert approval["status"] == "pending_approval"
        assert not {"reason", "payload", "context", "details"} & approval.keys()
    assert note in client.get("/api/agent-tasks").text
