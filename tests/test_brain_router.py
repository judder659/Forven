"""Phase 1 (P1-T12) — /api/brain router tests.

Asserts:
- GET/PUT /memory round-trips, 422 on cap violation.
- GET /memory/history returns mutation rows.
- GET /decisions paginates and filters (cycle_id, strategy_id, action_type, outcome).
- GET /decisions/{id} returns the full row plus linked tasks.
- GET /recall returns an envelope and never 500s on backend errors.
"""
from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator
from pathlib import Path
import sqlite3

import pytest
from fastapi.testclient import TestClient

from forven.api import app
from forven.brain_decisions import link_agent_task, record_decision
from forven.brain_memory import MAX_MEMORY_CHARS
from forven.db import get_db


def _ensure_agent(agent_id: str = "quant-researcher") -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO agents (id, name, role) VALUES (?, ?, ?)",
            (agent_id, agent_id, agent_id),
        )


def _seed_task(
    *,
    strategy_id: str | None = None,
    task_type: str = "research",
    title: str = "test",
    agent_id: str = "quant-researcher",
) -> int:
    _ensure_agent(agent_id)
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO agent_tasks (agent_id, type, title, description, status, strategy_id) "
            "VALUES (?, ?, ?, ?, 'done', ?)",
            (agent_id, task_type, title, "x", strategy_id),
        )
        return int(cur.lastrowid)


# --------------------------------------------------------------------------- #
# Memory                                                                      #
# --------------------------------------------------------------------------- #


def test_get_memory_returns_metadata(forven_db):
    client = TestClient(app)
    r = client.get("/api/brain/memory")
    assert r.status_code == 200
    body = r.json()
    assert "body" in body
    assert body["cap"] == MAX_MEMORY_CHARS
    assert body["char_count"] == len(body["body"] or "")


def test_put_memory_overwrites(forven_db):
    client = TestClient(app)
    r = client.put("/api/brain/memory", json={"body": "fresh notes", "mutation_type": "replace"})
    assert r.status_code == 200
    body = r.json()
    assert body["body"] == "fresh notes"
    assert body["char_count"] == len("fresh notes")


def test_put_memory_rejects_oversize_with_422(forven_db):
    client = TestClient(app)
    too_big = "x" * (MAX_MEMORY_CHARS + 1)
    r = client.put("/api/brain/memory", json={"body": too_big, "mutation_type": "replace"})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["error"] == "memory_cap_exceeded"
    assert detail["attempted_len"] == len(too_big)
    assert detail["cap"] == MAX_MEMORY_CHARS


def test_memory_history_lists_mutations(forven_db):
    client = TestClient(app)
    client.put("/api/brain/memory", json={"body": "first", "mutation_type": "replace"})
    client.put("/api/brain/memory", json={"body": "second", "mutation_type": "replace"})

    r = client.get("/api/brain/memory/history?limit=5")
    assert r.status_code == 200
    rows = r.json()["history"]
    assert len(rows) >= 2
    # Newest first.
    assert rows[0]["after_excerpt"] == "second"


# --------------------------------------------------------------------------- #
# Decisions                                                                   #
# --------------------------------------------------------------------------- #


def test_list_decisions_returns_pagination_envelope(forven_db):
    record_decision(cycle_id="c-1", situation_summary="A", decision_json={"a": 1})
    record_decision(cycle_id="c-2", situation_summary="B", decision_json={"b": 2})

    client = TestClient(app)
    r = client.get("/api/brain/decisions?limit=10&offset=0")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] >= 2
    assert body["limit"] == 10
    assert body["offset"] == 0
    assert len(body["items"]) >= 2
    item = body["items"][0]
    assert "decision" in item  # parsed JSON
    assert "decision_json" in item


