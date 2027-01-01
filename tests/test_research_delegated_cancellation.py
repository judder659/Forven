"""Delegated mission commands and the operator report share a single commit."""

from datetime import datetime, timedelta

from fastapi.testclient import TestClient
import pytest

from forven import db
from forven.research_missions import commands, policy, queries, research_pilot as pilot, worker
from tests.mission_helpers import decision, scalar
from tests.test_research_delegation import (
    active as active, client as client, cycle, issue, paper as paper,
)


def test_cancel_before_claim_releases_only_the_slot_once(client: TestClient) -> None:
    issue(client, "autonomous")
    key = cycle(client)["id"]
    mission = queries.detail(pilot.detail(key)["mission_id"])
    request = decision(mission, "cancel", reason="Cancel this queued comparison.")
    result = commands.execute(mission["id"], request)
    assert result["state"] == "cancelled"
    assert scalar("SELECT status FROM research_attempts") == "cancelled"
    assert scalar("SELECT status FROM agent_tasks WHERE type='research_comparison'") == "cancelled"
    detail, report = pilot.detail(key), pilot.overview()
    assert detail["state"] == "stopped" and detail["outcome"] == "cancelled"
    assert detail["assignment"]["ended_at"]
    group, = report["week"]["contributions"]["items"]
    assert group["stopped"] == 1 and group["pending"] == 0
    assert report["policy"]["active_experiments"] == 0 and report["policy"]["used_experiments"] == 1
    assert commands.execute(mission["id"], request) == result
    assert scalar("SELECT COUNT(*) FROM research_decision_events WHERE state='stopped'") == 1
    assert not worker.process_one(delegated_only=True)


def test_cancel_with_a_lease_keeps_capacity_until_acknowledged(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    issue(client, "autonomous")
    key = cycle(client)["id"]
    with db.get_db_immediate() as conn:
        lease = worker._take(conn, delegated_only=True)
    mission = queries.detail(lease.mission_id)
    request = decision(mission, "cancel", reason="Stop this claimed comparison.")
    assert commands.execute(mission["id"], request)["pending_stops"] == 1
    detail = pilot.detail(key)
    assert detail["state"] == "dispatched" and "acknowledge" in detail["reason"]
    assert pilot.status()["active_experiments"] == 1
    assert scalar("SELECT status FROM research_attempts") == "stopping"
    future = datetime.fromisoformat(policy.now()) + timedelta(minutes=10)
    monkeypatch.setattr(policy, "now", lambda: future.isoformat(timespec="microseconds"))
    assert pilot.detail(key)["assignment"]["ended_at"] is None
    assert pilot.status()["active_experiments"] == 1
    assert not cycle(client)["id"]
    assert pilot.detail(key)["state"] == "stopped"
    assert pilot.status()["active_experiments"] == 0
    assert scalar("SELECT COUNT(*) FROM research_reservations") == 0
