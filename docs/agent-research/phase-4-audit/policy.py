"""Observed snapshot behavior. Tests intentionally assert the held, unfunded state."""

import pytest

from fastapi.testclient import TestClient
from tests.test_research_delegation import (
    active as active,
    client as client,
    paper as paper,
    issue,
    cycle,
    ROOT,
)


def test_underfunded_proposal_uses_only_opportunity(client: TestClient) -> None:
    issue(client, "assisted", daily_tokens=15)
    decision = cycle(client)["id"]
    (pending,) = client.get(ROOT).json()["items"]
    assert pending["actionable"] and pending["plan"]["max_tokens"] == 16
    response = client.post(
        ROOT + "/decisions/" + decision,
        json={
            "expected_version": 1,
            "policy_version": 1,
            "action": "accept",
            "evidence_digest": pending["evidence_digest"],
        },
    )
    assert response.json()["state"] == "held" and "daily" in response.json()["reason"]
    issue(client, "assisted", version=1, daily_tokens=16)
    assert cycle(client, 2) == {
        "id": None,
        "reason": "No new evidence warrants another comparison.",
    }
    report = client.get(ROOT).json()
    assert report["week"]["started"] == 0
    assert len(report["items"]) == 1 and not report["items"][0]["actionable"]


def test_stopped_unsent_ceiling_still_counted(client: TestClient) -> None:
    issue(client, "autonomous")
    assert cycle(client)["id"]
    issue(client, "stopped", version=1)
    issue(client, "assisted", version=2, scopes=["queue_replay"])
    report = client.get(ROOT).json()
    assert report["week"]["tokens"] == 0
    assert report["policy"]["active_experiments"] == 0
    assert report["allowance"]["remaining"]["daily_tokens"] == 0
    assert report["items"][0]["state"] == "stopped"
    detail = client.get(ROOT + "/decisions/" + report["items"][0]["id"]).json()
    assert detail["usage"]["pending_tokens"] == detail["usage"]["tokens"] == 0


def test_stop_after_abandoned_reservation_and_profile_disagreement(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta

    from forven import db
    from forven.research_missions import budgets, policy, worker
    from forven.research_missions.models import Blocked
    from tests.mission_helpers import scalar

    issue(client, "autonomous")
    assert cycle(client)["id"]

    def crash(*args: object) -> None:
        raise SystemExit("After reservation")

    monkeypatch.setattr(budgets, "_authorize_send", crash)
    with pytest.raises(SystemExit):
        worker.process_one(delegated_only=True)
    assert scalar("SELECT state FROM research_reservations") == "reserved"
    assert scalar("SELECT state FROM agent_call_reservations") == "pending"
    # Model a restored profile with an independently held journal row.
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agent_call_reservations SET state='held'")
    future = (
        datetime.fromisoformat(scalar("SELECT lease_until FROM research_attempts"))
        + timedelta(seconds=2)
    ).isoformat(timespec="microseconds")
    monkeypatch.setattr(policy, "now", lambda: future)
    assert client.get(ROOT).json()["allowance"]["hold"]
    with pytest.raises(Blocked, match="reservations disagree"):
        client.post(ROOT, json={"expected_version": 1, "mode": "stopped"})
    assert client.get(ROOT + "/status").json()["effective_mode"] == "autonomous"
    assert scalar("SELECT COUNT(*) FROM research_policy_versions") == 1


def test_decline_remains_valid_without_worker(client: TestClient) -> None:
    from forven import db

    issue(client, "assisted")
    key = cycle(client)["id"]
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agents SET enabled=0 WHERE id='simulation-agent'")
    (pending,) = client.get(ROOT).json()["items"]
    assert not pending["actionable"] and pending["state"] == "pending"
    decline = client.post(
        ROOT + "/decisions/" + key,
        json={
            "expected_version": 1,
            "policy_version": 1,
            "action": "reject",
            "evidence_digest": pending["evidence_digest"],
        },
    )
    assert decline.status_code == 200 and decline.json()["state"] == "rejected"