def test_list_decisions_labels_unsettled_legacy_rows(forven_db):
    """Old rows never got an outcome; the list derives one instead of "pending"."""
    with get_db() as conn:
        def _task(status: str, error: str | None = None) -> int:
            cur = conn.execute(
                "INSERT INTO tasks (type, payload, status, source, error, created_at) "
                "VALUES ('brain_invoke', '{}', ?, 'system', ?, datetime('now'))",
                (status, error),
            )
            return int(cur.lastrowid)

        timed_out = _task("failed", "Brain task timeout retries exhausted (3/3)")
        quiet = _task("done")
        running = _task("pending")
    record_decision(cycle_id=f"B{timed_out:04d}", situation_summary="a", decision_json={})
    # Before #256 every retry wrote its own row, so old cycles repeat.
    record_decision(cycle_id=f"B{timed_out:04d}", situation_summary="a2", decision_json={})
    record_decision(cycle_id=f"B{quiet:04d}", situation_summary="b", decision_json={},
                    action_taken='{"tool_calls": []}')
    record_decision(cycle_id=f"B{running:04d}", situation_summary="c", decision_json={})
    spawned = record_decision(cycle_id=f"B{quiet:04d}-x", situation_summary="d", decision_json={})
    link_agent_task(_seed_task(), spawned)

    r = TestClient(app).get("/api/brain/decisions?limit=10")
    assert r.status_code == 200
    by_summary = {i["situation_summary"]: i for i in r.json()["items"]}
    assert by_summary["a"]["outcome_display"] == "timed_out"
    assert by_summary["a2"]["outcome_display"] == "timed_out"
    assert by_summary["b"]["outcome_display"] == "no_action"
    assert by_summary["c"]["outcome_display"] == "running"
    assert by_summary["d"]["outcome_display"] == "pending"
    assert by_summary["d"]["linked_task_count"] == 1
    assert all(i["outcome_observed"] is None for i in by_summary.values())


def test_list_decisions_filters_by_cycle_id(forven_db):
    record_decision(cycle_id="c-x", situation_summary="A", decision_json={})
    record_decision(cycle_id="c-y", situation_summary="B", decision_json={})

    client = TestClient(app)
    r = client.get("/api/brain/decisions?cycle_id=c-x")
    assert r.status_code == 200
    items = r.json()["items"]
    assert all(it["cycle_id"] == "c-x" for it in items)
    assert len(items) >= 1


def test_list_decisions_filters_by_outcome(forven_db):
    decision_id = record_decision(cycle_id="c-out", situation_summary="A", decision_json={})
    with get_db() as conn:
        conn.execute(
            "UPDATE brain_decisions SET outcome_observed = 'success' WHERE id = ?",
            (decision_id,),
        )
    record_decision(cycle_id="c-out2", situation_summary="B", decision_json={})

    client = TestClient(app)
    r = client.get("/api/brain/decisions?outcome=success")
    assert r.status_code == 200
    items = r.json()["items"]
    assert items
    assert all(it["outcome_observed"] == "success" for it in items)


def test_list_decisions_filters_by_strategy_and_action_type(forven_db):
    decision_id_a = record_decision(cycle_id="c-a", situation_summary="A", decision_json={})
    decision_id_b = record_decision(cycle_id="c-b", situation_summary="B", decision_json={})

    task_a = _seed_task(strategy_id="S-1", task_type="research")
    task_b = _seed_task(strategy_id="S-2", task_type="backtest")

    link_agent_task(task_a, decision_id_a)
    link_agent_task(task_b, decision_id_b)

    client = TestClient(app)

    r = client.get("/api/brain/decisions?strategy_id=S-1")
    items = r.json()["items"]
    assert any(it["id"] == decision_id_a for it in items)
    assert all(it["id"] != decision_id_b for it in items)

    r = client.get("/api/brain/decisions?action_type=backtest")
    items = r.json()["items"]
    assert any(it["id"] == decision_id_b for it in items)
    assert all(it["id"] != decision_id_a for it in items)


