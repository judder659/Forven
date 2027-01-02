"""The operator API is profile-local, cursor based and read-only on retrieval."""

from __future__ import annotations

from pathlib import Path
import sqlite3
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from forven import config, db
from forven.research_missions import execution, experiments, policy, queries, repository as repo, worker
from forven.research_missions.models import Blocked
from forven.routers.research_missions import router
from tests.mission_helpers import act, create, decision, draft, enable, scalar, start

ROOT = "/api/research/missions"
EXPERIMENTS = "/api/research/experiments"


@pytest.fixture
def client(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    enable(monkeypatch)
    application = FastAPI()
    application.include_router(router)
    key, operator = uuid4().hex, uuid4().hex
    monkeypatch.setenv("FORVEN_API_KEY", key)
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", operator)
    return TestClient(application, headers={"x-api-key": key, "x-operator-key": operator})


def test_every_endpoint_requires_operator_before_lookup_or_replay(client: TestClient) -> None:
    payload = draft()
    created = client.post(ROOT, json=payload).json()
    action = decision(created, "start").model_dump()
    path = f"{ROOT}/{created['id']}"
    started = client.post(f"{path}/commands", json=action).json()
    experiment = started["experiments"][0]["id"]
    client.headers.pop("x-operator-key")
    for _ in range(2):
        for verb, url, body in (
            ("GET", ROOT, None), ("GET", path, None), ("GET", f"{path}/events", None),
            ("GET", f"{EXPERIMENTS}/{experiment}", None), ("POST", ROOT, payload),
            ("POST", f"{path}/commands", action),
        ):
            response = client.request(verb, url, json=body)
            assert response.status_code == 401 and created["objective"] not in response.text
        client.headers.pop("x-api-key", None)
    assert scalar("SELECT COUNT(*) FROM research_commands") == 2


def test_command_replay_stale_edit_and_cursor_reconnect(client: TestClient) -> None:
    payload = draft()
    created = client.post(ROOT, json=payload).json()
    path = f"{ROOT}/{created['id']}"
    changed = client.post(ROOT, json={**payload, "objective": "Something else"})
    assert changed.status_code == 409 and changed.json()["detail"]["current"] == created
    request = decision(created, "start").model_dump()
    active = client.post(f"{path}/commands", json=request).json()
    paused = client.post(f"{path}/commands", json=decision(active, "pause").model_dump()).json()
    assert client.post(f"{path}/commands", json=request).json() == active
    conflict = client.post(f"{path}/commands", json=decision(active, "pause").model_dump())
    assert conflict.status_code == 409 and conflict.json()["detail"]["current"] == paused
    assert client.get(path).json() == paused
    first = client.get(f"{path}/events?limit=2").json()
    assert [r["action"] for r in first["items"]] == ["create", "start"] and first["has_more"]
    next_page = client.get(f"{path}/events", params={"cursor": first["next_cursor"]}).json()
    assert [r["action"] for r in next_page["items"]] == ["pause"] and not next_page["has_more"]
    unchanged = client.get(f"{path}/events", params={"cursor": next_page["next_cursor"]}).json()
    assert not unchanged["items"] and unchanged["next_cursor"] == next_page["next_cursor"]
    for query in ("cursor=-1", "cursor=9223372036854775808", "limit=0", "limit=101", "state=live"):
        assert client.get(f"{ROOT}?{query}").status_code == 422
    for extra in ({"usage": {}}, {"force": True}, {"route": "remote"}):
        assert client.post(f"{path}/commands", json={**request, **extra}).status_code == 422
    assert client.get(f"{ROOT}/missing").status_code == client.get(f"{EXPERIMENTS}/missing").status_code == 404
    assert not worker.has_work()


def test_list_remains_stable_during_insert_and_uses_real_state_filters(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, b, c = (create() for _ in range(3))
    first = client.get(f"{ROOT}?limit=2").json()
    assert first["enabled"] and first["capability"]["fixture_tokens"] == 16
    assert [r["id"] for r in first["items"]] == [c["id"], b["id"]]
    act(create(), "cancel", reason="Stop.")
    rest = client.get(ROOT, params={"limit": 2, "cursor": first["next_cursor"]}).json()
    assert [r["id"] for r in rest["items"]] == [a["id"]] and rest["next_cursor"] is None
    assert len(client.get(f"{ROOT}?state=cancelled").json()["items"]) == 1
    monkeypatch.setattr(policy, "now", lambda: "2099-05-01T11:00:00.000000+00:00")
    for _ in range(2):
        assert client.get(f"{ROOT}/{a['id']}").json()["deadline_elapsed"]
        assert len(client.get(f"{ROOT}?state=draft").json()["items"]) == 3
    assert scalar("SELECT COUNT(*) FROM research_events") == 5
    assert not scalar("SELECT COUNT(*) FROM agent_tasks")


def test_get_history_survives_provider_and_engine_loss_and_task_pruning(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mission = start()
    assert worker.process_one()
    complete = queries.detail(mission["id"])
    assert complete["state"] == "completed"
    exp = complete["experiments"][0]
    with db.get_db_immediate() as conn:
        conn.execute("DELETE FROM agent_tasks WHERE id=?", (complete["attempts"][0]["task_id"],))

    def unavailable() -> None:
        raise Blocked("implementation", "The calculation cannot be verified.")

    monkeypatch.delenv("FORVEN_RESEARCH_MISSIONS")
    monkeypatch.setattr(experiments, "rule_digest", unavailable)
    monkeypatch.setattr(execution, "run", lambda *_: pytest.fail("GET dispatched work"))
    page = client.get(ROOT).json()
    assert not page["enabled"] and page["disabled_reason"]
    saved = client.get(f"{ROOT}/{mission['id']}").json()
    assert saved["experiments"] == complete["experiments"] and saved["usage"] == complete["usage"]
    assert saved["attempts"][0]["missing_reason"]
    response = client.get(f"{EXPERIMENTS}/{exp['id']}")
    assert response.json()["plan"]["rule_digest"] == complete["rule_digest"]
    assert response.json()["report"] == exp["report"]
    assert not any(term in response.text for term in ("lease_until", "input_data", "provider_receipt_json"))
    assert not worker.has_work()


def test_profile_collision_never_replays_another_profiles_receipt(
    client: TestClient, forven_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Clone only the empty, isolated test image via SQLite's backup API before either request.
    other = tmp_path / "second" / "forven.db"
    other.parent.mkdir()
    with db.get_db() as conn, sqlite3.connect(other) as second:
        conn.backup(second)
    second.close()
    monkeypatch.setattr(repo, "new_id", lambda: "a" * 32)
    payload = draft()
    first = client.post(ROOT, json=payload).json()
    path = f"{ROOT}/{first['id']}"
    with monkeypatch.context() as patch:
        for module in (config, db):
            patch.setattr(module, "FORVEN_DB", other)
        assert client.get(path).status_code == 404
        response = client.post(ROOT, json={**payload, "objective": "Independent second profile."})
        assert response.status_code == 200
        assert response.json()["id"] == first["id"] and response.json()["objective"] != first["objective"]
        assert len(client.get(ROOT).json()["items"]) == 1
    assert db.FORVEN_DB == forven_db
    assert client.get(path).json() == first
    assert client.post(ROOT, json=payload).json() == first
