"""An explicit operator submission has a durable identity independent of its title."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from forven import db
from forven.strategy_creation import submit_idea


def test_same_title_and_prefix_preserve_distinct_requests(forven_db: Path) -> None:
    prefix = "An idea with a shared first line. " * 3
    for title in ("Pullback", None):
        first = submit_idea(text=prefix + "First", title=title)
        second = submit_idea(text=prefix + "Second", title=title)
        assert first["ok"] and second["ok"]
        assert first["task_id"] != second["task_id"]
        assert first["submission_id"] != second["submission_id"]
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0] == 4


def test_replay_uses_the_receipt_even_after_completion(forven_db: Path) -> None:
    original = submit_idea(text=" Short test ", submission_id="research-1")
    assert original["ok"] and original["disposition"] == "created"
    with db.get_db() as conn:
        conn.execute("UPDATE agent_tasks SET status='completed' WHERE id=?", (original["task_id"],))
    assert submit_idea(text="Short test", submission_id="research-1") == {**original, "disposition": "reused"}
    conflict = submit_idea(text="Short test", notes="different", submission_id="research-1")
    assert not conflict["ok"] and conflict["error_code"] == "submission_conflict"
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0] == 1


def test_url_retries_do_not_refetch_the_source(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def preview(url: str) -> dict:
        calls.append(url)
        return {"ok": True, "url": url, "title": "Source title", "content": "Original"}

    monkeypatch.setattr("forven.research_sources.url_ingest.fetch_preview", preview)
    first = submit_idea(submission_id="post", url="https://example.com/idea")
    second = submit_idea(submission_id="post", url="https://example.com/idea")
    assert first["ok"] and second["task_id"] == first["task_id"]
    assert len(calls) == 1


def test_concurrent_retries_create_one_task(forven_db: Path) -> None:
    barrier = Barrier(4)

    def submit() -> dict:
        barrier.wait(timeout=15)
        return submit_idea(submission_id="simultaneous", text="Testing a concurrent request")

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: submit(), range(4)))
    assert all(item["ok"] for item in results)
    assert len({item["task_id"] for item in results}) == 1
    assert sorted(item["disposition"] for item in results) == ["created", "reused", "reused", "reused"]
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0] == 1


def test_receipt_failure_rolls_back_the_task(forven_db: Path) -> None:
    with db.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_receipt BEFORE INSERT ON idea_submissions "
                     "BEGIN SELECT RAISE(ABORT, 'unavailable'); END")
    result = submit_idea(submission_id="atomic", text="Lost receipt")
    assert not result["ok"] and "unavailable" not in result["error"]
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0] == 0
        conn.execute("DROP TRIGGER fail_receipt")
    assert submit_idea(submission_id="atomic", text="Lost receipt")["disposition"] == "created"


def test_idea_api_rejects_a_changed_request_and_malformed_keys(forven_db: Path) -> None:
    from forven.api import app

    client = TestClient(app)
    body = {"submission_id": "request-id", "title": "Pullback", "text": "one"}
    first = client.post("/api/ideas", json=body)
    assert first.status_code == 200 and first.json()["ok"]
    assert client.post("/api/ideas", json={**body, "text": "two"}).status_code == 409
    assert client.post("/api/ideas", json={**body, "submission_id": "   "}).status_code == 422
    assert client.post("/api/ideas", json=body).json()["task_id"] == first.json()["task_id"]


def test_unreadable_receipt_stops_before_fetch_or_enqueue(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_fetch(url: str) -> dict:
        pytest.fail("A missing receipt store must stop work before a URL fetch.")

    monkeypatch.setattr("forven.research_sources.url_ingest.fetch_preview", unexpected_fetch)
    with db.get_db() as conn:
        conn.execute("ALTER TABLE idea_submissions RENAME TO unreadable_receipts")
    result = submit_idea(submission_id="hold", url="https://example.com/idea")
    assert not result["ok"] and result["error_code"] == "receipt_unavailable"
    assert "idea_submissions" not in result["error"]
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0] == 0


def test_retry_after_failed_source_fetch_creates_only_one_task(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    replies = iter([{"ok": False, "error_code": "fetch_failed"}, {"ok": True, "content": "Found"}])
    monkeypatch.setattr("forven.research_sources.url_ingest.fetch_preview", lambda url: next(replies))
    request = {"submission_id": "retry-source", "url": "https://example.com/idea"}
    assert submit_idea(**request)["error_code"] == "fetch_failed"
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM idea_submissions").fetchone()[0] == 0
    saved = submit_idea(**request)
    assert saved["ok"] and saved["disposition"] == "created"
    assert submit_idea(**request) == {**saved, "disposition": "reused"}


def test_blocked_receipt_survives_task_retirement(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import brain

    assign = brain.assign_task

    def block_task(**kwargs: object) -> int:
        task_id = assign(**kwargs)
        kwargs["connection"].execute(
            "UPDATE agent_tasks SET status='cancelled', error='Policy hold' WHERE id=?", (task_id,)
        )
        return task_id

    monkeypatch.setattr(brain, "assign_task", block_task)
    request = {"submission_id": "rejected", "text": "Observe the hold"}
    original = submit_idea(**request)
    assert not original["ok"] and original["error_code"] == "task_blocked" and original["error"] == "Policy hold"
    with db.get_db() as conn:
        conn.execute("DELETE FROM agent_tasks WHERE id=?", (original["task_id"],))
    monkeypatch.setattr(brain, "assign_task", assign)
    assert submit_idea(**request) == {**original, "disposition": "reused"}
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0] == 0


@pytest.mark.parametrize("reason", ["worker offline", "task queue is paused", "scheduler offline /private/operator.db"])
def test_queue_status_reaches_the_operator_without_leaking_exception_details(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, reason: str,
) -> None:
    from forven import brain

    with monkeypatch.context() as patch:
        def offline(**kwargs: object) -> None:
            raise RuntimeError(reason)

        patch.setattr(brain, "assign_task", offline)
        result = submit_idea(submission_id="queue-retry", text="Reversals in changing conditions")
    assert not result["ok"] and result["error_code"] == "enqueue_failed"
    assert "Retry with the same request" in result["error"]
    if "/private" in reason:
        assert "/private" not in result["error"] and "operator.db" not in result["error"]
    else:
        assert reason in result["error"]
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM idea_submissions").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM agent_tasks").fetchone()[0] == 0
    assert submit_idea(submission_id="queue-retry", text="Reversals in changing conditions")["disposition"] == "created"