def test_get_decision_returns_full_row_with_linked_tasks(forven_db):
    decision_id = record_decision(
        cycle_id="c-deep",
        situation_summary="situ",
        decision_json={"plan": ["x"]},
    )
    task_id = _seed_task(strategy_id="S-3", task_type="research", title="plan-x")
    link_agent_task(task_id, decision_id)

    client = TestClient(app)
    r = client.get(f"/api/brain/decisions/{decision_id}")
    assert r.status_code == 200
    body = r.json()
    assert body["id"] == decision_id
    assert body["situation_summary"] == "situ"
    assert body["decision"] == {"plan": ["x"]}
    assert any(t["id"] == task_id for t in body["linked_tasks"])


def test_get_decision_404_when_missing(forven_db):
    client = TestClient(app)
    r = client.get("/api/brain/decisions/999999")
    assert r.status_code == 404


# --------------------------------------------------------------------------- #
# Recall                                                                      #
# --------------------------------------------------------------------------- #


def test_recall_endpoint_success(forven_db, monkeypatch):
    fake = {
        "summary": "synthesized",
        "hits": [{"source": "brain_decisions", "id": 1, "score": 0.0,
                  "snippet": "snip", "situation": "x", "outcome": None,
                  "created_at": None, "deep_link_url": "/brain/decisions/1"}],
        "aux_model": "openrouter:openai/gpt-4o-mini",
        "latency_ms": 7,
    }
    monkeypatch.setattr(
        "forven.recall.recall_similar_situation",
        lambda *a, **kw: fake,
    )

    client = TestClient(app)
    r = client.get("/api/brain/recall?q=BTC%20breakout&scope=decisions&limit=3")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["query"] == "BTC breakout"
    assert body["scope"] == "decisions"
    assert body["limit"] == 3
    assert body["summary"] == "synthesized"
    assert body["hits"][0]["id"] == 1


def test_recall_endpoint_clamps_limit_high(forven_db):
    client = TestClient(app)
    r = client.get("/api/brain/recall?q=anything&limit=9999")
    # Pydantic returns 422 when limit exceeds the Field constraint.
    assert r.status_code == 422


def test_recall_endpoint_handles_underlying_exception(forven_db, monkeypatch):
    def boom(*_a, **_kw):
        raise RuntimeError("aux wedged")

    monkeypatch.setattr("forven.recall.recall_similar_situation", boom)

    client = TestClient(app)
    r = client.get("/api/brain/recall?q=anything")
    # Must not 500 — degrade to envelope.
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body["error"] == "recall_failed"
    assert body["hits"] == []


def test_stale_working_notes_cannot_overwrite_another_brain_cycle(forven_db) -> None:
    from forven.brain_memory import add_memory, list_history

    client = TestClient(app)
    url = "/api/brain/memory"
    first = client.get(url).json()
    assert len(first["revision"]) == 64
    edited = client.put(url, json={"body": "operator notes", "expected_revision": first["revision"]})
    assert edited.status_code == 200
    assert edited.json()["revision"] != first["revision"]
    add_memory("new cycle", mutated_by="brain")
    audit = list_history()
    stale = client.put(url, json={"body": "lost update", "expected_revision": edited.json()["revision"]})
    assert stale.status_code == 409
    assert "merge" in stale.json()["detail"]
    assert list_history() == audit
    current = client.get(url).json()
    assert current["body"] == "operator notes\nnew cycle"
    merged = current["body"] + "\nmerged"
    saved = client.put(url, json={"body": merged, "expected_revision": current["revision"]})
    assert saved.status_code == 200 and saved.json()["body"] == merged


def test_empty_brain_overview_does_not_claim_unrecorded_activity(forven_db) -> None:
    client = TestClient(app)
    page = client.get("/api/brain/overview").json()
    assert page["stats"]["activity_count"] == 0
    assert page["stats"]["decisions"] == 0
    assert not any(item["kind"] == "audit" for item in page["attention"])


# --------------------------------------------------------------------------- #
# Overview, Run-now, and Derived Outcome Filtering                            #
# --------------------------------------------------------------------------- #


