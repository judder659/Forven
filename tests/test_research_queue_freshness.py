"""Repeated checks extend only the matching pair and configuration."""

import sqlite3
from datetime import datetime
from collections.abc import Callable
import pytest
from forven.research_missions import (
    policy,
    research_pilot as pilot,
    research_policy as grants,
    worker,
    shadow_backlog,
)
from forven.research_missions.models import MissionError
from tests.test_research_shadow_backlog import (
    _set,
    _time,
    _heartbeats,
    LIMITS,
    SETTINGS,
    queue as queue,
    profile as profile,
)


@pytest.fixture
def exercise(
    queue: sqlite3.Connection, profile: None, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> Callable:
    for flag in (
        "FORVEN_RESEARCH_PHASE3",
        "FORVEN_API_CONTROL_PLANE_ONLY",
        "FORVEN_RESEARCH_PORTFOLIO",
        "FORVEN_RESEARCH_PROPOSALS",
        "FORVEN_RESEARCH_PHASE4_SHADOW",
        "FORVEN_RESEARCH_PHASE4",
    ):
        monkeypatch.setenv(flag, "1")
    monkeypatch.setattr(
        "socket.socket.connect", lambda *args: pytest.fail("Unexpected network access")
    )
    monkeypatch.setattr(policy, "now", lambda: _time())
    pilot.change(
        grants.Change(
            expected_version=0,
            mode=getattr(request, "param", "autonomous"),
            grant={
                "expires_at": _time(7200),
                "scopes": ["queue_replay"],
                "max_experiments": 2,
                "concurrency": 1,
                "daily_tokens": 16,
                "weekly_tokens": 32,
            },
        )
    )

    def sample(t: int, *, free: bool = False) -> dict:
        if free:
            queue.execute(
                "UPDATE agent_tasks SET status='done',completed_at=? WHERE id=(SELECT min(id) FROM agent_tasks)",
                (_time(t - 1),),
            )
        _heartbeats(queue, t)
        if t % 900 == 300:
            queue.execute(
                "UPDATE scheduler_jobs SET last_run_at=?,next_run_at=?",
                (_time(t), _time(t + 900)),
            )
        queue.commit()
        monkeypatch.setattr(policy, "now", lambda: _time(t))
        return pilot.cycle(pilot.Cycle(expected_version=1))

    assert sample(0)["id"] is None and sample(300)["id"] is None
    return sample


def test_fresh_pressure_long_wait(
    queue: sqlite3.Connection, exercise: Callable
) -> None:
    for t in (600, 900, 1200):
        assert exercise(t)["id"] is None
    assert queue.execute(
        "SELECT code,confirmed,last_at FROM research_shadow_pressure"
    ).fetchone() == ("queue_replay", 1, _time(1200))
    assert queue.execute(
        "SELECT created_at FROM research_shadow_signals"
    ).fetchall() == [(_time(300),)]
    result = exercise(1500, free=True)
    assert result["id"]
    detail = pilot.detail(result["id"])
    assert detail["state"] == "dispatched"
    assert detail["source_at"] == _time(300)
    assert detail["expires_at"] == datetime.fromisoformat(_time(1200 + 12 * 60)).isoformat(timespec="microseconds")
    assert exercise(1501)["id"] is None


def test_settings_drift_after_completion(
    queue: sqlite3.Connection, exercise: Callable
) -> None:
    key = exercise(600, free=True)["id"]
    assert key and worker.process_one(delegated_only=True)
    exercise(601)
    detail = pilot.detail(key)
    assert detail["state"] == "completed" and not detail["setting_diff"]["stale"]
    assert detail["plan"]["queue_baseline"] == shadow_backlog.baseline(queue)
    _set(
        queue,
        SETTINGS,
        {"research_settings": {**LIMITS, "strategy_creation_daily_budget": 1}},
    )
    queue.commit()
    assert detail["plan"]["queue_baseline"] != shadow_backlog.baseline(queue)
    after = pilot.detail(key)
    assert after["setting_diff"]["stale"] and after["setting_diff"]["reason"]
    assert after["outcome"] == detail["outcome"]
    queue.execute("UPDATE scheduler_jobs SET enabled=0")
    queue.commit()
    assert "unavailable" in pilot.detail(key)["setting_diff"]["reason"]


def test_service_interruption_closes_confirmation(queue: sqlite3.Connection, exercise: Callable) -> None:
    queue.execute("UPDATE scheduler_jobs SET enabled=0")
    assert not exercise(360)["id"]
    queue.execute("UPDATE scheduler_jobs SET enabled=1")
    assert not exercise(600, free=True)["id"]


def test_new_grant_cannot_reuse_waiting_pair(
    queue: sqlite3.Connection, exercise: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pilot.change(grants.Change(expected_version=1, mode="assisted", grant=pilot.status()["grant"]))
    queue.execute("UPDATE agent_tasks SET status='done',completed_at=? WHERE id=(SELECT min(id) FROM agent_tasks)",
                  (_time(599),))
    _heartbeats(queue, 600)
    queue.commit()
    monkeypatch.setattr(policy, "now", lambda: _time(600))
    assert not pilot.cycle(pilot.Cycle(expected_version=2))["id"]


@pytest.mark.parametrize("exercise", ["assisted"], indirect=True)
def test_assisted_approval_expires_from_last_matching_confirmation(
    queue: sqlite3.Connection, exercise: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for t in (600, 900, 1200):
        assert not exercise(t)["id"]
    key = exercise(1500, free=True)["id"]
    item = pilot.detail(key)
    assert item["actionable"] and item["declinable"]
    _heartbeats(queue, 1921)
    queue.commit()
    monkeypatch.setattr(policy, "now", lambda: _time(1921))
    assert not pilot.detail(key)["actionable"]
    with pytest.raises(MissionError):
        pilot.decide(key, pilot.Decision(expected_version=1, policy_version=1,
                                         evidence_digest=item["evidence_digest"], action="accept"))
    assert queue.execute("SELECT COUNT(*) FROM research_grant_usage").fetchone()[0] == 0
