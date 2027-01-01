"""The Brain overview keeps in-flight work visible on populated profiles."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from forven.api_domains import brain_console
from forven.db import get_db


def test_brain_reports_enabled_scheduler_failures_without_success_notes(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(brain_console, "resolve_brain_provider_model", lambda: (None, None))
    with get_db() as conn:
        conn.executemany(
            "INSERT INTO scheduler_jobs (id, name, enabled, schedule_type, schedule_expr, command, payload, "
            "last_status, last_error) VALUES (?, ?, ?, 'interval', '300000', 'brain', ?, ?, ?)",
            [
                (job, job, enabled, '{"kind": "brain_invoke"}', status, note)
                for job, enabled, status, note in (
                    ("timeout-job", 1, "timeout", "Private provider error"),
                    ("failure-job", 1, " failed ", "Private provider error"),
                    ("legacy-job", 1, "ERROR", "Private provider error"),
                    ("success-job", 1, " OK ", "0 eligible of 18 scanned"),
                    ("disabled-job", 0, "error", "Private provider error"),
                )
            ],
        )
        schedules = brain_console._load_brain_runtime_status(conn)["schedules"]
    messages = {item["id"]: item["last_error"] for item in schedules}
    assert {key for key, msg in messages.items() if msg} == {"timeout-job", "failure-job", "legacy-job"}
    assert all(msg == "Check the job in Scheduler for details." for msg in messages.values() if msg)


def test_brain_approval_count_agrees_with_current_decisions(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import db, soak
    from forven.control_plane.status import _pending_approval_badge

    monkeypatch.setattr(brain_console, "resolve_brain_provider_model", lambda: (None, None))
    db.insert_approval("task_approval", target_type="task", status="in_progress")
    db.insert_approval("task_approval", target_type="task", status="pending")
    db.insert_approval("stage", target_type="strategy", status="pending_approval")
    db.insert_approval("stage", target_type="strategy", status="pending_approval", expires_at="2000-01-01")
    db.insert_approval("stage", target_type="strategy", status="pending")
    db.insert_approval("stage", target_type="strategy", status="pending")
    with get_db() as conn:
        assert _pending_approval_badge(conn)["count"] == 3
    assert soak._check_queue_health(30)["details"]["pending_approvals"] == 3
    assert brain_console.overview()["stats"]["pending_approvals"] == 3


def test_brain_work_prioritizes_unfinished_and_keeps_only_recent_failures(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(brain_console, "resolve_brain_provider_model", lambda: (None, None))
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=45)).isoformat()
    recent = (now - timedelta(hours=2)).isoformat()
    offset = (now - timedelta(hours=23)).astimezone(timezone(-timedelta(hours=13))).isoformat()
    with get_db() as conn:
        conn.executemany(
            """
            INSERT INTO agent_tasks(title, agent_id, assigned_by, type, status, created_at, completed_at, dismissed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("Running", "brain", "operator", "review", "RuNnInG", old, None, None),
                ("Queued", "worker", "brain", "review", "pending", old, None, None),
                ("Blocked", "brain", None, "review", "BLOCKED", old, old, None),
                ("Paused", "worker", "brain", "review", "paused_manual", old, None, None),
                ("Dismissed hold", "brain", None, "review", "blocked", old, old, recent),
                ("Long-running failure", "worker", "brain", "review", "FAILED", old, recent, None),
                ("Legacy failure", "brain", None, "review", "error", recent, None, None),
                ("Offset failure", "brain", None, "review", "failed", old, offset, None),
                ("Single failure", "brain", None, "analysis", "FAILED", recent, recent, None),
                ("Dismissed failure", "brain", None, "review", "failed", recent, recent, recent),
                ("Unrelated failure", "worker", "operator", "review", "failed", recent, recent, None),
                *[
                    (f"Historical failure {i}", "brain", None, "review", "failed", old, old, None)
                    for i in range(30)
                ],
            ],
        )
    overview = brain_console.overview()
    titles = [task["title"] for task in overview["active_tasks"]]
    assert titles[:4] == ["Running", "Queued", "Blocked", "Paused"]
    assert set(titles[4:]) == {"Long-running failure", "Legacy failure", "Offset failure", "Single failure"}
    assert titles[-1] == "Offset failure"
    assert overview["stats"]["active_tasks"] == 8
    assert overview["stats"]["blocked_tasks"] == 2
    assert overview["stats"]["failed_tasks"] == 4
    assert overview["repeated_failures"] == [{"type": "review", "count": 3}]
    assert all("Dismissed" not in task["title"] for task in overview["recent_tasks"])
    assert any(item["href"] == "/agents?tab=tasks&status=failed" for item in overview["attention"])
    assert any(item["href"] == "/agents?tab=tasks&status=blocked" for item in overview["attention"])

    with get_db() as conn:
        conn.executemany(
            "INSERT INTO agent_tasks(title, assigned_by, type, status, created_at) VALUES (?, 'brain', 'review', 'pending', ?)",
            [(f"Additional queued task {i}", recent) for i in range(25)],
        )
    overview = brain_console.overview()
    assert overview["active_tasks"][0]["title"] == "Running"
    assert len(overview["active_tasks"]) == 20
    assert overview["stats"]["active_tasks"] == 33
    assert overview["stats"]["blocked_tasks"] == 2
    assert overview["stats"]["failed_tasks"] == 4