def test_overview_includes_runtime_status_and_ignores_negated_memory_flags(forven_db):
    client = TestClient(app)
    client.put(
        "/api/brain/memory",
        json={"body": "No critical blockers. Resolved previous failure.", "mutation_type": "replace"},
    )
    r = client.get("/api/brain/overview")
    assert r.status_code == 200
    body = r.json()
    assert "status" in body
    assert isinstance(body["status"]["enabled"], bool)
    assert isinstance(body["status"]["schedules"], list)
    memory_alerts = [a for a in body["attention"] if a["kind"] == "memory"]
    assert memory_alerts == []

    client.put(
        "/api/brain/memory",
        json={"body": "Critical issue: feed stalled", "mutation_type": "replace"},
    )
    r2 = client.get("/api/brain/overview")
    assert r2.status_code == 200
    memory_alerts2 = [a for a in r2.json()["attention"] if a["kind"] == "memory"]
    assert len(memory_alerts2) == 1
    assert memory_alerts2[0]["severity"] == "critical"
    assert memory_alerts2[0]["href"] == "/brain?tab=memory"


def test_overview_does_not_rescan_archived_work_on_every_poll(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.api_domains import brain_console

    with get_db() as conn:
        conn.execute("INSERT INTO activity_log(level,source,message) VALUES('info','Agent:Brain','Earlier cycle')")
        conn.execute("""
            WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<3000)
            INSERT INTO activity_log(level,source,message) SELECT 'info','scanner','background' FROM n
        """)
        conn.execute("""
            INSERT INTO agent_tasks(agent_id,assigned_by,type,status)
            SELECT 'other','operator','research','done' FROM activity_log
        """)
        conn.execute("""
            INSERT INTO agent_tasks(agent_id,assigned_by,type,status,created_at,completed_at)
            SELECT 'other','brain','review','FAILED',datetime('now','-90 days'),datetime('now','-90 days')
            FROM activity_log
        """)
        conn.execute("""
            INSERT INTO agent_tasks(agent_id,assigned_by,type,status) VALUES
                ('brain',NULL,'analysis','BLOCKED'), ('other','brain','review','FAILED'),
                ('brain',NULL,'analysis','rUnNiNg'),
                ('other','operator','RECALL','done')
        """)
        conn.execute("""
            INSERT INTO brain_decisions(cycle_id,created_at) SELECT 'C'||id,'2026-01-01' FROM activity_log
        """)
        latest = conn.execute("SELECT max(id) FROM brain_decisions").fetchone()[0]

    # Count VM instructions instead of timing the machine. One full historical
    # scan of the unrelated log alone takes more than this whole read budget.
    steps = 0

    def count() -> int:
        nonlocal steps
        steps += 100
        return 0

    @contextmanager
    def traced() -> Iterator[sqlite3.Connection]:
        with get_db() as conn:
            conn.set_progress_handler(count, 100)
            yield conn

    monkeypatch.setattr(brain_console, "get_db", traced)
    result = brain_console.overview()
    assert result["stats"]["decisions"] == 3001
    assert result["status"]["last_cycle"]["id"] == latest
    assert [row["message"] for row in result["activity"]] == ["Earlier cycle"]
    assert [row["status"] for row in result["active_tasks"]] == ["rUnNiNg", "BLOCKED", "FAILED"]
    assert result["stats"]["active_tasks"] == 3
    assert result["stats"]["recalls"] == 1
    assert result["stats"]["failed_tasks"] == result["stats"]["blocked_tasks"] == 1
    assert steps < 12_000


def test_run_now_queues_and_deduplicates(forven_db):
    client = TestClient(app)
    first = client.post("/api/brain/run-now", json={"message": "Check pipeline"})
    assert first.status_code == 200
    first_body = first.json()
    assert first_body["ok"] is True
    assert first_body["queued"] is True
    assert first_body["already_pending"] is False
    assert first_body["task_id"] > 0

    second = client.post("/api/brain/run-now", json={})
    assert second.status_code == 200
    second_body = second.json()
    assert second_body["ok"] is True
    assert second_body["queued"] is False
    assert second_body["already_pending"] is True
    assert second_body["task_id"] == first_body["task_id"]

    forced = client.post("/api/brain/run-now", json={"force": True})
    assert forced.status_code == 200
    assert forced.json()["queued"] is True
    assert forced.json()["task_id"] != first_body["task_id"]


def test_list_decisions_filters_derived_outcome_and_has_tasks(forven_db):
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO tasks (type, payload, status, source, error, created_at) "
            "VALUES ('brain_invoke', '{}', 'failed', 'system', 'Brain task timeout', datetime('now'))"
        )
        timed_out_id = int(cur.lastrowid)

    record_decision(cycle_id=f"B{timed_out_id:04d}", situation_summary="timed out row", decision_json={})
    with_task = record_decision(cycle_id="c-with-task", situation_summary="spawned row", decision_json={})
    link_agent_task(_seed_task(), with_task)

    client = TestClient(app)
    r_to = client.get("/api/brain/decisions?outcome=timed_out")
    assert r_to.status_code == 200
    to_items = r_to.json()["items"]
    assert len(to_items) == 1
    assert to_items[0]["situation_summary"] == "timed out row"
    assert to_items[0]["outcome_display"] == "timed_out"

    r_tasks = client.get("/api/brain/decisions?has_tasks=true")
    assert r_tasks.status_code == 200
    task_items = r_tasks.json()["items"]
    assert all(i["linked_task_count"] > 0 for i in task_items)
    assert any(i["id"] == with_task for i in task_items)


