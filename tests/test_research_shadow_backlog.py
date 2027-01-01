"""Synthetic queue observations. No scheduler, live provider or external worker."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3

import pytest

from forven import strategy_creation as legacy
from forven.research_missions.shadow_backlog import sample
from tests.test_research_reviews import original as original, profile as profile

NOW = datetime(2040, 1, 1, 12, tzinfo=timezone.utc)
AGENT = legacy.CREATION_AGENT_ID
PROVIDER = "openai"
WORKER = "api:task_worker:last_seen:agent"
HEALTH = "forven:provider-health-runtime"
SETTINGS = "forven:settings"
AUTO = {"paused": False, "generation_paused": False, "system_mode": "auto"}
LIMITS = {"strategy_creation_max_in_flight": 2, "strategy_creation_daily_budget": 12, "outside_idea_share_pct": 0}


def _time(seconds: int = 0) -> str:
    return (NOW + timedelta(seconds=seconds)).isoformat()


def _set(conn: sqlite3.Connection, key: str, value: object) -> None:
    conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)", (key, json.dumps(value)))


def _heartbeats(conn: sqlite3.Connection, seconds: int = 0, **worker: object) -> None:
    _set(conn, "scheduler:last_successful_tick", _time(seconds))
    _set(conn, WORKER, {
        "pid": 1, "loop": "agent", "concurrency": 4, "active_agent_tasks": 0, "processed": 0,
        "updated_at": _time(seconds), **worker,
    })
    epoch = NOW.timestamp() + seconds
    _set(conn, HEALTH, {PROVIDER: {
        "provider": PROVIDER, "state": "ok", "kind": "ok", "last_ok_at": epoch, "last_event_at": epoch,
        "fail_streak": 0, "message": "private service detail",
    }})


def _waiting(conn: sqlite3.Connection) -> None:
    conn.execute("""
        INSERT INTO agent_tasks(agent_id,type,source,created_at,title,input_data)
        VALUES(?,?,'system',?,'private task name',?)
    """, (AGENT, legacy.CREATION_TASK_TYPE, _time(-600), json.dumps({
        "origin_mode": legacy.AUTONOMOUS_ORIGIN, "description": "private strategy",
    })))


@pytest.fixture
def queue(forven_db: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(forven_db)
    try:
        _set(conn, SETTINGS, {"research_settings": LIMITS})
        _set(conn, "system_state", AUTO)
        _set(conn, "scheduler:consecutive_errors", "0")
        _heartbeats(conn)
        conn.execute("""
            INSERT OR REPLACE INTO agents(id,name,role,model,model_id) VALUES(?,'Developer','developer',?,'gpt-test')
        """, (AGENT, PROVIDER))
        conn.execute("""
            INSERT OR REPLACE INTO scheduler_jobs(id,name,schedule_type,schedule_expr,command,payload,
                                                   last_status,last_run_at,next_run_at)
            VALUES('forven-strategy-creation','Creation','interval','900000','strategy-creation',
                   '{"kind":"strategy_creation"}','ok',?,?)
        """, (_time(-600), _time(300)))
        _waiting(conn)
        _waiting(conn)
        conn.commit()
        yield conn
    finally:
        conn.close()


def _check(conn: sqlite3.Connection, expected: str, seconds: int = 0) -> str:
    changes = conn.total_changes
    conn.execute("PRAGMA query_only=ON")
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        result = sample(conn, _time(seconds))
    finally:
        conn.set_trace_callback(None)
        conn.execute("PRAGMA query_only=OFF")
    assert conn.total_changes == changes
    assert statements and all(stmt.strip().startswith("SELECT") for stmt in statements)
    assert result and set(result) == {"key", "version", "code", "fingerprint"}
    assert (result["key"], result["version"], result["code"]) == ("creation", 1, expected)
    assert re.fullmatch("[a-f0-9]{64}", result["fingerprint"])
    return result["fingerprint"]


def test_legacy_admission_and_claim_are_distinct(queue: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(legacy, "_utc_day_start", lambda: NOW.replace(hour=0).isoformat())
    settings = legacy.creation_settings({"research_settings": LIMITS})

    def room() -> int:
        counts = legacy.creation_task_counts(connection=queue)
        return min(settings["max_in_flight"] - counts["in_flight"], settings["daily_budget"] - counts["created_today"])

    assert room() == 0
    _check(queue, "queue_replay")
    queue.execute("UPDATE agent_tasks SET status='running' WHERE id=(SELECT min(id) FROM agent_tasks)")
    _heartbeats(queue, active_agent_tasks=1)
    assert room() == 0
    _check(queue, "queue_busy")  # Three host slots, still only one developer.
    queue.execute("UPDATE agent_tasks SET status='completed' WHERE status='running'")
    _heartbeats(queue)
    assert room() == 1
    _check(queue, "queue_gap")
    queue.execute("UPDATE agent_tasks SET source='user'")
    assert sample(queue, _time()) is None


def test_completed_synthetic_comparison_holds_repeat(original: dict, queue: sqlite3.Connection) -> None:
    assert original["state"] == "completed"
    _check(queue, "queue_prior")


def test_revision_and_waiting_identity_survive_only_relevant_changes(queue: sqlite3.Connection) -> None:
    before = _check(queue, "queue_replay")
    _heartbeats(queue, 240, processed=9)
    queue.execute("UPDATE agent_tasks SET title='replacement private text'")
    _set(queue, SETTINGS, {"research_settings": LIMITS, "theme": "blue"})
    assert before == _check(queue, "queue_replay", 240)
    queue.execute("UPDATE agent_tasks SET status='completed' WHERE id=(SELECT min(id) FROM agent_tasks)")
    _waiting(queue)
    assert before != _check(queue, "queue_replay", 240)
    _set(queue, SETTINGS, {"research_settings": {**LIMITS, "strategy_creation_daily_budget": 14}})
    first = _check(queue, "queue_gap", 240)
    _set(queue, SETTINGS, {"research_settings": {**LIMITS, "strategy_creation_daily_budget": 15}})
    assert first != _check(queue, "queue_gap", 240)


@pytest.mark.parametrize(("key", "value", "expected"), [
    ("system_state", {**AUTO, "paused": True}, "queue_paused"),
    ("system_state", {**AUTO, "system_mode": "manual"}, "queue_paused"),
    ("system_state", {**AUTO, "generation_paused": True}, "queue_paused"),
    ("scheduler:last_successful_tick", _time(-121), "queue_unverified"),
    ("scheduler:consecutive_errors", "1", "queue_unavailable"),
    ("bot:task_worker:last_seen", {"updated_at": _time()}, "queue_unverified"),
    ("forven:provider-paused-until:openai", NOW.timestamp() + 180, "queue_unavailable"),
    (HEALTH, {PROVIDER: {"state": "down"}}, "queue_unavailable"),
    (HEALTH, {}, "queue_unavailable"),
    (SETTINGS, None, "queue_unverified"),
    (SETTINGS, {"research_settings": {**LIMITS, "strategy_creation_daily_budget": 2}}, "queue_paused"),
    (SETTINGS, {"research_settings": {**LIMITS, "strategy_creation_max_in_flight": "bad"}}, "queue_unverified"),
    (SETTINGS, {"research_settings": {**LIMITS, "strategy_creation_max_in_flight": 3}}, "queue_gap"),
    (SETTINGS, {"research_settings": {**LIMITS, "outside_idea_share_pct": 20}}, "queue_gap"),
])
def test_holds(queue: sqlite3.Connection, key: str, value: object, expected: str) -> None:
    _set(queue, key, value)
    _check(queue, expected)


@pytest.mark.parametrize(("worker", "expected"), [
    ({"updated_at": _time(-121)}, "queue_unverified"),
    ({"updated_at": _time(1)}, "queue_unverified"),
    ({"error": "private text"}, "queue_unavailable"),
    ({"active_agent_tasks": 4}, "queue_busy"),
    ({"active_agent_tasks": 1}, "queue_unverified"),
    ({"concurrency": 2}, "queue_gap"),
    ({"active_agent_tasks": False}, "queue_unverified"),
])
def test_worker_evidence(queue: sqlite3.Connection, worker: dict, expected: str) -> None:
    _heartbeats(queue, **worker)
    _check(queue, expected)


@pytest.mark.parametrize(("statement", "expected"), [
    ("DELETE FROM kv WHERE key='api:task_worker:last_seen:agent'", "queue_unavailable"),
    ("UPDATE agents SET enabled=0", "queue_unavailable"),
    ("UPDATE agents SET model_id='openrouter:some-model'", "queue_unavailable"),
    ("UPDATE scheduler_jobs SET enabled=0", "queue_unavailable"),
    ("UPDATE scheduler_jobs SET payload=NULL", "queue_unavailable"),
    ("UPDATE scheduler_jobs SET payload=json_object('kind','daily_learning')", "queue_unavailable"),
    ("UPDATE scheduler_jobs SET payload='broken'", "queue_unverified"),
    ("UPDATE scheduler_jobs SET last_status='error'", "queue_unavailable"),
    ("UPDATE scheduler_jobs SET schedule_expr='600000'", "queue_gap"),
    ("UPDATE agent_tasks SET created_at='2040-01-01T10:00:00+00:00'", "queue_unverified"),
    ("UPDATE agent_tasks SET retry_at='2040-01-01T12:05:00+00:00'", "queue_busy"),
    ("UPDATE agent_tasks SET input_data='invalid'", "queue_unverified"),
    ("UPDATE kv SET value='invalid' WHERE key='forven:settings'", "queue_unverified"),
])
def test_missing_or_changed_evidence(queue: sqlite3.Connection, statement: str, expected: str) -> None:
    queue.execute(statement)
    _check(queue, expected)


def test_registration_cap_excludes_untestable(queue: sqlite3.Connection) -> None:
    _set(queue, SETTINGS, {"research_settings": {**LIMITS, "agent_registration_daily_cap": 1}})
    queue.execute("INSERT INTO strategies(id,name,created_at,origin_task_id) VALUES('s','strat',?,'t')", (_time(),))
    _check(queue, "queue_paused")
    queue.execute("UPDATE strategies SET stage='archived',status_reason='untestable:no_signal'")
    _check(queue, "queue_replay")


def test_uncertain_receipt_or_task_approval_is_not_an_experiment(queue: sqlite3.Connection) -> None:
    task_id = queue.execute("SELECT min(id) FROM agent_tasks").fetchone()[0]
    queue.execute("""
        INSERT INTO agent_call_reservations(id,task_id,agent_id,provider,model_id,requested_at,capped,state,updated_at)
        VALUES('reservation',?,?,?,'gpt-test',?,1,'held',?)
    """, (task_id, AGENT, PROVIDER, _time(), _time()))
    _check(queue, "queue_paused")
    queue.execute("DELETE FROM agent_call_reservations WHERE id='reservation'")
    queue.execute("""
        INSERT INTO approvals(approval_type,payload,created_at,updated_at) VALUES('task_approval',?,?,?)
    """, (json.dumps({"task_id": task_id}), _time(), _time()))
    _check(queue, "queue_paused")


def test_overflow_or_host_disagreement_cannot_establish_capacity(queue: sqlite3.Connection) -> None:
    queue.execute("INSERT INTO agent_tasks(agent_id,type,status) VALUES('other','other','running')")
    _check(queue, "queue_unverified")
    queue.executemany("INSERT INTO agent_tasks(agent_id,type) VALUES(?,'another')", [(f"agent{n}",) for n in range(257)])
    _heartbeats(queue, active_agent_tasks=1)
    _check(queue, "queue_unverified")


def test_external_reads_and_default_route_resolution_are_unnecessary(
    queue: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("Sampling consulted a second source")

    for method in ("forven.db.kv_get", "forven.db.get_db", "forven.ai.get_default_model_for_provider",
                   "forven.ai.get_primary_provider_model", "forven.ai.get_profile", "forven.ai.get_token"):
        monkeypatch.setattr(method, forbidden)
    queue.row_factory = sqlite3.Row
    _check(queue, "queue_replay")
    queue.execute("UPDATE agents SET model_id=''")
    _check(queue, "queue_unverified")


def test_real_replay_confirms_same_queue_without_spending(
    profile: None, queue: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.research_missions import coordination, policy

    for flag in ("FORVEN_RESEARCH_PHASE3", "FORVEN_API_CONTROL_PLANE_ONLY", "FORVEN_RESEARCH_PORTFOLIO",
                 "FORVEN_RESEARCH_PROPOSALS", "FORVEN_RESEARCH_PHASE4_SHADOW"):
        monkeypatch.setenv(flag, "1")
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
    monkeypatch.setattr("socket.socket.connect", lambda *args: pytest.fail("Unexpected network access"))
    monkeypatch.setattr(policy, "now", lambda: _time())
    first = coordination.replay()
    assert first["queue_check"]["state"] == "waiting" and first["queue_check"]["reason"] is None
    assert first["delivered"] == 0
    _heartbeats(queue, 300)
    queue.execute("UPDATE scheduler_jobs SET last_run_at=?,next_run_at=?", (_time(300), _time(1200)))
    queue.commit()
    monkeypatch.setattr(policy, "now", lambda: _time(300))

    def protected() -> dict:
        return {name: list(queue.execute("SELECT * FROM " + name)) for name in (
            "kv", "scheduler_jobs", "agent_tasks", "tasks", "strategies", "agent_model_calls",
            "agent_call_reservations", "research_missions", "research_attempts", "research_studies",
            "research_proposals", "research_reservations",
        )}

    before = protected()
    page = coordination.replay()
    assert page["queue_check"]["state"] == "confirmed"
    item, = page["items"]
    assert item["decision"]["action"] == "hold"
    assert "two-versus-four" in item["decision"]["reason"] == page["queue_check"]["reason"]
    assert page["delivered"] == 1 and "private" not in json.dumps(page)
    assert coordination.replay() == page
    assert before == protected()


@pytest.mark.parametrize("changed", [None, "settings", "task", "late", "after_admission", "route_after_admission"])
def test_pilot_waits_for_one_of_the_two_confirmed_slots(
    profile: None, queue: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, changed: str | None,
) -> None:
    from forven.research_missions import policy, research_pilot as pilot, research_policy as grants, worker

    for flag in ("FORVEN_RESEARCH_PHASE3", "FORVEN_API_CONTROL_PLANE_ONLY", "FORVEN_RESEARCH_PORTFOLIO",
                 "FORVEN_RESEARCH_PROPOSALS", "FORVEN_RESEARCH_PHASE4_SHADOW", "FORVEN_RESEARCH_PHASE4"):
        monkeypatch.setenv(flag, "1")
    monkeypatch.setattr("socket.socket.connect", lambda *args: pytest.fail("Unexpected network access"))
    monkeypatch.setattr(policy, "now", lambda: _time())
    pilot.change(grants.Change(expected_version=0, mode="autonomous", grant={
        "expires_at": _time(7200), "scopes": ["queue_replay"], "max_experiments": 2, "concurrency": 1,
        "daily_tokens": 16, "weekly_tokens": 32}))
    request = pilot.Cycle(expected_version=1)
    assert pilot.cycle(request)["id"] is None
    _heartbeats(queue, 300)
    queue.execute("UPDATE scheduler_jobs SET last_run_at=?,next_run_at=?", (_time(300), _time(1200)))
    queue.commit()
    monkeypatch.setattr(policy, "now", lambda: _time(300))
    assert pilot.cycle(request)["id"] is None  # both slots occupied
    assert queue.execute("SELECT code FROM research_shadow_signals").fetchone()[0] == "queue_replay"
    queue.execute("UPDATE agent_tasks SET status='done',completed_at=? WHERE id=(SELECT min(id) FROM agent_tasks)",
                  (_time(301),))
    if changed == "settings":
        _set(queue, SETTINGS, {"research_settings": {**LIMITS, "strategy_creation_daily_budget": 13}})
    if changed == "task":
        queue.execute("UPDATE agent_tasks SET status='failed' WHERE status='pending'")
        _waiting(queue)
    elapsed = 1050 if changed == "late" else 600
    _heartbeats(queue, elapsed)
    queue.commit()
    monkeypatch.setattr(policy, "now", lambda: _time(elapsed))
    result = pilot.cycle(request)
    if changed in ("settings", "task", "late"):
        assert not result["id"]
        assert queue.execute("SELECT COUNT(*) FROM research_grant_usage").fetchone()[0] == 0
        return
    assert result["id"], result
    assert pilot.detail(result["id"])["state"] == "dispatched", result
    if changed:
        if changed == "after_admission":
            _set(queue, SETTINGS, {"research_settings": {**LIMITS, "agent_registration_daily_cap": 19}})
        else:
            queue.execute("UPDATE agents SET model_id='replacement' WHERE id=?", (AGENT,))
        queue.commit()
        pilot.cycle(request)
        assert pilot.detail(result["id"])["state"] == "stopped"
        assert not worker.process_one(delegated_only=True)
        assert not queue.execute("SELECT 1 FROM research_reservations").fetchone()
        return
    assert worker.process_one(delegated_only=True)
    assert pilot.cycle(request)["id"] is None
    assert pilot.detail(result["id"])["state"] == "completed"
    assert queue.execute("SELECT COUNT(*) FROM agent_tasks WHERE type='research_comparison'").fetchone()[0] == 1