def test_disabled_brain_does_not_queue_manual_work(forven_db) -> None:
    with get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO agents (id,name,role,enabled) VALUES ('brain','Brain','brain',0)")
    client = TestClient(app)
    assert client.get("/api/brain/overview").json()["status"]["enabled"] is False
    response = client.post("/api/brain/run-now", json={"message": "Review pipeline"})
    assert response.status_code == 409
    assert "paused" in response.json()["detail"]
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks WHERE type='brain_invoke'").fetchone()[0] == 0


def test_concurrent_operator_cycles_share_one_restricted_task(forven_db) -> None:
    from concurrent.futures import ThreadPoolExecutor
    import json

    def submit(_: int) -> dict:
        return TestClient(app).post("/api/brain/run-now", json={"message": "Check pipeline"}).json()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(submit, range(4)))
    assert sum(item["queued"] for item in results) == 1
    assert len({item["task_id"] for item in results}) == 1
    with get_db() as conn:
        task = conn.execute("SELECT source,payload FROM tasks WHERE type='brain_invoke'").fetchone()
        assert task["source"] == "user"
        assert json.loads(task["payload"])["tools_context"] == "scheduled"


def test_derived_outcomes_page_before_deserializing_and_match_detail(forven_db, monkeypatch) -> None:
    from forven.api_domains import brain_console

    with get_db() as conn:
        conn.executemany(
            "INSERT INTO brain_decisions (cycle_id,situation_summary,decision_json,created_at) "
            "VALUES (?, 'case', '{}', datetime('now'))", [(f"legacy-{i}",) for i in range(1100)],
        )
        conn.execute("UPDATE brain_decisions SET created_at=datetime('now','-48 hours') WHERE cycle_id='legacy-0'")
    decode = brain_console._decision_row_to_dict
    parsed = []

    def tracked(row: object) -> dict:
        parsed.append(row)
        return decode(row)

    monkeypatch.setattr(brain_console, "_decision_row_to_dict", tracked)
    client = TestClient(app)
    result = client.get("/api/brain/decisions?outcome=pending&has_tasks=false&hours=24&offset=2&limit=5").json()
    assert result["total"] == 1099
    assert len(parsed) == len(result["items"]) == 5
    first = result["items"][0]
    detail = client.get(f"/api/brain/decisions/{first['id']}").json()
    assert detail["outcome_display"] == first["outcome_display"] == "pending"
